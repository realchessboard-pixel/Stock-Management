from datetime import date

import pytest

from swing.backtest.costs import CostSchedule
from swing.backtest.engine import EngineConfigError, RiskConfig, run_backtest
from swing.backtest.strategy import Action
from swing.config.settings import CONFIG_DIR

from .helpers import ScriptedStrategy, days, flat_frame, zero_costs

START = date(2024, 1, 22)
COSTS_FILE = CONFIG_DIR / "costs.toml"


def risk(**kw) -> RiskConfig:
    base = dict(capital=50_000.0, atr_period=2, stop_atr_mult=2.0)
    base.update(kw)
    return RiskConfig(**base)


def run(frames, schedule, cfg=None, costs=None, n_days=None):
    strat = ScriptedStrategy(schedule)
    last = max(max(f.index) for f in frames.values())
    res = run_backtest(frames, strat, cfg or risk(), costs or zero_costs(), START, last)
    return res, strat


# --- timing and fills -------------------------------------------------------

def test_buy_decided_at_close_fills_at_next_open():
    d = days(START, 7)
    frames = {"AAA": flat_frame(d)}
    # ATR needs 3 bars (period 2 + 1), so the first decision is on d[2].
    res, _ = run(frames, {("AAA", d[2]): Action.BUY, ("AAA", d[4]): Action.SELL})
    assert len(res.trades) == 1
    t = res.trades[0]
    assert t.entry_date == d[3]          # decided d[2] close, filled d[3] open
    assert t.exit_date == d[5]           # decided d[4] close, filled d[5] open
    assert t.entry_px == pytest.approx(101.0)
    assert t.reason == "SIGNAL"


def test_strategy_never_sees_bars_after_its_decision_day():
    d = days(START, 6)
    frames = {"AAA": flat_frame(d)}
    _, strat = run(frames, {})
    assert strat.seen, "strategy should have been called"
    for sym, last_seen, n in strat.seen:
        assert last_seen in d
        assert n == d.index(last_seen) + 1  # exactly the bars up to that day


def test_no_fill_on_the_decision_day():
    d = days(START, 6)
    frames = {"AAA": flat_frame(d)}
    res, _ = run(frames, {("AAA", d[2]): Action.BUY, ("AAA", d[3]): Action.SELL})
    # Buy decided d[2] fills d[3]. Sell decided d[3] fills d[4].
    assert res.trades[0].entry_date == d[3]
    assert res.trades[0].exit_date == d[4]


# --- sizing ----------------------------------------------------------------

def test_size_is_capped_at_twenty_percent_of_equity():
    d = days(START, 6)
    # Zero slippage: entry 101, ATR 2, stop 97, risk per share 4. Risk allows 125 shares.
    # Cap is 20% of 50,000 = 10,000, and floor(10,000 / 101) = 99. The cap binds.
    frames = {"AAA": flat_frame(d)}
    res, _ = run(frames, {("AAA", d[2]): Action.BUY, ("AAA", d[4]): Action.SELL})
    assert res.trades[0].qty == 99


def test_size_is_set_by_risk_when_stop_is_wide():
    d = days(START, 6)
    # Bars with range 10 give ATR 10. Entry 100 -> stop 80, risk per share 20.
    # Risk gives floor(500/20) = 25. Cap gives 100. Risk binds.
    frames = {"AAA": flat_frame(d, open_=100.0, high=105.0, low=95.0, close=100.0)}
    res, _ = run(frames, {("AAA", d[2]): Action.BUY, ("AAA", d[4]): Action.SELL})
    assert res.trades[0].qty == 25


def test_max_positions_is_enforced():
    d = days(START, 6)
    symbols = ["A1", "A2", "A3", "A4", "A5", "A6"]
    frames = {s: flat_frame(d) for s in symbols}
    schedule = {(s, d[2]): Action.BUY for s in symbols}
    res, _ = run(frames, schedule)
    assert len(res.open_positions) == 5
    assert any("positions already open" in n for n in res.notes)


def test_invalid_risk_config_rejected():
    with pytest.raises(EngineConfigError):
        RiskConfig(risk_per_trade=0.2)
    with pytest.raises(EngineConfigError):
        RiskConfig(max_positions=0)


