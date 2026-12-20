from datetime import date

import pandas as pd
import pytest

from swing.backtest.costs import CostSchedule
from swing.backtest.indicators import atr, sma, true_range
from swing.config.settings import CONFIG_DIR

from .conftest import make_bars

COSTS_FILE = CONFIG_DIR / "costs.toml"


# --- costs -----------------------------------------------------------------

def test_shipped_schedule_loads():
    c = CostSchedule.from_toml(COSTS_FILE)
    assert c.stt_sell_rate == pytest.approx(0.001)
    assert c.dp_charge_per_sell == pytest.approx(13.5)


def test_buy_leg_charges_on_10000():
    c = CostSchedule.from_toml(COSTS_FILE)
    # exchange 0.297, sebi 0.01, stamp 1.5, stt 10, gst 18% of (0 + 0.297 + 0.01)
    expected = 0.297 + 0.01 + 1.5 + 10.0 + (0.297 + 0.01) * 0.18
    assert c.charges("BUY", 10_000) == pytest.approx(expected, rel=1e-9)


def test_sell_leg_charges_include_dp_and_no_stamp():
    c = CostSchedule.from_toml(COSTS_FILE)
    b = c.breakdown("SELL", 10_000)
    assert b["stamp"] == 0.0
    assert b["dp"] == pytest.approx(13.5)
    assert b["stt"] == pytest.approx(10.0)
    assert b["gst"] == pytest.approx((0.297 + 0.01 + 13.5) * 0.18, rel=1e-9)


def test_dp_charge_applies_only_to_sells():
    c = CostSchedule.from_toml(COSTS_FILE)
    assert c.breakdown("BUY", 10_000)["dp"] == 0.0


def test_zero_notional_has_zero_charges():
    c = CostSchedule.from_toml(COSTS_FILE)
    assert c.charges("BUY", 0) == 0.0
    assert c.charges("SELL", 0) == 0.0


def test_unknown_side_rejected():
    c = CostSchedule.from_toml(COSTS_FILE)
    with pytest.raises(ValueError):
        c.charges("HOLD", 100)


def test_missing_key_rejected(tmp_path):
    p = tmp_path / "costs.toml"
    p.write_text("[delivery]\nstt_buy_rate = 0.001\n", encoding="utf-8")
    with pytest.raises(ValueError, match="missing keys"):
        CostSchedule.from_toml(p)


def test_negative_rate_rejected(tmp_path):
    text = (COSTS_FILE.read_text(encoding="utf-8")).replace("slippage_rate = 0.001", "slippage_rate = -0.001")
    p = tmp_path / "costs.toml"
    p.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match="negative"):
        CostSchedule.from_toml(p)


def test_slippage_moves_price_against_the_trader():
    c = CostSchedule.from_toml(COSTS_FILE)
    assert c.slipped_buy(100) > 100
    assert c.slipped_sell(100) < 100


# --- indicators ------------------------------------------------------------

def test_sma_matches_hand_calculation():
    s = pd.Series([1.0, 2.0, 3.0, 4.0, 5.0])
    out = sma(s, 3)
    assert out.iloc[2] == pytest.approx(2.0)
    assert out.iloc[4] == pytest.approx(4.0)
    assert pd.isna(out.iloc[1])


def test_true_range_uses_previous_close_for_gaps():
    high = pd.Series([102.0, 110.0])
    low = pd.Series([100.0, 108.0])
    close = pd.Series([101.0, 109.0])
    tr = true_range(high, low, close)
    # Day two: high - prev close = 110 - 101 = 9, larger than high - low = 2.
    assert tr.iloc[1] == pytest.approx(9.0)


def test_atr_is_two_for_constant_two_point_range():
    n = 20
    high = pd.Series([102.0] * n)
    low = pd.Series([100.0] * n)
    close = pd.Series([101.0] * n)
    assert atr(high, low, close, 5).iloc[-1] == pytest.approx(2.0)


def test_atr_is_causal():
    frame = make_bars(date(2024, 1, 1), date(2024, 3, 31))
    full = atr(frame["high"], frame["low"], frame["close"], 14)
    cut = len(frame) // 2
    partial = atr(frame["high"].iloc[:cut], frame["low"].iloc[:cut], frame["close"].iloc[:cut], 14)
    pd.testing.assert_series_equal(full.iloc[:cut], partial, check_names=False)


def test_atr_rejects_nothing_but_period_one_is_valid():
    s = pd.Series([102.0, 103.0])
    atr(s, s - 2, s - 1, 1)  # must not raise
