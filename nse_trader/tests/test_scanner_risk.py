"""Scanner features, signal construction and every risk guardrail."""

from __future__ import annotations

import dataclasses
from datetime import datetime

import numpy as np
import pandas as pd
import pytest

from nse_trader.config import IST, Direction, Product, Timeframe, default_cost_schedules
from nse_trader.costs import IndianCostModel
from nse_trader.indicators import rsi
from nse_trader.risk_manager import AccountState, RiskManager
from nse_trader.scanner import TradeSignal, compute_feature_frame, evaluate_bar, rank_results
from nse_trader.config import load_settings

from .conftest import synthetic_daily

MONDAY_10AM = datetime(2024, 1, 8, 10, 0, tzinfo=IST)
ROW_TS = datetime(2024, 1, 8, tzinfo=IST)
DEFAULTS = load_settings({})


def feature_row(**overrides: float) -> pd.Series:
    """A bullish, fully passing feature row, with selected fields overridden."""
    values = dict(
        open=499.0, high=503.0, low=497.0, close=500.0, volume=3_000_000.0,
        ema_fast=502.0, ema_slow=498.0, ema_spread_pct=0.8, ema_slope_pct=0.4,
        rsi=58.0, atr=10.0, atr_pct=2.0, vwap_ref=499.0, vwap_distance_pct=0.2,
        rel_volume=2.0, avg_daily_volume=5_000_000.0, day_change_pct=0.5,
    )
    values.update(overrides)
    return pd.Series(values)


def bearish_row(**overrides: float) -> pd.Series:
    """Mirror image of feature_row, for short setups."""
    values = dict(
        ema_fast=498.0, ema_slow=502.0, ema_spread_pct=-0.8, ema_slope_pct=-0.4,
        rsi=42.0, vwap_ref=501.0, vwap_distance_pct=-0.2, day_change_pct=-0.5,
    )
    values.update(overrides)
    return feature_row(**values)


# ----- indicators and features -------------------------------------------
def test_features_are_causal_no_lookahead() -> None:
    """Features at bar t must be identical whether or not later bars exist."""
    frame = synthetic_daily(320, seed=3)
    full = compute_feature_frame(frame, frame, Timeframe.DAILY, DEFAULTS.strategy)
    for t in (150, 220, 300):
        truncated = compute_feature_frame(frame.iloc[: t + 1], frame.iloc[: t + 1], Timeframe.DAILY, DEFAULTS.strategy)
        left = full.iloc[t]
        right = truncated.iloc[-1]
        for col in ("ema_fast", "ema_slow", "rsi", "atr", "rel_volume", "vwap_ref", "avg_daily_volume"):
            if pd.isna(left[col]):
                assert pd.isna(right[col]), col
            else:
                assert left[col] == pytest.approx(right[col], rel=1e-12), col


def test_rsi_stays_within_bounds() -> None:
    close = pd.Series(synthetic_daily(200, seed=5)["close"].values)
    values = rsi(close, 14).dropna()
    assert ((values >= 0) & (values <= 100)).all()


def test_rsi_of_monotonic_rise_is_100() -> None:
    close = pd.Series(np.arange(1.0, 60.0))
    assert rsi(close, 14).iloc[-1] == pytest.approx(100.0)


# ----- evaluation --------------------------------------------------------
def test_passing_long_setup_has_correct_stop_target_geometry() -> None:
    res = evaluate_bar("TEST", feature_row(), Timeframe.DAILY, DEFAULTS.strategy, DEFAULTS.risk,
                       Product.DELIVERY, False, ROW_TS)
    assert res.passed, res.rejections
    sig = res.signal
    assert sig is not None and sig.direction is Direction.LONG
    assert sig.stop_loss < sig.entry_price < sig.target_price
    assert sig.stop_loss == pytest.approx(485.0)  # 1.5 x ATR(10) below close
    assert sig.target_price == pytest.approx(530.0)  # 2R above entry
    assert sig.gross_reward_risk == pytest.approx(2.0)
    assert 0 < res.score <= 100
    assert len(sig.reasons) == 6


def test_low_volatility_is_rejected_as_dead_stock() -> None:
    res = evaluate_bar("TEST", feature_row(atr=1.0, atr_pct=0.2), Timeframe.DAILY,
                       DEFAULTS.strategy, DEFAULTS.risk, Product.DELIVERY, False, ROW_TS)
    assert not res.passed
    assert any("ATR" in r for r in res.rejections)


def test_intraday_uses_intraday_volatility_band() -> None:
    """A 0.2% ATR is normal on 5-minute bars and must not be rejected as dead."""
    intraday_row = feature_row(atr=1.0, atr_pct=0.2)
    res = evaluate_bar("TEST", intraday_row, Timeframe.INTRADAY_5M, DEFAULTS.strategy, DEFAULTS.risk,
                       Product.INTRADAY, False, ROW_TS)
    assert not any("ATR" in r for r in res.rejections)
    daily = evaluate_bar("TEST", intraday_row, Timeframe.DAILY, DEFAULTS.strategy, DEFAULTS.risk,
                         Product.DELIVERY, False, ROW_TS)
    assert any("ATR" in r for r in daily.rejections)


