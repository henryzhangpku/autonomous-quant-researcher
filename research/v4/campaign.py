"""Staged campaigns for v4 hypotheses: discovery, validation, and a holdout opened once.

The contract is frozen first: three chronological date windows, the panel's content
hash, the discovery budget, the shortlist size, the family quota, costs, and the gate
rules for each stage. Then:

1. **Discovery.** Each submitted document is parsed; a formulation failure, an exact
   duplicate, or a family already at its quota is rejected and recorded without spending
   the budget. An admitted candidate is evaluated on the panel *truncated at the end of
   the discovery window*, so nothing from later stages exists for it, and judged by the
   discovery gates.
2. **Shortlist.** Closing discovery freezes up to ``shortlist_size`` gate-passers, ranked
   by their bootstrap lower bound, together with the number of trials and the spread of
   their Sharpe ratios (used by the deflated Sharpe gate later).
3. **Validation.** Only the frozen shortlist is evaluated on the validation window, with
   the deflated Sharpe gate counting every discovery trial. The best passer is the
   finalist; if none passes, the campaign ends.
4. **Holdout.** Opened by an explicit call that names the finalist's hash and who opened
   it. The receipt is written to the ledger *before* evaluation, so a crash or an error
   still consumes the holdout. It cannot be opened twice.

The append-only ledger uses the campaign coordinator's event format (canonical JSON,
SHA-256, ``sequence`` / ``previous_event_hash`` / ``event_hash``); state is rebuilt from
it on every call, and a tampered ledger fails closed.
"""

from __future__ import annotations

import json
import os
import statistics
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from research.v3.campaign import _canonical, _interprocess_lock, _is_hash, _jsonable, _sha256
from research.v4.evaluator import Evaluation, evaluate, record_evidence
from research.v4.gates import Rules, evaluate_gates, sharpe
from research.v4.hypothesis import HypothesisError, canonical, family, parse_hypothesis
from research.v4.pit import PITPanel

STAGES = ("discovery", "validation", "holdout")
PHASES = {  # event type -> phases it may follow
    "campaign_initialized": {None},
    "discovery_attempt": {"discovery"},
    "discovery_result": {"discovery"},
    "shortlist_frozen": {"discovery"},
    "no_discovery_survivor": {"discovery"},
    "validation_result": {"shortlisted"},
    "validation_completed": {"shortlisted"},
    "no_validation_survivor": {"shortlisted"},
    "holdout_receipt": {"validated"},
    "holdout_result": {"holdout_opened"},
    "holdout_failed": {"holdout_opened"},
}
NEXT_PHASE = {
    "campaign_initialized": "discovery", "shortlist_frozen": "shortlisted",
    "no_discovery_survivor": "closed", "validation_completed": "validated",
    "no_validation_survivor": "closed", "holdout_receipt": "holdout_opened",
    "holdout_result": "done", "holdout_failed": "done",
}


class CampaignError(RuntimeError):
    pass


class InvalidTransition(CampaignError):
    pass


class FrozenContractMismatch(CampaignError):
    pass


class HoldoutConsumedError(CampaignError):
    pass


@dataclass(frozen=True)
class CampaignContract:
    campaign_id: str
    panel_hash: str
    discovery: tuple[date, date]
    validation: tuple[date, date]
    holdout: tuple[date, date]
    discovery_budget: int = 50
    shortlist_size: int = 3
    family_quota: int = 2
    cost_bps: float = 5.0
    price_field: str = "close"
    discovery_rules: Rules = field(default_factory=lambda: Rules(min_trades=30))
    validation_rules: Rules = field(default_factory=lambda: Rules(min_trades=20, apply_dsr=True))
    holdout_rules: Rules = field(default_factory=lambda: Rules(min_trades=15, apply_dsr=True))

    def validate(self) -> None:
        if not self.campaign_id or not _is_hash(self.panel_hash):
            raise CampaignError("campaign_id and a SHA-256 panel_hash are required")
        windows = [self.discovery, self.validation, self.holdout]
        for start, end in windows:
            if start > end:
                raise CampaignError("each stage window must start on or before its end")
        for (_, end), (start, _) in zip(windows, windows[1:]):
            if start <= end:
                raise CampaignError("stage windows must be chronological and must not overlap")
        if not 1 <= self.shortlist_size <= 3 or self.discovery_budget < 1 or self.family_quota < 1:
            raise CampaignError("budget >= 1, family quota >= 1, shortlist of one to three")
        if self.cost_bps < 0:
            raise CampaignError("cost_bps must be non-negative")

    def window(self, stage: str) -> tuple[date, date]:
        return {"discovery": self.discovery, "validation": self.validation,
                "holdout": self.holdout}[stage]

    def rules(self, stage: str) -> Rules:
        return {"discovery": self.discovery_rules, "validation": self.validation_rules,
                "holdout": self.holdout_rules}[stage]

    def to_dict(self) -> dict[str, Any]:
        return _jsonable({**asdict(self), "discovery": [d.isoformat() for d in self.discovery],
                          "validation": [d.isoformat() for d in self.validation],
                          "holdout": [d.isoformat() for d in self.holdout]})

    @property
    def contract_hash(self) -> str:
        return _sha256(self.to_dict())


