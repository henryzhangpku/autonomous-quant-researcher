"""Evidence records: chained, recomputable, point in time, and closed to tampering."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from research.evidence import EvidenceError, EvidenceStore, LookAheadError, audit, lineage
from research.evidence import ops
from research.v3.campaign import _canonical, _sha256

T0 = "2024-01-02T21:00:00+00:00"
T1 = "2024-01-03T21:00:00+00:00"
T2 = "2024-01-04T21:00:00+00:00"


def seeded(tmp_path: Path) -> EvidenceStore:
    store = EvidenceStore(tmp_path / "evidence.jsonl")
    store.source("synthetic-closes", content_sha256="0" * 64, retrieved_at=T2)
    store.observe("prev:e1", {"close": 100.0}, published_at=T0, period="2024-01-02")
    store.observe("prev:e1", {"close": 102.0}, published_at=T1, period="2024-01-03")
    store.observe("prev:e1", {"close": 99.0}, published_at=T2, period="2024-01-04")
    store.compute("pct_change", {"start": "prev:e2.values.close", "end": "prev:e3.values.close"},
                  0.02)
    return store


def test_records_are_numbered_chained_and_audit_clean(tmp_path: Path) -> None:
    store = seeded(tmp_path)
    claim = store.claim("Up {move} on the day.", {"move": "prev:e5.result"}, as_of=T1,
                        stated={"move": 0.02})
    assert [record.id for record in store.records()] == ["e1", "e2", "e3", "e4", "e5", "e6"]
    assert claim.knowable_at == T1
    report = audit(store)
    assert (report.records, report.computations, report.claims) == (6, 1, 1)
    events = [json.loads(line) for line in store.path.read_bytes().splitlines()]
    assert events[0]["previous_event_hash"] is None
    assert all(b["previous_event_hash"] == a["event_hash"] for a, b in zip(events, events[1:]))


def test_references_resolve_paths_and_list_items(tmp_path: Path) -> None:
    store = seeded(tmp_path)
    returns = store.compute("returns", {"prices": ["prev:e2.values.close", "prev:e3.values.close",
                                                   "prev:e4.values.close"]},
                            [0.02, 99.0 / 102.0 - 1.0])
    assert store.resolve(f"prev:{returns.id}.result.1") == pytest.approx(99 / 102 - 1)
    for bad in ("e2", "prev:e99", "prev:e2.values.open", "prev:e2..x", "prev:e0"):
        with pytest.raises(EvidenceError):
            store.resolve(bad)


def test_a_wrong_computation_is_refused_when_written(tmp_path: Path) -> None:
    store = seeded(tmp_path)
    with pytest.raises(EvidenceError, match="does not match"):
        store.compute("pct_change", {"start": "prev:e2.values.close",
                                     "end": "prev:e4.values.close"}, 0.0)
    with pytest.raises(EvidenceError, match="unregistered"):
        store.compute("magic", {"x": "prev:e2.values.close"}, 1.0)
    assert len(store.records()) == 5


def test_references_point_only_backwards(tmp_path: Path) -> None:
    store = seeded(tmp_path)
    with pytest.raises(EvidenceError, match="does not exist"):
        store.observe("prev:e7", {"close": 1.0}, published_at=T0)
    with pytest.raises(EvidenceError, match="must reference a source"):
        store.observe("prev:e2", {"close": 1.0}, published_at=T0)


def test_a_claim_before_its_evidence_was_public_is_look_ahead(tmp_path: Path) -> None:
    store = seeded(tmp_path)
    with pytest.raises(LookAheadError):
        store.claim("Up {move}.", {"move": "prev:e5.result"}, as_of=T0)  # e3 is public at T1
    with pytest.raises(EvidenceError, match="timezone"):
        store.claim("Up.", {"move": "prev:e5.result"}, as_of="2024-01-05T00:00:00")


def test_stated_figures_must_match_the_evidence_to_their_rounding(tmp_path: Path) -> None:
    store = seeded(tmp_path)
    store.claim("Closed at {c}.", {"c": "prev:e3.values.close"}, as_of=T2, stated={"c": 102})
    with pytest.raises(EvidenceError, match="stated"):
        store.claim("Closed at {c}.", {"c": "prev:e3.values.close"}, as_of=T2, stated={"c": 103})
    with pytest.raises(EvidenceError, match="stated"):
        store.claim("Up {m}.", {"m": "prev:e5.result"}, as_of=T2, stated={"m": 0.03})
    with pytest.raises(EvidenceError, match="no reference"):
        store.claim("Up {m}.", {}, as_of=T2, stated={"m": 0.02})


def _rewrite(path: Path, index: int, mutate) -> None:
    lines = path.read_bytes().splitlines()
    event = json.loads(lines[index])
    mutate(event)
    lines[index] = _canonical(event)
    path.write_bytes(b"\n".join(lines) + b"\n")


def test_editing_a_value_breaks_the_chain(tmp_path: Path) -> None:
    store = seeded(tmp_path)
    _rewrite(store.path, 2, lambda e: e["payload"]["data"]["values"].update(close=110.0))
    with pytest.raises(EvidenceError, match="integrity"):
        audit(store)


def test_a_rehashed_forgery_still_fails_recomputation(tmp_path: Path) -> None:
    """Rewriting a value and re-sealing the whole chain cannot hide a stale computation."""
    store = seeded(tmp_path)
    lines = [json.loads(line) for line in store.path.read_bytes().splitlines()]
    lines[2]["payload"]["data"]["values"]["close"] = 110.0
    head = None
    for event in lines:
        event["previous_event_hash"] = head
        event.pop("event_hash")
        event["event_hash"] = head = _sha256(event)
    store.path.write_bytes(b"".join(_canonical(e) + b"\n" for e in lines))
    with pytest.raises(EvidenceError, match="recomputes"):
        audit(store)


def test_removing_or_reordering_lines_fails(tmp_path: Path) -> None:
    store = seeded(tmp_path)
    lines = store.path.read_bytes().splitlines()
    store.path.write_bytes(b"\n".join(lines[:2] + lines[3:]) + b"\n")
    with pytest.raises(EvidenceError):
        store.records()
    store.path.write_bytes(b"\n".join([lines[1], lines[0]] + lines[2:]) + b"\n")
    with pytest.raises(EvidenceError):
        store.records()


def test_lineage_lists_every_upstream_record(tmp_path: Path) -> None:
    store = seeded(tmp_path)
    claim = store.claim("Up {m}.", {"m": "prev:e5.result"}, as_of=T2)
    assert [r.id for r in lineage(store, claim.id)] == ["e1", "e2", "e3", "e5", claim.id]


def test_operations_are_deterministic_and_checked() -> None:
    assert ops.run("max_drawdown", {"prices": [100, 120, 90, 130]}) == pytest.approx(-0.25)
    assert ops.run("sharpe", {"returns": [0.01, -0.01, 0.02], "periods_per_year": 252}) > 0
    with pytest.raises(EvidenceError):
        ops.run("mean", {"values": [1.0, float("nan")]})
    with pytest.raises(EvidenceError):
        ops.run("ratio", {"numerator": 1, "denominator": 0})
    assert ops.same([1.0, {"a": 2.0}], [1.0 + 1e-13, {"a": 2.0}])
    assert not ops.same(True, 1)


def test_cli_audits_and_fails_closed(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from research.cli import main

    store = seeded(tmp_path)
    assert main(["evidence", str(store.path), "--lineage", "e5"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "verified" and [r["id"] for r in out["lineage"]] == ["e1", "e2", "e3", "e5"]
    _rewrite(store.path, 1, lambda e: e["payload"]["data"]["values"].update(close=1.0))
    assert main(["evidence", str(store.path)]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "failed"
