from datetime import date, timedelta

import pandas as pd
import pytest

from swing.backtest.engine import BacktestResult, RiskConfig
from swing.backtest.metrics import benchmark_metrics, buy_and_hold_equity, equity_metrics, strategy_metrics
from swing.backtest.walkforward import expanding_folds, grid_points, neighbours, run_study, split_periods

from .conftest import make_bars
from .helpers import ScriptedStrategy, zero_costs


def _series(values, start=date(2024, 1, 1)):
    idx = [start + timedelta(days=i) for i in range(len(values))]
    return pd.Series(values, index=pd.Index(idx, name="date"), dtype=float)


# --- metrics ---------------------------------------------------------------

def test_total_return_and_drawdown_on_known_curve():
    m = equity_metrics(_series([100, 110, 99, 120]))
    assert m["total_return"] == pytest.approx(0.20)
    assert m["max_drawdown"] == pytest.approx(99 / 110 - 1)


def test_flat_equity_has_zero_sharpe_and_zero_cagr():
    m = equity_metrics(_series([100, 100, 100, 100]))
    assert m["sharpe"] == 0.0
    assert m["cagr"] == pytest.approx(0.0)


def test_sharpe_is_positive_for_a_steady_rise_with_noise():
    m = equity_metrics(_series([100, 101, 100.5, 102, 101.8, 103, 104]))
    assert m["sharpe"] > 0


def test_buy_and_hold_scales_to_capital():
    eq = buy_and_hold_equity(_series([50, 60, 45]), 50_000)
    assert eq.iloc[0] == pytest.approx(50_000)
    assert eq.iloc[-1] == pytest.approx(45_000)


def test_strategy_metrics_with_no_trades_has_no_win_rate():
    daily = pd.DataFrame(
        {"equity": [50_000.0, 50_000.0], "cash": [50_000.0, 50_000.0], "positions": [0, 0]},
        index=pd.Index([date(2024, 1, 1), date(2024, 1, 2)], name="date"),
    )
    res = BacktestResult("x", {}, daily, [], [])
    m = strategy_metrics(res)
    assert m.trades == 0
    assert m.win_rate is None
    assert m.profit_factor is None
    assert m.exposure == 0.0


def test_benchmark_metrics_on_rising_index_is_positive():
    close = make_bars(date(2020, 1, 1), date(2021, 1, 1), drift=0.1)["close"]
    assert benchmark_metrics(close, 50_000)["total_return"] > 0


# --- split and folds -------------------------------------------------------

def test_holdout_is_the_last_two_years_and_excluded_from_development():
    all_dates = [date(2015, 1, 1) + timedelta(days=i) for i in range(365 * 10)]
    s = split_periods(all_dates, holdout_days=730)
    assert s.holdout_end == max(all_dates)
    assert (s.holdout_end - s.holdout_start).days == 729
    assert s.dev_end < s.holdout_start


def test_expanding_folds_train_grows_and_test_follows_train():
    dates = [date(2020, 1, 1) + timedelta(days=i) for i in range(12)]
    folds = expanding_folds(dates, n_folds=3)
    assert len(folds) == 3
    (tr1, te1), (tr2, te2), (tr3, te3) = folds
    assert tr1 == (dates[0], dates[2]) and te1 == (dates[3], dates[5])
    assert tr2 == (dates[0], dates[5]) and te2 == (dates[6], dates[8])
    assert tr3 == (dates[0], dates[8]) and te3 == (dates[9], dates[11])
    for (_, tr_end), (te_start, _) in folds:
        assert tr_end < te_start  # no test day inside its training window


def test_too_little_data_for_folds_is_rejected():
    with pytest.raises(ValueError):
        expanding_folds([date(2020, 1, 1), date(2020, 1, 2)], n_folds=3)


# --- grid and neighbours ---------------------------------------------------

def test_grid_points_is_the_cartesian_product():
    pts = grid_points({"a": [1, 2], "b": ["x", "y", "z"]})
    assert len(pts) == 6


def test_neighbours_step_one_position_in_each_parameter():
    grid = {"a": [1, 2, 3], "b": [10, 20]}
    n = neighbours(grid, {"a": 2, "b": 10})
    assert {"a": 1, "b": 10} in n
    assert {"a": 3, "b": 10} in n
    assert {"a": 2, "b": 20} in n
    assert len(n) == 3


def test_neighbours_at_the_edge_have_fewer_points():
    n = neighbours({"a": [1, 2, 3]}, {"a": 1})
    assert n == [{"a": 2}]


# --- study verdict ---------------------------------------------------------

def test_study_with_no_trades_fails_on_minimum_trades():
    frames = {"AAA": make_bars(date(2019, 1, 1), date(2023, 12, 31))}
    benchmark = frames["AAA"]["close"]
    study = run_study(
        frames=frames,
        factory=lambda p: ScriptedStrategy({}, **p),
        grid={"k": [1, 2, 3]},
        risk=RiskConfig(capital=50_000.0),
        costs=zero_costs(),
        benchmark_close=benchmark,
        min_trades=30,
    )
    assert study.verdict == "FAIL"
    assert study.holdout.trades == 0
    assert any("trades" in r for r in study.reasons)
    # Development and holdout must not overlap.
    assert study.split.dev_end < study.split.holdout_start


def test_report_renders_from_a_study_result():
    from swing.backtest.report import render_report
    from swing.config.settings import load_settings
    from swing.backtest.engine import RiskConfig

    frames = {"AAA": make_bars(date(2019, 1, 1), date(2023, 12, 31))}
    risk = RiskConfig(capital=50_000.0)
    study = run_study(
        frames=frames,
        factory=lambda p: ScriptedStrategy({}, **p),
        grid={"k": [1, 2]},
        risk=risk,
        costs=zero_costs(),
        benchmark_close=frames["AAA"]["close"],
    )
    text = render_report(
        study=study,
        strategy_name="scripted",
        risk=risk,
        costs=zero_costs(),
        settings=load_settings({}),
        universe_warnings=("survivorship warning",),
        data_warnings={"AAA": ["example warning"]},
        failures={"BBB": "not in universe"},
        benchmark_label="BENCH price index",
    )
    assert "verdict=FAIL" in text
    assert "HOLDOUT" in text and "DEVELOPMENT" in text
    assert "excluded BBB" in text


def test_beating_a_losing_benchmark_is_not_enough():
    """Regression: a strategy with a negative Sharpe must FAIL even if the benchmark is worse."""
    from swing.backtest.walkforward import run_study as _run

    frames = {"AAA": make_bars(date(2019, 1, 1), date(2023, 12, 31))}
    falling = pd.Series(
        [100.0 * (0.999 ** i) for i in range(len(frames["AAA"]))], index=frames["AAA"].index
    )
    study = _run(
        frames=frames,
        factory=lambda p: ScriptedStrategy({}, **p),
        grid={"k": [1, 2]},
        risk=RiskConfig(capital=50_000.0),
        costs=zero_costs(),
        benchmark_close=falling,
    )
    assert study.verdict == "FAIL"
    assert any("not above zero" in r for r in study.reasons)
