"""Parameter search, walk-forward folds, a single holdout test, and a rule-based verdict.

Periods:
- Holdout: the last ``holdout_days`` of the data (default about 2 years).
  It is used once, after the parameter is chosen on the development period.
- Development: everything before the holdout. It is split into expanding
  train windows, each followed by an unseen test window (walk-forward).

Verdict rules (all must hold to PASS):
1. Holdout Sharpe beats the benchmark Sharpe and is above zero.
2. Holdout has at least ``min_trades`` trades.
3. The chosen parameter's neighbours in the grid have a median development
   Sharpe above zero. A setting that works only at one exact value fails this.

A PASS is not proof of an edge. It only means the rules were not broken.
"""

from __future__ import annotations

import itertools
import statistics
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Callable, Mapping, Sequence

import pandas as pd

from .costs import CostSchedule
from .engine import BacktestResult, RiskConfig, run_backtest
from .metrics import Metrics, strategy_metrics
from .strategy import Strategy

StrategyFactory = Callable[[dict], Strategy]


@dataclass(frozen=True)
class Split:
    dev_start: date
    dev_end: date
    holdout_start: date
    holdout_end: date


def split_periods(all_dates: Sequence[date], holdout_days: int = 730) -> Split:
    if not all_dates:
        raise ValueError("no dates")
    first, last = min(all_dates), max(all_dates)
    holdout_start = last - timedelta(days=holdout_days - 1)
    dev_dates = [d for d in all_dates if d < holdout_start]
    if len(dev_dates) < 2:
        raise ValueError("not enough data before the holdout for development")
    return Split(
        dev_start=first,
        dev_end=max(dev_dates),
        holdout_start=holdout_start,
        holdout_end=last,
    )


def expanding_folds(dev_dates: Sequence[date], n_folds: int = 3) -> list[tuple[tuple[date, date], tuple[date, date]]]:
    """Return (train_window, test_window) pairs. Train always starts at the first development date."""
    ordered = sorted(dev_dates)
    if n_folds < 1 or len(ordered) < n_folds + 1:
        raise ValueError("need at least n_folds + 1 development dates")
    # Split into n_folds + 1 contiguous blocks. The last block absorbs any remainder.
    size = len(ordered) // (n_folds + 1)
    blocks = []
    for k in range(n_folds + 1):
        lo = k * size
        hi = (k + 1) * size if k < n_folds else len(ordered)
        blocks.append(ordered[lo:hi])
    folds = []
    for i in range(n_folds):
        train = [d for b in blocks[: i + 1] for d in b]
        test = blocks[i + 1]
        folds.append(((train[0], train[-1]), (test[0], test[-1])))
    return folds


def grid_points(grid: Mapping[str, Sequence]) -> list[dict]:
    keys = sorted(grid)
    return [dict(zip(keys, values)) for values in itertools.product(*(grid[k] for k in keys))]


def neighbours(grid: Mapping[str, Sequence], point: Mapping) -> list[dict]:
    """Points that differ from ``point`` by one step in exactly one parameter."""
    out = []
    for key, values in grid.items():
        idx = list(values).index(point[key])
        for step in (-1, 1):
            j = idx + step
            if 0 <= j < len(values):
                candidate = dict(point)
                candidate[key] = values[j]
                out.append(candidate)
    return out


def _key(point: Mapping) -> tuple:
    return tuple(sorted(point.items()))


def run_point(
    frames: Mapping[str, pd.DataFrame],
    factory: StrategyFactory,
    point: dict,
    risk: RiskConfig,
    costs: CostSchedule,
    start: date,
    end: date,
) -> BacktestResult:
    return run_backtest(frames, factory(point), risk, costs, start, end, params=point)


@dataclass
class StudyResult:
    split: Split
    grid_dev_sharpe: dict
    chosen: dict
    dev_metrics: Metrics
    fold_metrics: list[tuple[tuple[date, date], Metrics]]
    holdout: Metrics
    benchmark: dict
    verdict: str
    reasons: list[str] = field(default_factory=list)


