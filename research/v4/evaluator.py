"""Deterministic evaluation of a v4 hypothesis on a point-in-time panel.

Timing, per instrument:

- the signal is read at the decision time of session ``d`` (its close), seeing only data
  published by then;
- the position opens at the close of the next session (``d + 1``), so the decision never
  trades on the price it was computed from;
- it closes ``holding_sessions`` sessions later, at that session's close;
- one position per instrument at a time: a signal while a position is open is ignored.

Net return is ``side * (exit / entry - 1)`` minus ``cost_bps`` on each side.

Look-ahead check, on every run: for every session where the signal fired (up to
``lookahead_samples``) and as many more spread evenly over the run, the signal is evaluated again on the panel truncated at that decision time, where nothing
published later exists. Any disagreement means some read saw the future, and the run
fails with :class:`LookAheadError` instead of returning a result. ``lookahead_samples=None``
checks every session.
"""

from __future__ import annotations

import math
import statistics
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from typing import Any, Mapping, Sequence

from research.v4.hypothesis import Hypothesis, hypothesis_hash, parse_hypothesis
from research.v4.pit import Event, PITPanel


class LookAheadError(RuntimeError):
    """A signal changed when the future was removed from the panel."""


@dataclass(frozen=True)
class Trade:
    instrument: str
    decided: str
    entry: str
    exit: str
    side: str
    entry_price: float
    exit_price: float
    gross_return: float
    net_return: float


@dataclass(frozen=True)
class Evaluation:
    hypothesis_hash: str
    panel_hash: str
    cost_bps: float
    trades: tuple[Trade, ...]
    skipped: Mapping[str, int]
    lookahead_checked: int
    summary: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["trades"] = [asdict(t) for t in self.trades]
        return out


def _observe(node: Mapping[str, Any], panel: PITPanel, instrument: str, at: datetime,
             event: Event | None) -> float | None:
    obs, name = node["obs"], node["field"]
    if obs == "level":
        return panel.value(instrument, name, at, node["lag"])
    if obs == "event":
        return None if event is None else event.fields.get(name)
    if obs == "change":
        values = panel.history(instrument, name, at, node["lookback"] + 1)
        if not values or values[0] == 0:
            return None
        return (values[-1] / values[0] - 1.0) * 100.0
    if obs == "zscore":
        values = panel.history(instrument, name, at, node["window"])
        if not values:
            return None
        spread = statistics.stdev(values)
        return None if spread == 0 else (values[-1] - statistics.fmean(values)) / spread
    # rank: percentile of this instrument's latest value across instruments at `at`
    mine = panel.value(instrument, name, at)
    if mine is None:
        return None
    others = [v for i in panel.instruments if (v := panel.value(i, name, at)) is not None]
    if len(others) < 2:
        return None
    below = sum(v < mine for v in others)
    ties = sum(v == mine for v in others) - 1
    return (below + 0.5 * ties) / (len(others) - 1)


def _holds(node: Mapping[str, Any], panel: PITPanel, instrument: str, at: datetime,
           event: Event | None) -> bool:
    op = node["op"]
    if op == "and":
        return all(_holds(a, panel, instrument, at, event) for a in node["args"])
    if op == "or":
        return any(_holds(a, panel, instrument, at, event) for a in node["args"])
    value = _observe(node["observation"], panel, instrument, at, event)
    if value is None:
        return False
    threshold = node["value"]
    return {"lt": value < threshold, "lte": value <= threshold,
            "gt": value > threshold, "gte": value >= threshold}[op]


def _candidates(h: Hypothesis, panel: PITPanel, index: int) -> list[tuple[str, Event | None]]:
    """(instrument, triggering event) pairs to read at session ``index``."""
    at = panel.decision_time(panel.sessions[index])
    if h.clock["kind"] == "daily":
        return [(instrument, None) for instrument in panel.instruments]
    after = panel.decision_time(panel.sessions[index - 1]) if index else None
    seen: dict[str, Event] = {}
    for event in panel.events_between(h.clock["event"], after, at):
        seen[event.instrument] = event  # the latest event per instrument wins
    return sorted(seen.items())


