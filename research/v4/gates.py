"""Pure acceptance gates for v4 trade lists, including the deflated Sharpe ratio.

Acceptance is a gate set, not a number: every gate must pass, and a ranking score
only orders candidates that already passed. All arithmetic is deterministic; the
bootstrap seed is derived from the candidate and the stage.

Gates over one stage's trades (net of base costs unless stated):

- ``sample``: at least ``min_trades`` trades;
- ``mean``: positive mean net return;
- ``bootstrap``: positive lower bound (alpha 0.05) of the mean under a block bootstrap
  of weekly outcomes, so overlapping trades are resampled together;
- ``elevated_costs``: positive mean with costs multiplied by ``elevated_cost_multiple``;
- ``halves``: positive mean in both chronological halves;
- ``best_week_removed``: positive total with the single best week dropped;
- ``per_year``: positive mean in every calendar year with at least ``min_trades_per_year``;
- ``deflated_sharpe``: probability that the true Sharpe exceeds the best Sharpe expected
  from ``trials`` unskilled attempts (Bailey and López de Prado, 2014) is at least
  ``min_dsr``. Applied when the stage's rules say so (normally validation and holdout).
"""

from __future__ import annotations

import math
import statistics
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import date
from statistics import NormalDist
from typing import Any, Sequence

from research.prereg.gates import block_bootstrap_lower_bound, bootstrap_seed

EULER_GAMMA = 0.5772156649015329
_N = NormalDist()


@dataclass(frozen=True)
class Rules:
    min_trades: int = 30
    min_trades_per_year: int = 8
    elevated_cost_multiple: float = 2.0
    apply_dsr: bool = False
    min_dsr: float = 0.95


@dataclass(frozen=True)
class Gate:
    name: str
    passed: bool
    value: float | None
    detail: str = ""


@dataclass(frozen=True)
class Report:
    passed: bool
    trades: int
    gates: tuple[Gate, ...] = field(default_factory=tuple)
    ranking: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"passed": self.passed, "trades": self.trades, "ranking": self.ranking,
                "gates": [asdict(g) for g in self.gates]}

    def failures(self) -> list[str]:
        return [g.name for g in self.gates if not g.passed]


# -- statistics -------------------------------------------------------------------------

def sharpe(returns: Sequence[float]) -> float | None:
    """Per-trade Sharpe ratio (not annualised): mean over sample standard deviation."""
    if len(returns) < 2:
        return None
    spread = statistics.stdev(returns)
    return None if spread == 0 else statistics.fmean(returns) / spread


def expected_max_sharpe(trials: int, sharpe_variance: float) -> float:
    """Expected best Sharpe among ``trials`` unskilled attempts with this dispersion."""
    if trials < 1 or sharpe_variance < 0:
        raise ValueError("trials must be >= 1 and the variance non-negative")
    if trials == 1 or sharpe_variance == 0:
        return 0.0
    return math.sqrt(sharpe_variance) * (
        (1 - EULER_GAMMA) * _N.inv_cdf(1 - 1 / trials)
        + EULER_GAMMA * _N.inv_cdf(1 - 1 / (trials * math.e)))


def deflated_sharpe(returns: Sequence[float], *, trials: int, sharpe_variance: float) -> float | None:
    """P(true Sharpe > the best expected by luck), corrected for skew and fat tails."""
    observed = sharpe(returns)
    if observed is None or len(returns) < 3:
        return None
    n = len(returns)
    mean = statistics.fmean(returns)
    sd = statistics.pstdev(returns)
    skew = sum((r - mean) ** 3 for r in returns) / n / sd ** 3
    kurt = sum((r - mean) ** 4 for r in returns) / n / sd ** 4
    benchmark = expected_max_sharpe(trials, sharpe_variance)
    denominator = 1 - skew * observed + (kurt - 1) / 4 * observed ** 2
    if denominator <= 0:
        return None
    return _N.cdf((observed - benchmark) * math.sqrt(n - 1) / math.sqrt(denominator))


def weekly(entries: Sequence[str], values: Sequence[float]) -> list[tuple[date, float]]:
    """Sum of trade outcomes per ISO week of entry, in time order."""
    weeks: dict[date, float] = defaultdict(float)
    for entry, value in zip(entries, values):
        day = date.fromisoformat(entry)
        year, week, _ = day.isocalendar()
        weeks[date.fromisocalendar(year, week, 1)] += value
    return sorted(weeks.items())


# -- gates ------------------------------------------------------------------------------

def evaluate_gates(trades: Sequence[Any], rules: Rules, *, cost_bps: float, holding: int,
                   seed_parts: Sequence[str], trials: int = 1,
                   sharpe_variance: float = 0.0) -> Report:
    """``trades`` are :class:`research.v4.evaluator.Trade` (anything with entry, gross, net)."""
    ordered = sorted(trades, key=lambda t: (t.entry, t.instrument))
    net = [t.net_return for t in ordered]
    gates: list[Gate] = [Gate("sample", len(net) >= rules.min_trades, float(len(net)),
                              f"floor {rules.min_trades}")]
    if len(net) < max(rules.min_trades, 2):
        return Report(False, len(net), tuple(gates))

    mean = statistics.fmean(net)
    gates.append(Gate("mean", mean > 0, mean))

    week_values = [v for _, v in weekly([t.entry for t in ordered], net)]
    block = max(1, math.ceil(holding / 5))
    lower = block_bootstrap_lower_bound(week_values, block=block,
                                        seed=bootstrap_seed(*seed_parts, "base"))
    gates.append(Gate("bootstrap", lower > 0, lower, f"weekly blocks of {block}"))

    extra = (rules.elevated_cost_multiple - 1) * 2 * cost_bps / 1e4
    elevated = mean - extra
    gates.append(Gate("elevated_costs", elevated > 0, elevated,
                      f"{rules.elevated_cost_multiple:g}x costs"))

    half = len(net) // 2
    halves = (statistics.fmean(net[:half]), statistics.fmean(net[half:]))
    gates.append(Gate("halves", min(halves) > 0, min(halves),
                      f"first {halves[0]:.6f}, second {halves[1]:.6f}"))

    weeks = sorted(week_values)
    without_best = math.fsum(weeks[:-1])
    gates.append(Gate("best_week_removed", without_best > 0, without_best))

    years: dict[str, list[float]] = defaultdict(list)
    for t in ordered:
        years[t.entry[:4]].append(t.net_return)
    counted = {y: statistics.fmean(v) for y, v in years.items() if len(v) >= rules.min_trades_per_year}
    worst = min(counted.values()) if counted else None
    gates.append(Gate("per_year", bool(counted) and worst is not None and worst > 0, worst,
                      ", ".join(f"{y} {m:.6f}" for y, m in sorted(counted.items()))))

    if rules.apply_dsr:
        dsr = deflated_sharpe(net, trials=trials, sharpe_variance=sharpe_variance)
        gates.append(Gate("deflated_sharpe", dsr is not None and dsr >= rules.min_dsr, dsr,
                          f"{trials} trials, threshold {rules.min_dsr}"))

    passed = all(g.passed for g in gates)
    return Report(passed, len(net), tuple(gates), ranking=lower if passed else None)
