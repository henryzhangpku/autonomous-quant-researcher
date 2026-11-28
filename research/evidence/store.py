"""Append-only, hash-chained evidence store.

Every fact a research step relies on becomes a numbered record (``e1``, ``e2``, ...)
in a JSONL ledger that uses the campaign coordinator's event format: canonical JSON,
SHA-256, ``sequence`` / ``previous_event_hash`` / ``event_hash`` chaining, and the
same interprocess lock (``research.v3.campaign``). Editing, removing or reordering any
line fails :func:`EvidenceStore.verify` closed.

Four record kinds:

- ``source``: where data came from (a file, a provider call), with the content hash
  of what was read.
- ``observation``: one or more values read from a source, each with the time it
  became knowable (``published_at``).
- ``computation``: a value derived by a named, registered pure operation from earlier
  records. Its inputs are references, so it can be recomputed later.
- ``claim``: a statement whose figures are references to earlier records, made
  ``as_of`` a decision time.

References name a record and optionally a path into its payload:
``prev:e3`` or ``prev:e3.values.close`` (list items by index: ``prev:e4.result.0``).
A record may only reference records that came before it, so the store is a DAG in
ledger order and no cycle can be written.

Point in time: every record carries ``knowable_at``, the latest time any of its
evidence became public. An observation's is its ``published_at``; a computation's or
claim's is the latest of its inputs'. A claim made ``as_of`` a time earlier than its
``knowable_at`` is look-ahead and is refused when written.
"""

from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from research.v3.campaign import _canonical, _interprocess_lock, _is_hash, _jsonable, _sha256

EVENT_TYPE = "evidence_recorded"
KINDS = ("source", "observation", "computation", "claim")
_ID = re.compile(r"^e([1-9][0-9]*)$")
_REF = re.compile(r"^prev:(e[1-9][0-9]*)((?:\.[A-Za-z0-9_\-]+)*)$")


class EvidenceError(RuntimeError):
    """The evidence ledger is corrupt, or a record breaks the store's rules."""


class LookAheadError(EvidenceError):
    """A claim cites evidence that was not yet public at its decision time."""


@dataclass(frozen=True)
class Record:
    id: str
    kind: str
    payload: Mapping[str, Any]
    inputs: tuple[str, ...]
    knowable_at: str | None
    event_hash: str
    created_at: str


def parse_time(value: str | datetime) -> datetime:
    stamp = datetime.fromisoformat(value) if isinstance(value, str) else value
    if stamp.tzinfo is None:
        raise EvidenceError(f"time must carry a timezone: {value!r}")
    return stamp.astimezone(timezone.utc)


def _iso(value: str | datetime | None) -> str | None:
    return None if value is None else parse_time(value).isoformat()


def parse_ref(ref: str) -> tuple[str, tuple[str, ...]]:
    match = _REF.match(ref) if isinstance(ref, str) else None
    if not match:
        raise EvidenceError(f"malformed evidence reference: {ref!r}")
    path = tuple(part for part in match.group(2).split(".") if part)
    return match.group(1), path


def _walk(value: Any, path: Sequence[str], ref: str) -> Any:
    for part in path:
        if isinstance(value, Mapping) and part in value:
            value = value[part]
        elif isinstance(value, list) and part.isdigit() and int(part) < len(value):
            value = value[int(part)]
        else:
            raise EvidenceError(f"reference {ref} does not resolve at {part!r}")
    return value