def test_erratic_stock_is_rejected() -> None:
    res = evaluate_bar("TEST", feature_row(atr=40.0, atr_pct=8.0), Timeframe.DAILY,
                       DEFAULTS.strategy, DEFAULTS.risk, Product.DELIVERY, False, ROW_TS)
    assert not res.passed and any("ATR" in r for r in res.rejections)


def test_illiquid_or_low_price_is_rejected() -> None:
    res = evaluate_bar("TEST", feature_row(avg_daily_volume=10_000.0, close=20.0, low=19.0, high=21.0),
                       Timeframe.DAILY, DEFAULTS.strategy, DEFAULTS.risk, Product.DELIVERY, False, ROW_TS)
    assert not res.passed
    assert any("liquidity" in r for r in res.rejections)
    assert any("price" in r for r in res.rejections)


def test_short_setup_rejected_for_delivery_and_allowed_for_intraday() -> None:
    delivery = evaluate_bar("TEST", bearish_row(), Timeframe.DAILY, DEFAULTS.strategy, DEFAULTS.risk,
                            Product.DELIVERY, False, ROW_TS)
    assert not delivery.passed
    assert any("short" in r for r in delivery.rejections)

    # 5-minute bars: ATR is a fraction of a percent of price, so use an intraday-sized row.
    intraday = evaluate_bar("TEST", bearish_row(atr=2.0, atr_pct=0.4), Timeframe.INTRADAY_5M,
                            DEFAULTS.strategy, DEFAULTS.risk, Product.INTRADAY, True, ROW_TS)
    assert intraday.passed, intraday.rejections
    sig = intraday.signal
    assert sig is not None and sig.direction is Direction.SHORT
    assert sig.stop_loss > sig.entry_price > sig.target_price


def test_rank_orders_passing_results_by_score() -> None:
    # Lower the threshold so both the strong and the weak setup pass; ranking is what is tested.
    params = dataclasses.replace(DEFAULTS.strategy, min_score=0.0)
    strong = evaluate_bar("STRONG", feature_row(rel_volume=3.0), Timeframe.DAILY, params,
                          DEFAULTS.risk, Product.DELIVERY, False, ROW_TS)
    weak = evaluate_bar("WEAK", feature_row(rel_volume=1.3, ema_slope_pct=0.05), Timeframe.DAILY,
                        params, DEFAULTS.risk, Product.DELIVERY, False, ROW_TS)
    failing = evaluate_bar("FAIL", feature_row(rsi=20.0), Timeframe.DAILY, params,
                           DEFAULTS.risk, Product.DELIVERY, False, ROW_TS)
    assert strong.passed and weak.passed and not failing.passed
    ranked = rank_results([weak, failing, strong], max_signals=5)
    assert [r.symbol for r in ranked] == ["STRONG", "WEAK"]
    assert ranked[0].score >= ranked[1].score


# ----- risk manager ------------------------------------------------------
def make_signal(
    entry: float = 1000.0,
    stop: float = 950.0,
    target: float = 1100.0,
    direction: Direction = Direction.LONG,
    product: Product = Product.DELIVERY,
    avg_volume: float = 5_000_000.0,
) -> TradeSignal:
    return TradeSignal(
        symbol="TEST", direction=direction, product=product, generated_at=MONDAY_10AM,
        entry_price=entry, stop_loss=stop, target_price=target, score=80.0,
        reasons=("test",), metrics={"avg_daily_volume": avg_volume},
    )


def account(**overrides) -> AccountState:
    base = dict(
        equity=30_000.0, day_start_equity=30_000.0, open_symbols=frozenset(), open_count=0,
        committed_notional=0.0, last_loss_exit={}, now=MONDAY_10AM,
    )
    base.update(overrides)
    return AccountState(**base)


def risk_manager(**limit_overrides) -> RiskManager:
    limits = dataclasses.replace(DEFAULTS.risk, **limit_overrides)
    return RiskManager(limits, IndianCostModel(default_cost_schedules()), DEFAULTS.session,
                       intraday_shorts_enabled=True)


def test_sizing_keeps_net_stop_loss_within_one_percent_budget() -> None:
    rm = risk_manager()
    sig = make_signal()
    qty = rm.position_size(30_000.0, sig)
    assert qty > 0
    assert qty * sig.risk_per_share <= 300.0  # gross stop loss inside 1% of equity
    assert rm._net_risk(sig, qty) <= 300.0 + 1e-6  # and net of charges and slippage


def test_position_notional_is_capped_for_tight_stops() -> None:
    rm = risk_manager()
    sig = make_signal(entry=1000.0, stop=999.5, target=1001.0)
    qty = rm.position_size(30_000.0, sig)
    assert qty * sig.entry_price <= 30_000.0 * DEFAULTS.risk.max_position_notional_pct / 100 + 1e-6