def run_study(
    frames: Mapping[str, pd.DataFrame],
    factory: StrategyFactory,
    grid: Mapping[str, Sequence],
    risk: RiskConfig,
    costs: CostSchedule,
    benchmark_close: pd.Series,
    holdout_days: int = 730,
    n_folds: int = 3,
    min_trades: int = 30,
) -> StudyResult:
    all_dates = sorted({d for f in frames.values() for d in f.index})
    split = split_periods(all_dates, holdout_days)
    dev_dates = [d for d in all_dates if d <= split.dev_end]

    # Development-period sweep over the whole grid.
    dev_results: dict[tuple, tuple[dict, Metrics]] = {}
    for point in grid_points(grid):
        res = run_point(frames, factory, point, risk, costs, split.dev_start, split.dev_end)
        dev_results[_key(point)] = (point, strategy_metrics(res))
    grid_sharpe = {k: m.sharpe for k, (_, m) in dev_results.items()}
    best_key = max(grid_sharpe, key=grid_sharpe.get)
    chosen, dev_metrics = dev_results[best_key]

    # Walk-forward: choose on each train window, score on the unseen test window.
    fold_metrics = []
    for (tr_start, tr_end), (te_start, te_end) in expanding_folds(dev_dates, n_folds):
        best_point, best_sharpe = None, None
        for point in grid_points(grid):
            res = run_point(frames, factory, point, risk, costs, tr_start, tr_end)
            s = strategy_metrics(res).sharpe
            if best_sharpe is None or s > best_sharpe:
                best_point, best_sharpe = point, s
        test = run_point(frames, factory, best_point, risk, costs, te_start, te_end)
        fold_metrics.append(((te_start, te_end), strategy_metrics(test)))

    # One-time holdout with the parameter chosen on development data.
    holdout_res = run_point(frames, factory, chosen, risk, costs, split.holdout_start, split.holdout_end)
    holdout = strategy_metrics(holdout_res)
    bench_hold = _benchmark_on(benchmark_close, split.holdout_start, split.holdout_end, risk.capital)

    neigh_sharpes = [
        dev_results[_key(n)][1].sharpe for n in neighbours(grid, chosen) if _key(n) in dev_results
    ]
    reasons = []
    passed = True
    if holdout.sharpe <= bench_hold["sharpe"]:
        passed = False
        reasons.append(f"holdout Sharpe {holdout.sharpe:.2f} does not beat benchmark {bench_hold['sharpe']:.2f}")
    if holdout.sharpe <= 0:
        # Beating a losing benchmark is not enough. The strategy must also earn a positive risk-adjusted return.
        passed = False
        reasons.append(f"holdout Sharpe {holdout.sharpe:.2f} is not above zero")
    if holdout.trades < min_trades:
        passed = False
        reasons.append(f"holdout has {holdout.trades} trades, below the {min_trades} minimum")
    if not neigh_sharpes:
        passed = False
        reasons.append("chosen parameter has no neighbours in the grid to test stability")
    elif statistics.median(neigh_sharpes) <= 0:
        passed = False
        reasons.append(f"neighbouring parameters have median development Sharpe {statistics.median(neigh_sharpes):.2f}, not above zero")
    if passed:
        reasons.append("all rules held; this is not proof of an edge")

    return StudyResult(
        split=split,
        grid_dev_sharpe={k: v for k, v in grid_sharpe.items()},
        chosen=chosen,
        dev_metrics=dev_metrics,
        fold_metrics=fold_metrics,
        holdout=holdout,
        benchmark=bench_hold,
        verdict="PASS" if passed else "FAIL",
        reasons=reasons,
    )


def _benchmark_on(close: pd.Series, start: date, end: date, capital: float) -> dict:
    from .metrics import benchmark_metrics

    window = close[[start <= d <= end for d in close.index]]
    return benchmark_metrics(window, capital)
