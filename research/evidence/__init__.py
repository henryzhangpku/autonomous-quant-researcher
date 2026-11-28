"""Evidence records: numbered, hash-chained, point-in-time facts that research cites.

See :mod:`research.evidence.store` for the record kinds and rules,
:mod:`research.evidence.ops` for the operations a computation may name, and
:mod:`research.evidence.verify` for the audit run before anything is published.
"""

from research.evidence.store import EvidenceError, EvidenceStore, LookAheadError, Record
from research.evidence.verify import AuditReport, audit, lineage, recompute

__all__ = ["AuditReport", "EvidenceError", "EvidenceStore", "LookAheadError", "Record",
           "audit", "lineage", "recompute"]