# --- stops -----------------------------------------------------------------

def test_gap_through_stop_fills_at_open():
    d = days(START, 7)
    frames = {"AAA": flat_frame(d)}
    # Entry on d[3] at 101, stop 97. On d[4] the open is 90, which is below the stop.
    frames["AAA"].iloc[4, frames["AAA"].columns.get_loc("open")] = 90.0
    frames["AAA"].iloc[4, frames["AAA"].columns.get_loc("low")] = 88.0
    frames["AAA"].iloc[4, frames["AAA"].columns.get_loc("high")] = 91.0
    frames["AAA"].iloc[4, frames["AAA"].columns.get_loc("close")] = 89.0
    res, _ = run(frames, {("AAA", d[2]): Action.BUY})
    t = res.trades[0]
    assert t.reason == "STOP_GAP"
    assert t.exit_px == pytest.approx(90.0)


def test_intraday_stop_fills_at_stop_price():
    d = days(START, 7)
    frames = {"AAA": flat_frame(d)}
    f = frames["AAA"]
    f.iloc[4, f.columns.get_loc("open")] = 100.0
    f.iloc[4, f.columns.get_loc("low")] = 96.0   # touches the stop at 97
    f.iloc[4, f.columns.get_loc("high")] = 101.0
    f.iloc[4, f.columns.get_loc("close")] = 98.0
    res, _ = run(frames, {("AAA", d[2]): Action.BUY})
    t = res.trades[0]
    assert t.reason == "STOP"
    assert t.exit_px == pytest.approx(97.0)


def test_stop_is_fixed_at_entry_not_trailed():
    d = days(START, 8)
    frames = {"AAA": flat_frame(d)}
    f = frames["AAA"]
    # Price rises. A trailing stop would move up. A fixed stop stays at 97.
    for i in range(4, 8):
        f.iloc[i, f.columns.get_loc("open")] = 120.0
        f.iloc[i, f.columns.get_loc("high")] = 122.0
        f.iloc[i, f.columns.get_loc("low")] = 119.0
        f.iloc[i, f.columns.get_loc("close")] = 121.0
    res, _ = run(frames, {("AAA", d[2]): Action.BUY})
    assert res.open_positions[0].stop == pytest.approx(97.0)
    assert res.trades == []


# --- costs and accounting -------------------------------------------------

def test_equity_identity_holds_with_costs_and_slippage():
    d = days(START, 10)
    frames = {"AAA": flat_frame(d), "BBB": flat_frame(d, open_=50.0, high=51.0, low=49.0, close=50.0)}
    costs = CostSchedule.from_toml(COSTS_FILE)
    schedule = {("AAA", d[2]): Action.BUY, ("AAA", d[4]): Action.SELL, ("BBB", d[5]): Action.BUY}
    res, _ = run(frames, schedule, costs=costs)

    closed = sum(t.net_pnl for t in res.trades)
    last_close = {"AAA": 101.0, "BBB": 50.0}
    unrealised = sum(p.qty * (last_close[p.symbol] - p.entry_px) - p.entry_charges for p in res.open_positions)
    expected = 50_000.0 + closed + unrealised
    assert res.daily["equity"].iloc[-1] == pytest.approx(expected, rel=1e-9)


def test_charges_and_slippage_are_reported_separately():
    d = days(START, 8)
    frames = {"AAA": flat_frame(d)}
    costs = CostSchedule.from_toml(COSTS_FILE)
    res, _ = run(frames, {("AAA", d[2]): Action.BUY, ("AAA", d[4]): Action.SELL}, costs=costs)
    t = res.trades[0]
    assert t.charges > 0
    assert t.slippage_cost > 0
    assert t.net_pnl == pytest.approx(t.gross_pnl - t.charges)


def test_no_trades_leaves_capital_unchanged():
    d = days(START, 6)
    res, _ = run({"AAA": flat_frame(d)}, {})
    assert res.trades == []
    assert res.daily["equity"].iloc[-1] == pytest.approx(50_000.0)
    assert (res.daily["positions"] == 0).all()