def evaluate(hypothesis: Hypothesis | Mapping[str, Any], panel: PITPanel, *,
             price_field: str = "close", cost_bps: float = 5.0,
             start: date | None = None, end: date | None = None,
             lookahead_samples: int | None = 16) -> Evaluation:
    h = hypothesis if isinstance(hypothesis, Hypothesis) else parse_hypothesis(hypothesis)
    if not math.isfinite(cost_bps) or cost_bps < 0:
        raise ValueError("cost_bps must be a non-negative number")
    sessions = panel.sessions
    first = 0 if start is None else next((i for i, s in enumerate(sessions) if s >= start), len(sessions))
    last = len(sessions) - 1 if end is None else max(
        (i for i, s in enumerate(sessions) if s <= end), default=-1)
    trades: list[Trade] = []
    skipped: dict[str, int] = defaultdict(int)
    busy_until: dict[str, int] = {}
    readings: list[tuple[int, str, Event | None, bool]] = []
    cost = 2 * cost_bps / 1e4

    for index in range(first, last + 1):
        at = panel.decision_time(sessions[index])
        for instrument, event in _candidates(h, panel, index):
            fired = _holds(h.signal, panel, instrument, at, event)
            readings.append((index, instrument, event, fired))
            if not fired:
                continue
            if busy_until.get(instrument, -1) > index:
                skipped["position_open"] += 1
                continue
            entry_i, exit_i = index + 1, index + 1 + h.holding
            if exit_i > last:
                skipped["runs_past_end"] += 1
                continue
            entry_s, exit_s = sessions[entry_i], sessions[exit_i]
            entry_p = panel.on_period(instrument, price_field, entry_s, panel.decision_time(entry_s))
            exit_p = panel.on_period(instrument, price_field, exit_s, panel.decision_time(exit_s))
            if entry_p is None or exit_p is None or entry_p <= 0:
                skipped["missing_price"] += 1
                continue
            gross = h.sign * (exit_p / entry_p - 1.0)
            trades.append(Trade(instrument, sessions[index].isoformat(), entry_s.isoformat(),
                                exit_s.isoformat(), h.position["side"], entry_p, exit_p,
                                gross, gross - cost))
            busy_until[instrument] = exit_i

    checked = _lookahead_check(h, panel, readings, lookahead_samples)
    return Evaluation(hypothesis_hash(h), panel.content_hash, cost_bps, tuple(trades),
                      dict(skipped), checked, summarize(trades, h.holding))


def _lookahead_check(h: Hypothesis, panel: PITPanel,
                     readings: Sequence[tuple[int, str, Event | None, bool]], samples: int | None) -> int:
    by_index: dict[int, list[tuple[str, Event | None, bool]]] = defaultdict(list)
    for index, instrument, event, fired in readings:
        by_index[index].append((instrument, event, fired))
    indices = sorted(by_index)
    if samples is None:
        chosen = indices
    elif samples <= 0 or not indices:
        chosen = []
    else:  # every session that fired (up to `samples`) plus `samples` spread over the run
        fired = [i for i in indices if any(r[2] for r in by_index[i])][:samples]
        step = max(1, len(indices) // samples)
        chosen = sorted(set(fired) | set(indices[::step][:samples]) | {indices[-1]})
    for index in chosen:
        at = panel.decision_time(panel.sessions[index])
        past = panel.truncated(at)
        again = {(inst, ev.published_at if ev else None) for inst, ev in _candidates(h, past, index)}
        before = {(inst, ev.published_at if ev else None) for inst, ev, _ in by_index[index]}
        if again != before:
            raise LookAheadError(f"candidates at {panel.sessions[index]} depend on later data")
        for instrument, event, fired in by_index[index]:
            if _holds(h.signal, past, instrument, at, event) != fired:
                raise LookAheadError(
                    f"{instrument} signal at {panel.sessions[index]} changes without later data")
    return len(chosen)


def summarize(trades: Sequence[Trade], holding: int) -> dict[str, Any]:
    net = [t.net_return for t in trades]
    if not net:
        return {"trades": 0}
    out: dict[str, Any] = {
        "trades": len(net),
        "mean_net_return": statistics.fmean(net),
        "total_net_return": math.fsum(net),
        "hit_rate": sum(r > 0 for r in net) / len(net),
    }
    if len(net) > 1 and (spread := statistics.stdev(net)) > 0:
        out["t_stat"] = statistics.fmean(net) / spread * math.sqrt(len(net))
        out["sharpe_annualised"] = statistics.fmean(net) / spread * math.sqrt(252 / holding)
    years: dict[str, list[float]] = defaultdict(list)
    for t in trades:
        years[t.entry[:4]].append(t.net_return)
    out["by_year"] = {y: {"trades": len(v), "mean_net_return": statistics.fmean(v)}
                      for y, v in sorted(years.items())}
    return out


def record_evidence(store: Any, evaluation: Evaluation, *, source: str,
                    published_at: datetime) -> dict[str, str]:
    """Write an evaluation to an evidence store: inputs, net returns, and derived stats.

    ``published_at`` is when the result became knowable (normally the last exit's close).
    Returns the record ids, so a finding can cite ``prev:<id>.result``.
    """
    src = store.source(source, content_sha256=evaluation.panel_hash,
                       hypothesis_sha256=evaluation.hypothesis_hash, cost_bps=evaluation.cost_bps,
                       lookahead_checked=evaluation.lookahead_checked)
    net = [t.net_return for t in evaluation.trades]
    obs = store.observe(f"prev:{src.id}", {"net_returns": net, "trades": len(net)},
                        published_at=published_at)
    ids = {"source": src.id, "returns": obs.id}
    if net:
        ids["mean"] = store.compute("mean", {"values": f"prev:{obs.id}.values.net_returns"},
                                    statistics.fmean(net)).id
        ids["total"] = store.compute("sum", {"values": f"prev:{obs.id}.values.net_returns"},
                                     math.fsum(net)).id
    return ids
