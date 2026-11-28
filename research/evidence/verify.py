"""Check an evidence ledger from the file alone, before anything built on it is published.

:func:`audit` replays the hash chain, re-applies every record's rules (references,
point-in-time order, stated figures), and recomputes every computation from its inputs.
It fails closed: the first problem raises :class:`~research.evidence.store.EvidenceError`.
:func:`lineage` lists every record a given record depends on, for a report or a review.
"""

from __future__ import annotations

from dataclasses import dataclass

from research.evidence import ops
from research.evidence.store import EvidenceError, EvidenceStore, Record, parse_ref


@dataclass(frozen=True)
class AuditReport:
    records: int
    computations: int
    claims: int
    head: str | None


def recompute(store: EvidenceStore) -> int:
    """Redo every computation using only records before it; return how many."""
    records = store.records()
    count = 0
    for index, record in enumerate(records):
        if record.kind != "computation":
            continue
        earlier = records[:index]
        args = {}
        for name, refs in record.payload["args"].items():
            if isinstance(refs, str):
                args[name] = store.resolve(refs, records=earlier)
            else:
                args[name] = [store.resolve(ref, records=earlier) for ref in refs]
        expected = ops.run(record.payload["op"], args)
        if not ops.same(expected, record.payload["result"]):
            raise EvidenceError(
                f"{record.id} {record.payload['op']} recorded {record.payload['result']!r}, "
                f"recomputes to {expected!r}")
        count += 1
    return count


def audit(store: EvidenceStore) -> AuditReport:
    total = store.verify()
    computations = recompute(store)
    records = store.records()
    return AuditReport(records=total, computations=computations,
                       claims=sum(record.kind == "claim" for record in records),
                       head=records[-1].event_hash if records else None)


def lineage(store: EvidenceStore, record_id: str) -> list[Record]:
    """``record_id`` and every record it depends on, in ledger order."""
    records = store.records()
    wanted = {store.get(record_id).id}
    for record in reversed(records):
        if record.id in wanted:
            wanted.update(parse_ref(ref)[0] for ref in record.inputs)
    return [record for record in records if record.id in wanted]
