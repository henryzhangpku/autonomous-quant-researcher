"""Schema v4: daily and event-time hypotheses on point-in-time data.

- :mod:`research.v4.hypothesis`: the strict JSON contract and its canonical form;
- :mod:`research.v4.pit`: points and events that know when they became public, and the
  :class:`~research.v4.pit.PITSource` interface adapters implement;
- :mod:`research.v4.synthetic`: the deterministic synthetic source shipped here;
- :mod:`research.v4.evaluator`: next-session entry, fixed holding, costs, and a
  look-ahead check on every run;
- :mod:`research.v4.gates`: pure acceptance gates, including the deflated Sharpe ratio;
- :mod:`research.v4.campaign`: discovery, a frozen shortlist, validation, and a holdout
  opened once, on a hash-chained ledger.
"""

from research.v4.campaign import Campaign, CampaignContract, CampaignError
from research.v4.evaluator import Evaluation, LookAheadError, Trade, evaluate, record_evidence
from research.v4.hypothesis import (Hypothesis, HypothesisError, canonical, family,
                                    hypothesis_hash, parse_hypothesis)
from research.v4.pit import Event, PITError, PITPanel, PITSource, Point
from research.v4.gates import Rules, deflated_sharpe
from research.v4.synthetic import SyntheticSource

__all__ = ["Campaign", "CampaignContract", "CampaignError", "Rules", "deflated_sharpe", "Evaluation", "Event", "Hypothesis", "HypothesisError", "LookAheadError", "PITError",
           "PITPanel", "PITSource", "Point", "SyntheticSource", "Trade", "canonical", "evaluate",
           "family", "hypothesis_hash", "parse_hypothesis", "record_evidence"]