class Campaign:
    """One campaign directory: ``ledger.jsonl`` plus its lock file."""

    def __init__(self, root: Path, contract: CampaignContract, panel: PITPanel):
        contract.validate()
        if panel.content_hash != contract.panel_hash:
            raise FrozenContractMismatch("the panel is not the one the contract froze")
        self.root, self.contract, self.panel = Path(root), contract, panel
        self.ledger = self.root / "ledger.jsonl"
        self._lock = self.root / "ledger.lock"
        self._stage_panels: dict[str, PITPanel] = {}
        with _interprocess_lock(self._lock):
            events = self._events()
            if not events:
                self._append(events, "campaign_initialized",
                             {"contract": contract.to_dict(), "contract_hash": contract.contract_hash})
            elif events[0]["payload"].get("contract_hash") != contract.contract_hash:
                raise FrozenContractMismatch("the contract differs from the one this ledger froze")

    # -- ledger ----------------------------------------------------------------------

    def _events(self) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        if not self.ledger.exists():
            return events
        head, phase = None, None
        for number, line in enumerate(self.ledger.read_bytes().splitlines(), 1):
            try:
                event = json.loads(line)
            except json.JSONDecodeError as exc:
                raise CampaignError(f"ledger line {number} is not JSON") from exc
            body = {k: v for k, v in event.items() if k != "event_hash"}
            if (event.get("sequence") != number or event.get("previous_event_hash") != head
                    or not _is_hash(str(event.get("event_hash"))) or event["event_hash"] != _sha256(body)
                    or _canonical(event) != line):
                raise CampaignError(f"ledger line {number} breaks the hash chain")
            if phase not in PHASES.get(event.get("type"), set()):
                raise CampaignError(f"ledger line {number}: {event.get('type')} after {phase}")
            phase = NEXT_PHASE.get(event["type"], phase)
            head = event["event_hash"]
            events.append(event)
        return events

    def _append(self, events: list[dict[str, Any]], kind: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        phase = self._phase(events)
        if phase not in PHASES[kind]:
            raise InvalidTransition(f"{kind} is not allowed in phase {phase}")
        event: dict[str, Any] = {
            "sequence": len(events) + 1, "type": kind,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "payload": _jsonable(dict(payload)),
            "previous_event_hash": events[-1]["event_hash"] if events else None,
        }
        event["event_hash"] = _sha256(event)
        self.root.mkdir(parents=True, exist_ok=True)
        with self.ledger.open("ab") as handle:
            handle.write(_canonical(event) + b"\n")
            handle.flush()
            os.fsync(handle.fileno())
        events.append(event)
        return event

    @staticmethod
    def _phase(events: list[dict[str, Any]]) -> str | None:
        phase = None
        for event in events:
            phase = NEXT_PHASE.get(event["type"], phase)
        return phase

    def state(self) -> dict[str, Any]:
        events = self._events()
        results = [e["payload"] for e in events if e["type"] == "discovery_result"]
        out: dict[str, Any] = {"phase": self._phase(events), "trials": len(results),
                               "budget_left": self.contract.discovery_budget - len(results),
                               "rejected": sum(e["type"] == "discovery_attempt" for e in events),
                               "passed_discovery": [r["hash"] for r in results if r["report"]["passed"]]}
        for event in events:
            if event["type"] in {"shortlist_frozen", "validation_completed", "holdout_receipt",
                                 "holdout_result", "holdout_failed"}:
                out[event["type"]] = event["payload"]
        return out

    # -- evaluation ------------------------------------------------------------------

    def _stage_panel(self, stage: str) -> PITPanel:
        if stage not in self._stage_panels:
            end = self.contract.window(stage)[1]
            self._stage_panels[stage] = self.panel.truncated(self.panel.decision_time(end))
        return self._stage_panels[stage]

    def _run(self, document: Mapping[str, Any], stage: str, digest: str,
             trials: int = 1, variance: float = 0.0) -> tuple[Evaluation, dict[str, Any]]:
        start, end = self.contract.window(stage)
        h = parse_hypothesis(document)
        result = evaluate(h, self._stage_panel(stage), price_field=self.contract.price_field,
                          cost_bps=self.contract.cost_bps, start=start, end=end)
        report = evaluate_gates(result.trades, self.contract.rules(stage),
                                cost_bps=self.contract.cost_bps, holding=h.holding,
                                seed_parts=(self.contract.contract_hash, digest, stage),
                                trials=trials, sharpe_variance=variance)
        net = [t.net_return for t in result.trades]
        record = {"hash": digest, "stage": stage, "summary": result.summary,
                  "skipped": result.skipped, "lookahead_checked": result.lookahead_checked,
                  "sharpe": sharpe(net), "report": report.to_dict()}
        return result, record

    # -- discovery -------------------------------------------------------------------

    def submit(self, document: Any) -> dict[str, Any]:
        with _interprocess_lock(self._lock):
            events = self._events()
            if self._phase(events) != "discovery":
                raise InvalidTransition("discovery is closed")
            results = [e["payload"] for e in events if e["type"] == "discovery_result"]
            if len(results) >= self.contract.discovery_budget:
                raise InvalidTransition("the discovery budget is spent; close discovery")
            try:
                h = parse_hypothesis(document)
            except HypothesisError as exc:
                return self._append(events, "discovery_attempt",
                                    {"admitted": False, "reason": "formulation", "detail": str(exc),
                                     "document": _jsonable(document)})["payload"]
            digest = _sha256(json.loads(canonical(h)))
            fam = family(h)
            if any(r["hash"] == digest for r in results):
                return self._append(events, "discovery_attempt",
                                    {"admitted": False, "reason": "duplicate", "hash": digest})["payload"]
            if sum(r["family"] == fam for r in results) >= self.contract.family_quota:
                return self._append(events, "discovery_attempt",
                                    {"admitted": False, "reason": "family_quota", "hash": digest,
                                     "family": fam})["payload"]
            _, record = self._run(document, "discovery", digest)
            record.update(family=fam, document=json.loads(canonical(h)))
            return self._append(events, "discovery_result", record)["payload"]

    def close_discovery(self) -> dict[str, Any]:
        with _interprocess_lock(self._lock):
            events = self._events()
            results = [e["payload"] for e in events if e["type"] == "discovery_result"]
            sharpes = [r["sharpe"] for r in results if r["sharpe"] is not None]
            variance = statistics.variance(sharpes) if len(sharpes) > 1 else 0.0
            passed = sorted((r for r in results if r["report"]["passed"]),
                            key=lambda r: (-r["report"]["ranking"], r["hash"]))
            if not passed:
                return self._append(events, "no_discovery_survivor",
                                    {"trials": len(results)})["payload"]
            shortlist = [{"hash": r["hash"], "document": r["document"],
                          "ranking": r["report"]["ranking"]}
                         for r in passed[: self.contract.shortlist_size]]
            return self._append(events, "shortlist_frozen", {
                "candidates": shortlist, "trials": len(results), "sharpe_variance": variance,
                "shortlist_hash": _sha256(shortlist)})["payload"]

    # -- validation ------------------------------------------------------------------

    def run_validation(self) -> dict[str, Any]:
        with _interprocess_lock(self._lock):
            events = self._events()
            frozen = next((e["payload"] for e in events if e["type"] == "shortlist_frozen"), None)
            if frozen is None or self._phase(events) != "shortlisted":
                raise InvalidTransition("validation needs a frozen shortlist and runs once")
            if _sha256(frozen["candidates"]) != frozen["shortlist_hash"]:
                raise CampaignError("the shortlist does not match its hash")
            outcomes = []
            for candidate in frozen["candidates"]:
                _, record = self._run(candidate["document"], "validation", candidate["hash"],
                                      frozen["trials"], frozen["sharpe_variance"])
                outcomes.append(self._append(events, "validation_result", record)["payload"])
            passed = sorted((o for o in outcomes if o["report"]["passed"]),
                            key=lambda o: (-o["report"]["ranking"], o["hash"]))
            if not passed:
                return self._append(events, "no_validation_survivor",
                                    {"evaluated": len(outcomes)})["payload"]
            finalist = next(c for c in frozen["candidates"] if c["hash"] == passed[0]["hash"])
            return self._append(events, "validation_completed", {"finalist": finalist})["payload"]

    def finalist(self) -> str:
        completed = self.state().get("validation_completed")
        if not completed:
            raise InvalidTransition("no finalist yet")
        return completed["finalist"]["hash"]

    # -- holdout ---------------------------------------------------------------------

    def open_holdout(self, *, confirm: str, opened_by: str, evidence: Any = None) -> dict[str, Any]:
        """Open the holdout once. ``confirm`` must be the finalist's hash."""
        with _interprocess_lock(self._lock):
            events = self._events()
            phase = self._phase(events)
            if phase in {"holdout_opened", "done"}:
                raise HoldoutConsumedError("the holdout was already opened")
            if phase != "validated":
                raise InvalidTransition("the holdout opens only after a validation finalist")
            finalist = next(e["payload"]["finalist"] for e in events
                            if e["type"] == "validation_completed")
            if confirm != finalist["hash"] or not opened_by.strip():
                raise CampaignError("confirm with the finalist's hash and say who opens it")
            frozen = next(e["payload"] for e in events if e["type"] == "shortlist_frozen")
            self._append(events, "holdout_receipt",
                         {"hash": finalist["hash"], "opened_by": opened_by.strip()})
            try:
                result, record = self._run(finalist["document"], "holdout", finalist["hash"],
                                           frozen["trials"], frozen["sharpe_variance"])
                if evidence is not None:
                    end = self.contract.holdout[1]
                    record["evidence"] = record_evidence(
                        evidence, result, source=f"campaign {self.contract.campaign_id} holdout",
                        published_at=self.panel.decision_time(end))
            except Exception as exc:  # the receipt stays consumed
                self._append(events, "holdout_failed", {"hash": finalist["hash"], "error": repr(exc)})
                raise
            return self._append(events, "holdout_result", record)["payload"]
