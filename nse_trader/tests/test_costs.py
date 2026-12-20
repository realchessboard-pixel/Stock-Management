"""Hand-checked Indian equity charge calculations."""

from __future__ import annotations

import pytest

from nse_trader.config import Direction, Product, default_cost_schedules
from nse_trader.costs import IndianCostModel

MODEL = IndianCostModel(default_cost_schedules())


def test_intraday_buy_leg_charges_match_hand_calculation() -> None:
    # Turnover 10,000: brokerage min(0.1%, Rs 20) = 10; stamp 0.003% = 0.30; no STT on buy.
    c = MODEL.leg_charges(Direction.LONG, 1000.0, 10, Product.INTRADAY)
    assert c.brokerage == pytest.approx(10.0)
    assert c.stt == 0.0
    assert c.stamp_duty == pytest.approx(0.30)
    assert c.exchange_charges == pytest.approx(0.30, abs=0.01)
    assert c.dp_charges == 0.0
    assert c.total == pytest.approx(12.47, abs=0.02)


def test_intraday_sell_leg_pays_stt_and_no_stamp_duty() -> None:
    c = MODEL.leg_charges(Direction.SHORT, 1000.0, 10, Product.INTRADAY)
    assert c.stt == pytest.approx(2.50)  # 0.025% sell side
    assert c.stamp_duty == 0.0
    assert c.total == pytest.approx(14.67, abs=0.02)


def test_brokerage_is_capped_per_order_on_large_turnover() -> None:
    c = MODEL.leg_charges(Direction.LONG, 1000.0, 1000, Product.INTRADAY)
    assert c.brokerage == pytest.approx(20.0)


def test_delivery_buy_has_stt_stamp_and_no_brokerage() -> None:
    c = MODEL.leg_charges(Direction.LONG, 1000.0, 10, Product.DELIVERY)
    assert c.brokerage == 0.0
    assert c.stt == pytest.approx(10.0)  # 0.1% buy side
    assert c.stamp_duty == pytest.approx(1.50)  # 0.015% buy side
    assert c.total == pytest.approx(11.87, abs=0.02)


def test_delivery_sell_adds_dp_charge_with_gst() -> None:
    c = MODEL.leg_charges(Direction.SHORT, 1000.0, 10, Product.DELIVERY)
    assert c.stt == pytest.approx(10.0)
    assert c.dp_charges == pytest.approx(13.5)
    # GST 18% on exchange 0.30, SEBI 0.01 and DP 13.50 = 2.49
    assert c.gst == pytest.approx(2.49, abs=0.01)
    assert c.total == pytest.approx(26.30, abs=0.03)


def test_round_trip_is_sum_of_both_legs_and_net_pnl_is_after_charges() -> None:
    rt = MODEL.trade_charges(Direction.LONG, 1000.0, 1010.0, 100, Product.INTRADAY)
    buy = MODEL.leg_charges(Direction.LONG, 1000.0, 100, Product.INTRADAY)
    sell = MODEL.leg_charges(Direction.SHORT, 1010.0, 100, Product.INTRADAY)
    assert rt.total == pytest.approx(buy.total + sell.total, abs=0.01)
    gross = MODEL.gross_pnl(Direction.LONG, 1000.0, 1010.0, 100)
    net = MODEL.net_pnl(Direction.LONG, 1000.0, 1010.0, 100, Product.INTRADAY)
    assert gross == pytest.approx(1000.0)
    assert net == pytest.approx(gross - rt.total, abs=0.01)
    assert net < gross


def test_short_trade_gross_pnl_sign() -> None:
    assert MODEL.gross_pnl(Direction.SHORT, 1000.0, 990.0, 10) == pytest.approx(100.0)
    assert MODEL.gross_pnl(Direction.SHORT, 1000.0, 1010.0, 10) == pytest.approx(-100.0)


def test_invalid_inputs_are_rejected() -> None:
    with pytest.raises(ValueError):
        MODEL.leg_charges(Direction.LONG, 0.0, 10, Product.INTRADAY)
    with pytest.raises(ValueError):
        MODEL.leg_charges(Direction.LONG, 100.0, 0, Product.INTRADAY)
