"""Schema v4: strict contract, point-in-time reads, honest timing, look-ahead check."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from research.evidence import EvidenceStore, audit
from research.v4 import (Event, HypothesisError, LookAheadError, PITError, PITPanel, Point,
                         SyntheticSource, canonical, evaluate, family, hypothesis_hash,
                         parse_hypothesis, record_evidence)

UTC = timezone.utc


def surprise_long(threshold: float = 1.0, holding: int = 3) -> dict:
    return {
        "schema_version": 4,
        "clock": {"kind": "event", "event": "earnings"},
        "signal": {"op": "gt", "observation": {"obs": "event", "field": "surprise"},
                   "value": threshold},
        "position": {"side": "long", "holding_sessions": holding},
    }


def daily_momentum() -> dict:
    return {
        "schema_version": 4,
        "clock": {"kind": "daily"},
        "signal": {"op": "and", "args": [
            {"op": "gt", "observation": {"obs": "change", "field": "close", "lookback": 20}, "value": 5},
            {"op": "gte", "observation": {"obs": "rank", "field": "close"}, "value": 0.5},
        ]},
        "position": {"side": "short", "holding_sessions": 5},
    }


# -- contract ---------------------------------------------------------------------------

def test_documents_canonicalise_and_hash_stably() -> None:
    a = daily_momentum()
    b = daily_momentum()
    b["signal"]["args"].reverse()
    b["signal"]["args"][0]["value"] = 0.5  # rank 0.5 written first now; 5.0 vs 5 below
    b["signal"]["args"][1]["value"] = 5.0
    assert canonical(a) == canonical(b) and hypothesis_hash(a) == hypothesis_hash(b)
    assert family(a) == family(b) == "daily|and/gt/gte|change:close+rank:close|short"


@pytest.mark.parametrize("mutate", [
    lambda d: d.update(code="print(1)"),
    lambda d: d.update(schema_version=3),
    lambda d: d["clock"].update(kind="hourly"),
    lambda d: d["position"].update(side="flat"),
    lambda d: d["position"].update(holding_sessions=0),
    lambda d: d["signal"].update(op="not"),
    lambda d: d["signal"]["args"][0]["observation"].update(lookback=1000),
    lambda d: d["signal"]["args"][0]["observation"].update(field="Close Price"),
    lambda d: d["signal"]["args"][0].update(value=float("nan")),
    lambda d: d["signal"]["args"].append(d["signal"]["args"][0]),
    lambda d: d["signal"]["args"][0].update(observation={"obs": "event", "field": "surprise"}),
])
def test_unsafe_or_unsupported_documents_are_refused(mutate) -> None:
    document = daily_momentum()
    mutate(document)
    with pytest.raises(HypothesisError):
        parse_hypothesis(document)


# -- point in time ----------------------------------------------------------------------

def _t(day: date, hour: int = 21) -> datetime:
    return datetime(day.year, day.month, day.day, hour, tzinfo=UTC)


def test_reads_see_only_what_was_published_and_restatements_replace() -> None:
    q = date(2024, 3, 29)
    panel = PITPanel([
        Point("A", "sales", q, _t(date(2024, 4, 25)), 100.0),
        Point("A", "sales", q, _t(date(2024, 7, 30)), 90.0),  # restated
    ], sessions=[date(2024, 4, 24), date(2024, 4, 25), date(2024, 8, 1)])
    assert panel.value("A", "sales", _t(date(2024, 4, 24))) is None
    assert panel.value("A", "sales", _t(date(2024, 4, 25))) == 100.0
    assert panel.value("A", "sales", _t(date(2024, 8, 1))) == 90.0
    assert panel.truncated(_t(date(2024, 5, 1))).value("A", "sales", _t(date(2024, 8, 1))) == 100.0


def test_data_that_breaks_the_rules_is_refused() -> None:
    day = date(2024, 1, 5)
    with pytest.raises(PITError, match="before its period ends"):
        PITPanel([Point("A", "close", day, _t(day - timedelta(days=1)), 1.0)])
    with pytest.raises(PITError, match="timezone"):
        PITPanel([Point("A", "close", day, datetime(2024, 1, 5, 21), 1.0)])
    with pytest.raises(PITError, match="finite"):
        PITPanel([Point("A", "close", day, _t(day), float("inf"))])
    with pytest.raises(PITError):
        PITPanel([], [Event("A", "earnings", _t(day), {"surprise": float("nan")})])


# -- evaluation -------------------------------------------------------------------------

def test_timing_is_next_session_entry_and_fixed_holding() -> None:
    source = SyntheticSource(seed=3, instruments=2, sessions_count=200)
    panel = PITPanel.from_source(source)
    result = evaluate(surprise_long(threshold=-10.0, holding=3), panel, cost_bps=0)
    assert result.trades and result.lookahead_checked > 0
    events = {(e.instrument, e.published_at) for e in source.events()}
    sessions = panel.sessions
    for trade in result.trades:
        decided = sessions.index(date.fromisoformat(trade.decided))
        assert trade.entry == sessions[decided + 1].isoformat()
        assert trade.exit == sessions[decided + 4].isoformat()
        # the decision session is the first whose close follows the event's publication
        trigger = max(t for i, t in events if i == trade.instrument and t <= panel.decision_time(sessions[decided]))
        assert trigger > panel.decision_time(sessions[decided - 1])
        assert trade.gross_return == pytest.approx(trade.exit_price / trade.entry_price - 1)


def test_costs_are_charged_on_both_sides_and_short_flips_sign() -> None:
    panel = PITPanel.from_source(SyntheticSource(seed=5, instruments=3, sessions_count=300))
    long_doc = surprise_long(threshold=-10.0)
    short_doc = dict(long_doc, position={"side": "short", "holding_sessions": 3})
    longs = evaluate(long_doc, panel, cost_bps=10).trades
    shorts = evaluate(short_doc, panel, cost_bps=10).trades
    for lt, st in zip(longs, shorts):
        assert lt.net_return == pytest.approx(lt.gross_return - 0.002)
        assert st.gross_return == pytest.approx(-lt.gross_return)


def test_a_planted_effect_is_found_and_absent_without_it() -> None:
    planted = PITPanel.from_source(SyntheticSource(seed=11, drift_after_surprise=0.01))
    clean = PITPanel.from_source(SyntheticSource(seed=11))
    found = evaluate(surprise_long(), planted).summary
    null = evaluate(surprise_long(), clean).summary
    assert found["trades"] == null["trades"] > 5
    assert found["mean_net_return"] > 0.015 > null["mean_net_return"]


def test_the_lookahead_check_catches_a_read_that_sees_the_future() -> None:
    class Leaky(PITPanel):
        def history(self, instrument, name, at, count):  # ignores `at`: reads everything
            return super().history(instrument, name, datetime(2100, 1, 1, tzinfo=UTC), count)

    source = SyntheticSource(seed=2, instruments=3, sessions_count=150)
    honest = PITPanel.from_source(source)
    leaky = Leaky(source.points(), source.events(), source.sessions())
    assert evaluate(daily_momentum(), honest, lookahead_samples=None).lookahead_checked == 150
    with pytest.raises(LookAheadError):
        evaluate(daily_momentum(), leaky)  # the default sample catches it
    with pytest.raises(LookAheadError):
        evaluate(daily_momentum(), leaky, lookahead_samples=None)


def test_results_are_deterministic_and_go_into_the_evidence_ledger(tmp_path) -> None:
    panel = PITPanel.from_source(SyntheticSource(seed=4))
    first, second = evaluate(daily_momentum(), panel), evaluate(daily_momentum(), panel)
    assert first.to_dict() == second.to_dict()
    store = EvidenceStore(tmp_path / "evidence.jsonl")
    ids = record_evidence(store, first, source="synthetic(seed=4)",
                          published_at=panel.decision_time(panel.sessions[-1]))
    assert store.resolve(f"prev:{ids['mean']}.result") == pytest.approx(first.summary["mean_net_return"])
    assert audit(store).computations == 2
