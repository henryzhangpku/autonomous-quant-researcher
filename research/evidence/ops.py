"""Registered pure operations a computation record may name.

A computation is only as trustworthy as the ability to redo it, so the evidence store
accepts a derived value only when it names an operation here and the operation, run on
the referenced inputs, returns the same value. Operations are deterministic functions
of their arguments: no clock, no I/O, no randomness. Add new ones with :func:`register`.
"""

from __future__ import annotations

import math
import statistics
from typing import Any, Callable, Mapping, Sequence

from research.evidence.store import EvidenceError, _number

Operation = Callable[..., Any]
_REGISTRY: dict[str, Operation] = {}
REL_TOL = 1e-9
ABS_TOL = 1e-12


def register(name: str) -> Callable[[Operation], Operation]:
    def wrap(func: Operation) -> Operation:
        if name in _REGISTRY:
            raise ValueError(f"operation {name!r} is already registered")
        _REGISTRY[name] = func
        return func
    return wrap


def names() -> tuple[str, ...]:
    return tuple(sorted(_REGISTRY))


def run(name: str, args: Mapping[str, Any]) -> Any:
    if name not in _REGISTRY:
        raise EvidenceError(f"unregistered operation {name!r}")
    try:
        return _REGISTRY[name](**args)
    except EvidenceError:
        raise
    except (TypeError, ValueError, ZeroDivisionError, statistics.StatisticsError) as exc:
        raise EvidenceError(f"operation {name} failed: {exc}") from exc


def same(a: Any, b: Any) -> bool:
    """Equal up to floating-point noise, element by element."""
    if isinstance(a, Mapping) and isinstance(b, Mapping):
        return a.keys() == b.keys() and all(same(a[key], b[key]) for key in a)
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        return len(a) == len(b) and all(same(x, y) for x, y in zip(a, b))
    if isinstance(a, bool) or isinstance(b, bool):
        return a is b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return math.isclose(a, b, rel_tol=REL_TOL, abs_tol=ABS_TOL)
    return a == b


def _series(values: Sequence[Any], minimum: int = 1) -> list[float]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise EvidenceError("expected a list of numbers")
    out = [_number(value) for value in values]
    if len(out) < minimum:
        raise EvidenceError(f"need at least {minimum} values, got {len(out)}")
    return out


@register("add")
def _add(a: Any, b: Any) -> float:
    return _number(a) + _number(b)


@register("subtract")
def _subtract(a: Any, b: Any) -> float:
    return _number(a) - _number(b)


@register("multiply")
def _multiply(a: Any, b: Any) -> float:
    return _number(a) * _number(b)


@register("ratio")
def _ratio(numerator: Any, denominator: Any) -> float:
    return _number(numerator) / _number(denominator)


@register("pct_change")
def _pct_change(start: Any, end: Any) -> float:
    return _number(end) / _number(start) - 1.0


@register("log_return")
def _log_return(start: Any, end: Any) -> float:
    return math.log(_number(end) / _number(start))


@register("sum")
def _sum(values: Sequence[Any]) -> float:
    return math.fsum(_series(values))


@register("mean")
def _mean(values: Sequence[Any]) -> float:
    return statistics.fmean(_series(values))


@register("stdev")
def _stdev(values: Sequence[Any]) -> float:
    """Sample standard deviation."""
    return statistics.stdev(_series(values, 2))


@register("min")
def _min(values: Sequence[Any]) -> float:
    return min(_series(values))


@register("max")
def _max(values: Sequence[Any]) -> float:
    return max(_series(values))


@register("returns")
def _returns(prices: Sequence[Any]) -> list[float]:
    """Simple period returns of a price series."""
    series = _series(prices, 2)
    return [b / a - 1.0 for a, b in zip(series, series[1:])]


@register("sharpe")
def _sharpe(returns: Sequence[Any], periods_per_year: Any) -> float:
    """Annualised Sharpe ratio of period returns, zero risk-free rate."""
    series = _series(returns, 2)
    return statistics.fmean(series) / statistics.stdev(series) * math.sqrt(_number(periods_per_year))


@register("max_drawdown")
def _max_drawdown(prices: Sequence[Any]) -> float:
    """Largest peak-to-trough fall of a price or equity series, as a negative fraction."""
    peak, worst = -math.inf, 0.0
    for value in _series(prices):
        peak = max(peak, value)
        worst = min(worst, value / peak - 1.0)
    return worst