def _number(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise EvidenceError(f"expected a finite number, got {value!r}")
    return float(value)


class EvidenceStore:
    """One evidence ledger file. Reads replay and verify the whole chain."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = self.path.with_name(self.path.name + ".lock")

    # -- reading -------------------------------------------------------------------

    def _events(self) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        head: str | None = None
        if not self.path.exists():
            return events
        for number, line in enumerate(self.path.read_bytes().splitlines(), 1):
            try:
                event = json.loads(line)
            except json.JSONDecodeError as exc:
                raise EvidenceError(f"evidence line {number} is not JSON") from exc
            if event.get("sequence") != number:
                raise EvidenceError("evidence sequence is not contiguous")
            if event.get("previous_event_hash") != head:
                raise EvidenceError("evidence hash chain is broken")
            claimed = event.get("event_hash")
            body = {key: value for key, value in event.items() if key != "event_hash"}
            if not isinstance(claimed, str) or not _is_hash(claimed) or claimed != _sha256(body):
                raise EvidenceError(f"evidence line {number} integrity hash mismatch")
            if _canonical(event) != line:
                raise EvidenceError(f"evidence line {number} is not canonical JSON")
            if event.get("type") != EVENT_TYPE or event["payload"].get("id") != f"e{number}":
                raise EvidenceError(f"evidence line {number} has the wrong type or id")
            head = claimed
            events.append(event)
        return events

    @staticmethod
    def _record(event: Mapping[str, Any]) -> Record:
        body = event["payload"]
        return Record(id=body["id"], kind=body["kind"], payload=body["data"],
                      inputs=tuple(body["inputs"]), knowable_at=body["knowable_at"],
                      event_hash=event["event_hash"], created_at=event["created_at"])

    def records(self) -> list[Record]:
        return [self._record(event) for event in self._events()]

    def get(self, record_id: str) -> Record:
        match = _ID.match(record_id)
        records = self.records()
        if not match or int(match.group(1)) > len(records):
            raise EvidenceError(f"no evidence record {record_id}")
        return records[int(match.group(1)) - 1]

    def resolve(self, ref: str, *, records: Sequence[Record] | None = None) -> Any:
        record_id, path = parse_ref(ref)
        records = self.records() if records is None else records
        index = int(record_id[1:]) - 1
        if index >= len(records):
            raise EvidenceError(f"reference {ref} names a record that does not exist")
        return _walk(records[index].payload, path, ref)

    def verify(self) -> int:
        """Replay the chain and every record's rules; return the record count."""
        records: list[Record] = []
        for record in self.records():
            self._check(record.kind, record.payload, record.inputs, records)
            if record.knowable_at != self._knowable(record.kind, record.payload,
                                                    record.inputs, records):
                raise EvidenceError(f"{record.id} knowable_at does not match its inputs")
            records.append(record)
        return len(records)

    # -- writing -------------------------------------------------------------------

    def source(self, name: str, *, content_sha256: str | None = None, uri: str | None = None,
               retrieved_at: str | datetime | None = None, **meta: Any) -> Record:
        data = {"name": name, "content_sha256": content_sha256, "uri": uri,
                "retrieved_at": _iso(retrieved_at), **meta}
        return self._append("source", data, ())

    def observe(self, source: str, values: Mapping[str, Any], *,
                published_at: str | datetime, period: str | None = None, **meta: Any) -> Record:
        """Values read from ``source`` (a ``prev:`` reference to a source record)."""
        data = {"source": source, "values": dict(values), "published_at": _iso(published_at),
                "period": period, **meta}
        return self._append("observation", data, (source,))

    def compute(self, op: str, inputs: Mapping[str, str | Sequence[str]],
                result: Any, **meta: Any) -> Record:
        """A value derived by registered operation ``op`` from referenced inputs.

        ``inputs`` maps argument names to one reference or a list of references. The
        operation must be registered in :mod:`research.evidence.ops`, and ``result`` must
        equal what it returns; :func:`research.evidence.verify.recompute` checks this
        again later, from the ledger alone.
        """
        from research.evidence import ops

        records = self.records()
        args = {name: self._resolve_arg(refs, records) for name, refs in inputs.items()}
        expected = ops.run(op, args)
        if not ops.same(expected, result):
            raise EvidenceError(f"{op} result {result!r} does not match recomputed {expected!r}")
        data = {"op": op, "args": _jsonable(dict(inputs)), "result": _jsonable(result), **meta}
        return self._append("computation", data, _flatten(inputs.values()), records=records)

    def claim(self, statement: str, figures: Mapping[str, str], *,
              as_of: str | datetime, stated: Mapping[str, Any] | None = None,
              cites: Sequence[str] = (), **meta: Any) -> Record:
        """A statement made at ``as_of``; ``figures`` maps each figure name to a reference.

        ``stated`` holds the values as written in the statement (for example rounded
        to two places), checked against the references within that rounding.
        """
        refs = tuple(figures.values()) + tuple(cites)
        data = {"statement": statement, "figures": dict(figures), "stated": dict(stated or {}),
                "cites": list(cites), "as_of": _iso(as_of), **meta}
        return self._append("claim", data, refs)

    def _append(self, kind: str, data: Mapping[str, Any], inputs: Sequence[str], *,
                records: Sequence[Record] | None = None) -> Record:
        data = _jsonable(dict(data))
        with _interprocess_lock(self._lock):
            events = self._events()
            current = [self._record(event) for event in events]
            if records is not None and len(records) != len(current):
                raise EvidenceError("the ledger changed while a computation was checked")
            self._check(kind, data, tuple(inputs), current)
            knowable = self._knowable(kind, data, tuple(inputs), current)
            record_id = f"e{len(events) + 1}"
            event: dict[str, Any] = {
                "sequence": len(events) + 1,
                "idempotency_key": _sha256({"kind": kind, "data": data, "inputs": list(inputs)}),
                "type": EVENT_TYPE,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "payload": {"id": record_id, "kind": kind, "data": data,
                            "inputs": list(inputs), "knowable_at": knowable},
                "previous_event_hash": events[-1]["event_hash"] if events else None,
            }
            event["event_hash"] = _sha256(event)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("ab") as handle:
                handle.write(_canonical(event) + b"\n")
                handle.flush()
                os.fsync(handle.fileno())
        return self._record(event)

    # -- rules ---------------------------------------------------------------------

    def _resolve_arg(self, refs: str | Sequence[str], records: Sequence[Record]) -> Any:
        if isinstance(refs, str):
            return self.resolve(refs, records=records)
        return [self.resolve(ref, records=records) for ref in refs]

    def _check(self, kind: str, data: Mapping[str, Any], inputs: Sequence[str],
               records: Sequence[Record]) -> None:
        if kind not in KINDS:
            raise EvidenceError(f"unknown evidence kind {kind!r}")
        for ref in inputs:
            self.resolve(ref, records=records)  # earlier records only: no forward refs
        if kind == "source" and not data.get("name"):
            raise EvidenceError("a source needs a name")
        if kind == "observation":
            record_id, path = parse_ref(data["source"])
            if path or records[int(record_id[1:]) - 1].kind != "source":
                raise EvidenceError("an observation must reference a source record")
            if not data.get("published_at") or not data.get("values"):
                raise EvidenceError("an observation needs values and published_at")
        if kind == "claim":
            if not data.get("statement") or not data.get("as_of"):
                raise EvidenceError("a claim needs a statement and as_of")
            for name, value in data["stated"].items():
                if name not in data["figures"]:
                    raise EvidenceError(f"stated figure {name!r} has no reference")
                _check_stated(name, value, self.resolve(data["figures"][name], records=records))

    def _knowable(self, kind: str, data: Mapping[str, Any], inputs: Sequence[str],
                  records: Sequence[Record]) -> str | None:
        if kind == "source":
            return None
        if kind == "observation":
            return _iso(data["published_at"])
        times = [records[int(parse_ref(ref)[0][1:]) - 1].knowable_at for ref in inputs]
        known = max((parse_time(t) for t in times if t), default=None)
        if kind == "claim" and known is not None and known > parse_time(data["as_of"]):
            raise LookAheadError(
                f"claim as of {data['as_of']} cites evidence knowable only at {known.isoformat()}")
        return None if known is None else known.isoformat()


def _flatten(values: Iterable[str | Sequence[str]]) -> tuple[str, ...]:
    out: list[str] = []
    for value in values:
        out.extend([value] if isinstance(value, str) else value)
    return tuple(out)


def _check_stated(name: str, stated: Any, actual: Any) -> None:
    """A stated figure must equal the evidence, allowing for the rounding it shows."""
    if isinstance(stated, str) or isinstance(actual, str):
        if str(stated) != str(actual):
            raise EvidenceError(f"stated {name}={stated!r} but evidence is {actual!r}")
        return
    value, truth = _number(stated), _number(actual)
    text = repr(stated)
    places = len(text.split(".")[1]) if "." in text and "e" not in text.lower() else 0
    if abs(value - truth) > 0.5 * 10 ** (-places) + 1e-12:
        raise EvidenceError(f"stated {name}={stated!r} but evidence is {actual!r}")
