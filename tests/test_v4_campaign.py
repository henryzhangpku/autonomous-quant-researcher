"""v4 campaigns: staged, frozen, one-use holdout, deflated Sharpe, tamper-evident."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from research.evidence import EvidenceStore, audit
from research.v4 import PITPanel, SyntheticSource
from research.v4 import campaign as campaign_module
from research.v4.campaign import (Campaign, CampaignContract, CampaignError, FrozenContractMismatch,
                                  HoldoutConsumedError, InvalidTransition)
from research.v4.gates import Rules, deflated_sharpe, expected_max_sharpe
from tests.test_v4 import surprise_long

RULES = dict(discovery_rules=Rules(min_trades=20, min_trades_per_year=3),
             validation_rules=Rules(min_trades=10, min_trades_per_year=3, apply_dsr=True),
             holdout_rules=Rules(min_trades=10, min_trades_per_year=3, apply_dsr=True))


def panel(drift: float) -> PITPanel:
    return PITPanel.from_source(SyntheticSource(seed=21, instruments=40, sessions_count=1512,
                                                drift_after_surprise=drift))


def contract(p: PITPanel, **overrides) -> CampaignContract:
    values = dict(campaign_id="post-surprise", panel_hash=p.content_hash,
                  discovery=(date(2020, 1, 1), date(2022, 12, 31)),
                  validation=(date(2023, 1, 1), date(2024, 6, 30)),
                  holdout=(date(2024, 7, 1), date(2025, 12, 31)), **RULES)
    values.update(overrides)
    return CampaignContract(**values)


def momentum(side: str = "long", lookback: int = 20) -> dict:
    return {"schema_version": 4, "clock": {"kind": "daily"},
            "signal": {"op": "gt", "observation": {"obs": "change", "field": "close",
                                                   "lookback": lookback}, "value": 8},
            "position": {"side": side, "holding_sessions": 5}}


@pytest.fixture(scope="module")
def planted() -> PITPanel:
    return panel(0.01)


def test_a_planted_effect_survives_every_stage(tmp_path: Path, planted: PITPanel) -> None:
    c = Campaign(tmp_path, contract(planted), planted)
    good = c.submit(surprise_long())
    assert good["report"]["passed"], good["report"]
    assert c.submit(surprise_long())["reason"] == "duplicate"
    assert c.submit({"schema_version": 4, "code": "rm -rf /"})["reason"] == "formulation"
    c.submit(momentum(lookback=20))
    c.submit(momentum(lookback=40))
    assert c.submit(momentum(lookback=60))["reason"] == "family_quota"
    assert c.state()["trials"] == 3 and c.state()["budget_left"] == 47

    frozen = c.close_discovery()
    assert frozen["candidates"][0]["hash"] == good["hash"] and frozen["trials"] == 3
    with pytest.raises(InvalidTransition):
        c.submit(momentum(lookback=10))
    with pytest.raises(InvalidTransition):
        c.open_holdout(confirm=good["hash"], opened_by="me")

    completed = c.run_validation()
    assert completed["finalist"]["hash"] == good["hash"]
    with pytest.raises(InvalidTransition):
        c.run_validation()
    with pytest.raises(CampaignError):
        c.open_holdout(confirm="0" * 64, opened_by="me")

    store = EvidenceStore(tmp_path / "evidence.jsonl")
    result = c.open_holdout(confirm=c.finalist(), opened_by="reviewer", evidence=store)
    assert result["report"]["passed"] and result["stage"] == "holdout"
    assert {g["name"] for g in result["report"]["gates"]} >= {"deflated_sharpe", "bootstrap", "halves"}
    assert audit(store).computations == 2
    with pytest.raises(HoldoutConsumedError):
        c.open_holdout(confirm=c.finalist(), opened_by="reviewer")
    assert c.state()["phase"] == "done"


def test_nothing_survives_when_nothing_is_planted(tmp_path: Path) -> None:
    null = panel(0.0)
    c = Campaign(tmp_path, contract(null), null)
    assert not c.submit(surprise_long())["report"]["passed"]
    assert c.close_discovery() == {"trials": 1}
    assert c.state()["phase"] == "closed"


def test_each_stage_sees_nothing_after_its_window(tmp_path: Path, planted: PITPanel) -> None:
    c = Campaign(tmp_path, contract(planted), planted)
    for stage in ("discovery", "validation", "holdout"):
        cut = planted.decision_time(c.contract.window(stage)[1])
        later = planted.sessions[-1]
        stage_panel = c._stage_panel(stage)
        assert stage_panel.on_period("SYN00", "close", later, planted.decision_time(later)) is None \
            or later <= c.contract.window(stage)[1]
        assert all(p.published_at <= cut for p in stage_panel._points)


def test_a_holdout_that_crashes_is_still_consumed(tmp_path: Path, planted: PITPanel,
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    c = Campaign(tmp_path, contract(planted), planted)
    c.submit(surprise_long())
    c.close_discovery()
    c.run_validation()
    original = campaign_module.Campaign._run

    def boom(self, document, stage, *args):
        if stage == "holdout":
            raise RuntimeError("disk full")
        return original(self, document, stage, *args)

    monkeypatch.setattr(campaign_module.Campaign, "_run", boom)
    with pytest.raises(RuntimeError):
        c.open_holdout(confirm=c.finalist(), opened_by="reviewer")
    monkeypatch.undo()
    assert "holdout_failed" in c.state()
    with pytest.raises(HoldoutConsumedError):
        c.open_holdout(confirm=c.finalist(), opened_by="reviewer")


def test_contract_panel_and_ledger_are_frozen(tmp_path: Path, planted: PITPanel) -> None:
    c = Campaign(tmp_path, contract(planted), planted)
    c.submit(surprise_long())
    with pytest.raises(FrozenContractMismatch):
        Campaign(tmp_path, contract(planted, cost_bps=1.0), planted)
    with pytest.raises(FrozenContractMismatch):
        Campaign(tmp_path / "other", contract(planted), panel(0.0))
    lines = c.ledger.read_bytes().splitlines()
    event = json.loads(lines[1])
    event["payload"]["report"]["passed"] = not event["payload"]["report"]["passed"]
    c.ledger.write_bytes(b"\n".join([lines[0], json.dumps(event).encode()]) + b"\n")
    with pytest.raises(CampaignError):
        c.state()


def test_budget_and_contract_rules(tmp_path: Path, planted: PITPanel) -> None:
    c = Campaign(tmp_path, contract(planted, discovery_budget=1), planted)
    c.submit(momentum())
    with pytest.raises(InvalidTransition, match="budget"):
        c.submit(surprise_long())
    with pytest.raises(CampaignError, match="chronological"):
        Campaign(tmp_path / "x", contract(planted, validation=(date(2022, 6, 1), date(2023, 1, 1))),
                 planted)


def test_deflated_sharpe_penalises_many_trials() -> None:
    assert expected_max_sharpe(1, 0.04) == 0.0
    assert 0 < expected_max_sharpe(10, 0.04) < expected_max_sharpe(1000, 0.04)
    returns = [0.01, -0.004, 0.006, 0.012, -0.002, 0.008, -0.006, 0.01, 0.003, -0.001] * 3
    alone = deflated_sharpe(returns, trials=1, sharpe_variance=0.0)
    many = deflated_sharpe(returns, trials=500, sharpe_variance=0.25)
    assert alone > 0.95 > many
    assert deflated_sharpe([0.01, 0.01], trials=1, sharpe_variance=0) is None