def test_normal_setup_is_approved_with_positive_net_expectancy() -> None:
    decision = risk_manager().evaluate(make_signal(), account())
    assert decision.approved, decision.blocks
    assert decision.quantity >= 1
    assert decision.net_reward_risk >= DEFAULTS.risk.min_net_reward_risk
    assert decision.net_reward > 0 and decision.net_risk > 0
    assert decision.round_trip_charges.total > 0


def test_kill_switch_blocks_entries_after_daily_loss_limit() -> None:
    decision = risk_manager().evaluate(make_signal(), account(equity=28_900.0))  # -3.67%
    assert not decision.approved
    assert any("kill switch" in b for b in decision.blocks)


def test_max_open_positions_blocks_fourth_trade() -> None:
    decision = risk_manager().evaluate(make_signal(), account(open_count=3))
    assert any("max open positions" in b for b in decision.blocks)


def test_duplicate_symbol_is_blocked() -> None:
    decision = risk_manager().evaluate(make_signal(), account(open_symbols=frozenset({"TEST"}), open_count=1))
    assert any("already holding" in b for b in decision.blocks)


def test_reentry_cooldown_after_losing_exit() -> None:
    from datetime import timedelta

    rm = risk_manager(reentry_cooldown_minutes=480)
    recent = account(last_loss_exit={"TEST": MONDAY_10AM - timedelta(minutes=60)})
    old = account(last_loss_exit={"TEST": MONDAY_10AM - timedelta(minutes=600)})
    assert any("cooldown" in b for b in rm.evaluate(make_signal(), recent).blocks)
    assert not any("cooldown" in b for b in rm.evaluate(make_signal(), old).blocks)


@pytest.mark.parametrize(
    ("when", "product", "expected"),
    [
        (datetime(2024, 1, 6, 10, 0, tzinfo=IST), Product.DELIVERY, "weekend"),
        (datetime(2024, 1, 8, 9, 0, tzinfo=IST), Product.DELIVERY, "not open yet"),
        (datetime(2024, 1, 8, 15, 5, tzinfo=IST), Product.DELIVERY, "cut-off"),
        (datetime(2024, 1, 8, 14, 50, tzinfo=IST), Product.INTRADAY, "cut-off"),
    ],
)
def test_market_hours_gate(when: datetime, product: Product, expected: str) -> None:
    rm = risk_manager()
    reason = rm.entry_window_block(when, product)
    assert reason is not None and expected in reason


def test_delivery_entry_allowed_at_1450_but_intraday_not() -> None:
    rm = risk_manager()
    at_1450 = datetime(2024, 1, 8, 14, 50, tzinfo=IST)
    assert rm.entry_window_block(at_1450, Product.DELIVERY) is None
    assert rm.entry_window_block(at_1450, Product.INTRADAY) is not None


def test_nse_holiday_blocks_entries() -> None:
    from datetime import date

    rm = RiskManager(
        DEFAULTS.risk, IndianCostModel(default_cost_schedules()),
        dataclasses.replace(DEFAULTS.session, holidays=frozenset({date(2024, 1, 8)})),
    )
    assert "holiday" in (rm.entry_window_block(MONDAY_10AM, Product.DELIVERY) or "")


def test_short_blocked_for_delivery_and_when_shorts_disabled() -> None:
    short = make_signal(entry=1000.0, stop=1050.0, target=900.0, direction=Direction.SHORT,
                        product=Product.INTRADAY)
    # Enabled and intraday: the shorting rule must not block it.
    assert not any("shorting" in b for b in risk_manager().evaluate(short, account()).blocks)
    rm_off = RiskManager(DEFAULTS.risk, IndianCostModel(default_cost_schedules()), DEFAULTS.session,
                         intraday_shorts_enabled=False)
    assert any("shorting" in b for b in rm_off.evaluate(short, account()).blocks)
    short_delivery = dataclasses.replace(short, product=Product.DELIVERY)
    assert any("shorting" in b for b in risk_manager().evaluate(short_delivery, account()).blocks)


def test_net_reward_risk_gate_blocks_thin_reward() -> None:
    decision = risk_manager(min_net_reward_risk=5.0).evaluate(make_signal(), account())
    assert any("net reward:risk" in b for b in decision.blocks)


def test_illiquid_signal_blocked_at_approval() -> None:
    decision = risk_manager().evaluate(make_signal(avg_volume=1_000.0), account())
    assert any("liquidity" in b for b in decision.blocks)


def test_missing_liquidity_data_fails_closed() -> None:
    decision = risk_manager().evaluate(make_signal(avg_volume=float("nan")), account())
    assert not decision.approved
    assert any("liquidity" in b for b in decision.blocks)


def test_free_capital_limits_quantity() -> None:
    # Only Rs 100 is free, which cannot buy one share at Rs 1,000: the trade must be blocked.
    decision = risk_manager().evaluate(make_signal(), account(committed_notional=29_900.0))
    assert not decision.approved
    assert decision.quantity == 0
    assert any("risk budget too small" in b for b in decision.blocks)


def test_free_capital_reduces_quantity_when_partly_committed() -> None:
    decision = risk_manager().evaluate(make_signal(), account(committed_notional=20_000.0))
    assert decision.approved
    assert decision.notional <= 10_000.0 + 1e-6
