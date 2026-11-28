"""Schema v4: daily and event-time hypotheses with long/short positions on any instrument.

Like v3, a hypothesis is a strict JSON document with no executable field: trusted code
interprets it. Where v3 is one intraday entry minute and one defined-risk options
structure, v4 decides once per session (``daily``) or on the first session after an event
is published (``event``), reads point-in-time fields, and holds a plain long or short
position for a fixed number of sessions.

    {
      "schema_version": 4,
      "clock": {"kind": "event", "event": "earnings"},
      "signal": {"op": "and", "args": [
          {"op": "gt", "observation": {"obs": "event", "field": "surprise"}, "value": 1.0},
          {"op": "lt", "observation": {"obs": "change", "field": "close", "lookback": 20}, "value": 0}
      ]},
      "position": {"side": "long", "holding_sessions": 10}
    }

Observations (all read as of the decision time; an unpublished value is missing):

- ``level``: a field's value ``lag`` periods back (0 = latest);
- ``change``: percent change of a field over ``lookback`` periods;
- ``zscore``: the latest value against the trailing ``window`` periods (inclusive);
- ``rank``: cross-sectional percentile (0 to 1) of a field's latest value;
- ``event``: a numeric field of the triggering event (event clock only).

A comparison with a missing value is False. There is no ``not``: under negation a
missing value would read as "condition holds", so flip the comparison instead.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from itertools import pairwise
from typing import Any

from research.v4.pit import NAME

SCHEMA_VERSION = 4
MAX_DEPTH = 4
MAX_CONDITIONS = 8
MAX_ABS_VALUE = 1e6
COMPARISONS = {"lt", "lte", "gt", "gte"}
OBSERVATIONS = {
    "level": {"field", "lag"},
    "change": {"field", "lookback"},
    "zscore": {"field", "window"},
    "rank": {"field"},
    "event": {"field"},
}
BOUNDS = {"lag": (0, 20), "lookback": (1, 252), "window": (5, 252)}
SIDES = {"long": 1, "short": -1}
MAX_HOLDING = 252


class HypothesisError(ValueError):
    """The document is unsupported or unsafe."""


@dataclass(frozen=True)
class Hypothesis:
    schema_version: int
    clock: Mapping[str, Any]
    signal: Mapping[str, Any]
    position: Mapping[str, Any]

    @property
    def sign(self) -> int:
        return SIDES[self.position["side"]]

    @property
    def holding(self) -> int:
        return int(self.position["holding_sessions"])


def _int(value: Any, name: str, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise HypothesisError(f"{name} must be an integer in [{lo}, {hi}]")
    return value


def _number(value: Any, name: str) -> int | float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not math.isfinite(value) or abs(value) > MAX_ABS_VALUE:
        raise HypothesisError(f"{name} must be a finite number within ±{MAX_ABS_VALUE:g}")
    value = float(value)
    return int(value) if value.is_integer() else value


def _name(value: Any, what: str) -> str:
    if not isinstance(value, str) or not NAME.match(value):
        raise HypothesisError(f"{what} must be a short snake_case name")
    return value


def _clock(node: Any) -> dict[str, Any]:
    if not isinstance(node, Mapping):
        raise HypothesisError("clock must be an object")
    if node.get("kind") == "daily" and set(node) == {"kind"}:
        return {"kind": "daily"}
    if node.get("kind") == "event" and set(node) == {"kind", "event"}:
        return {"kind": "event", "event": _name(node["event"], "clock.event")}
    raise HypothesisError('clock must be {"kind": "daily"} or {"kind": "event", "event": name}')


def _observation(node: Any, clock: str) -> dict[str, Any]:
    if not isinstance(node, Mapping) or node.get("obs") not in OBSERVATIONS:
        raise HypothesisError(f"unsupported observation: {node!r}")
    obs = node["obs"]
    if set(node) != OBSERVATIONS[obs] | {"obs"}:
        raise HypothesisError(f"{obs} takes exactly {sorted(OBSERVATIONS[obs])}")
    if obs == "event" and clock != "event":
        raise HypothesisError("event observations need an event clock")
    out: dict[str, Any] = {"obs": obs, "field": _name(node["field"], "field")}
    for key in OBSERVATIONS[obs] - {"field"}:
        out[key] = _int(node[key], key, *BOUNDS[key])
    return out


def _expression(node: Any, clock: str, depth: int, count: list[int]) -> dict[str, Any]:
    if depth > MAX_DEPTH or not isinstance(node, Mapping):
        raise HypothesisError("signal is malformed or too deeply nested")
    op = node.get("op")
    if op in {"and", "or"}:
        args = node.get("args")
        if set(node) != {"op", "args"} or not isinstance(args, list) \
                or not 2 <= len(args) <= MAX_CONDITIONS:
            raise HypothesisError(f"{op} needs two to {MAX_CONDITIONS} args")
        flat: list[dict[str, Any]] = []
        for arg in args:
            child = _expression(arg, clock, depth + 1, count)
            flat.extend(child["args"] if child["op"] == op else [child])
        keyed = sorted(((json.dumps(c, sort_keys=True), c) for c in flat), key=lambda kv: kv[0])
        if any(a[0] == b[0] for a, b in pairwise(keyed)):
            raise HypothesisError(f"{op} contains a duplicate condition")
        return {"op": op, "args": [c for _, c in keyed]}
    if op in COMPARISONS:
        if set(node) != {"op", "observation", "value"}:
            raise HypothesisError(f"{op} needs observation and value")
        count[0] += 1
        if count[0] > MAX_CONDITIONS:
            raise HypothesisError("signal has too many conditions")
        return {"op": op, "observation": _observation(node["observation"], clock),
                "value": _number(node["value"], "comparison value")}
    raise HypothesisError(f"unsupported signal node: {op!r} (v4 has no 'not'; flip the comparison)")


def parse_hypothesis(document: Any) -> Hypothesis:
    """Parse and fully validate an untrusted v4 document into canonical form."""
    if not isinstance(document, Mapping) or set(document) != {
            "schema_version", "clock", "signal", "position"}:
        raise HypothesisError("a v4 hypothesis has exactly schema_version, clock, signal, position")
    if document["schema_version"] != SCHEMA_VERSION:
        raise HypothesisError("unsupported schema version")
    clock = _clock(document["clock"])
    signal = _expression(document["signal"], clock["kind"], 1, [0])
    position = document["position"]
    if not isinstance(position, Mapping) or set(position) != {"side", "holding_sessions"} \
            or position.get("side") not in SIDES:
        raise HypothesisError('position must be {"side": "long"|"short", "holding_sessions": n}')
    return Hypothesis(SCHEMA_VERSION, clock, signal, {
        "side": position["side"],
        "holding_sessions": _int(position["holding_sessions"], "holding_sessions", 1, MAX_HOLDING)})


def canonical(hypothesis: Hypothesis | Mapping[str, Any]) -> str:
    h = hypothesis if isinstance(hypothesis, Hypothesis) else parse_hypothesis(hypothesis)
    document = {"schema_version": h.schema_version, "clock": h.clock, "signal": h.signal,
                "position": h.position}
    return json.dumps(document, sort_keys=True, separators=(",", ":"), allow_nan=False)


def hypothesis_hash(hypothesis: Hypothesis | Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical(hypothesis).encode()).hexdigest()


def family(hypothesis: Hypothesis | Mapping[str, Any]) -> str:
    """Thresholds and windows removed: what the idea reads, how, and which way it bets."""
    h = hypothesis if isinstance(hypothesis, Hypothesis) else parse_hypothesis(hypothesis)
    reads: list[str] = []
    shape: list[str] = []

    def walk(node: Mapping[str, Any]) -> None:
        shape.append(node["op"])
        if node["op"] in {"and", "or"}:
            for arg in node["args"]:
                walk(arg)
        else:
            reads.append(f"{node['observation']['obs']}:{node['observation']['field']}")

    walk(h.signal)
    clock = h.clock["kind"] + (f":{h.clock['event']}" if "event" in h.clock else "")
    return f"{clock}|{'/'.join(shape)}|{'+'.join(sorted(reads))}|{h.position['side']}"
