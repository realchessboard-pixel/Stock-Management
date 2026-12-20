"""Paper fills, exit logic, ledger performance, the Groww guard and rate limiting."""

from __future__ import annotations

import dataclasses
import logging
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from nse_trader.config import IST, Direction, Product, default_cost_schedules, load_settings
from nse_trader.costs import ChargeBreakdown, IndianCostModel
from nse_trader.execution import (
    ForbiddenEndpointError,
    GrowwAuthError,
    GrowwFreeTierClient,
    LiveBrokerGuard,
    LiveTradingDisabledError,
    LiveTradingGate,
    OrderRequest,
    PaperBroker,
    SlidingWindowRateLimiter,
    new_order_reference_id,
)
from nse_trader.portfolio_ledger import PortfolioLedger
from nse_trader.scanner import TradeSignal

NOW = datetime(2024, 1, 8, 10, 0, tzinfo=IST)
COSTS = IndianCostModel(default_cost_schedules())


def make_signal(direction: Direction = Direction.LONG, product: Product = Product.DELIVERY) -> TradeSignal:
    if direction is Direction.LONG:
        entry, stop, target = 1000.0, 980.0, 1040.0
    else:
        entry, stop, target = 1000.0, 1020.0, 960.0
    return TradeSignal(
        symbol="TEST", direction=direction, product=product, generated_at=NOW,
        entry_price=entry, stop_loss=stop, target_price=target, score=70.0,
        reasons=("r",), metrics={"avg_daily_volume": 5e6},
    )


@pytest.fixture
def ledger(tmp_path: Path):
    with PortfolioLedger(tmp_path / "t.db") as led:
        yield led


@pytest.fixture
def broker(ledger: PortfolioLedger) -> PaperBroker:
    return PaperBroker(ledger, COSTS, starting_capital=30_000.0)


# ----- exits ---------------------------------------------------------------
def _position(broker: PaperBroker, direction: Direction = Direction.LONG):
    sig = make_signal(direction)
    pid = broker.open_position(sig, 10, sig.entry_price, NOW)
    assert pid is not None
    return next(p for p in broker.ledger.open_positions() if p.id == pid)


def test_stop_hit_within_bar_exits_at_stop(broker: PaperBroker) -> None:
    pos = _position(broker)
    hit = PaperBroker.exit_for_bar(pos, bar_open=995.0, bar_high=1005.0, bar_low=979.0)
    assert hit == (980.0, "STOP_LOSS")


def test_target_hit_within_bar_exits_at_target(broker: PaperBroker) -> None:
    pos = _position(broker)
    assert PaperBroker.exit_for_bar(pos, 1002.0, 1045.0, 999.0) == (1040.0, "TARGET")


def test_both_stop_and_target_in_one_bar_assumes_stop_first(broker: PaperBroker) -> None:
    pos = _position(broker)
    assert PaperBroker.exit_for_bar(pos, 1000.0, 1050.0, 970.0) == (980.0, "STOP_LOSS")


def test_gap_down_through_stop_fills_at_open(broker: PaperBroker) -> None:
    pos = _position(broker)
    assert PaperBroker.exit_for_bar(pos, 960.0, 965.0, 955.0) == (960.0, "STOP_LOSS")


def test_no_exit_when_bar_stays_inside_levels(broker: PaperBroker) -> None:
    pos = _position(broker)
    assert PaperBroker.exit_for_bar(pos, 1000.0, 1010.0, 990.0) is None


def test_short_exit_logic_mirrors_long(broker: PaperBroker) -> None:
    pos = _position(broker, Direction.SHORT)
    assert PaperBroker.exit_for_bar(pos, 1000.0, 1025.0, 990.0) == (1020.0, "STOP_LOSS")
    assert PaperBroker.exit_for_bar(pos, 1000.0, 1005.0, 955.0) == (960.0, "TARGET")


# ----- paper fills and P&L -------------------------------------------------
def test_paper_round_trip_pnl_matches_cost_model(broker: PaperBroker, ledger: PortfolioLedger) -> None:
    sig = make_signal()
    pid = broker.open_position(sig, 10, 1000.0, NOW)
    pos = ledger.open_positions()[0]
    # Entry fills at 1000 plus 0.05% slippage; exit at the 1040 target less 0.05% slippage.
    entry_fill = pos.entry_price
    assert entry_fill == pytest.approx(1000.5, abs=0.01)
    net = broker.close_position(pos, 1040.0, NOW, "TARGET")
    closed = ledger.closed_positions()[0]
    assert closed.id == pid and closed.status == "CLOSED"
    exit_fill = closed.exit_price
    assert exit_fill == pytest.approx(1039.48, abs=0.01)
    expected_gross = COSTS.gross_pnl(Direction.LONG, entry_fill, exit_fill, 10)
    charges = COSTS.trade_charges(Direction.LONG, entry_fill, exit_fill, 10, Product.DELIVERY)
    assert net == pytest.approx(expected_gross - charges.total, abs=0.02)
    assert closed.total_charges == pytest.approx(charges.total, abs=0.02)


def test_gap_through_stop_at_entry_is_skipped(broker: PaperBroker, ledger: PortfolioLedger) -> None:
    sig = make_signal()
    assert broker.open_position(sig, 10, 979.0, NOW) is None  # fill already beyond stop
    assert ledger.open_positions() == []


def test_valuation_uses_marks_and_subtracts_entry_charges(broker: PaperBroker, ledger: PortfolioLedger) -> None:
    pos_id = broker.open_position(make_signal(), 10, 1000.0, NOW)
    assert pos_id is not None
    pos = ledger.open_positions()[0]
    value = broker.valuation({"TEST": 1010.0})
    gross = COSTS.gross_pnl(Direction.LONG, pos.entry_price, 1010.0, 10)
    assert value.unrealized_net == pytest.approx(gross - pos.entry_charges, abs=0.02)
    assert value.equity == pytest.approx(30_000.0 + value.unrealized_net, abs=0.02)
    assert value.committed_notional == pytest.approx(pos.entry_price * 10, abs=0.01)


def test_square_off_only_touches_intraday_positions(broker: PaperBroker, ledger: PortfolioLedger) -> None:
    broker.open_position(make_signal(product=Product.DELIVERY), 5, 1000.0, NOW)
    broker.open_position(make_signal(product=Product.INTRADAY), 5, 1000.0, NOW)
    events = broker.square_off_intraday({"TEST": 1005.0}, NOW)
    assert len(events) == 1 and events[0].reason == "EOD_SQUAREOFF"
    remaining = ledger.open_positions()
    assert len(remaining) == 1 and remaining[0].product is Product.DELIVERY


# ----- ledger performance --------------------------------------------------
def test_performance_metrics_are_net_of_charges(ledger: PortfolioLedger) -> None:
    # Net P&L per trade, supplied directly: +1000, +500, -800, -400 (net, after charges).
    outcomes = [1000.0, 500.0, -800.0, -400.0]
    charges = ChargeBreakdown(brokerage=20.0)
    sig = make_signal()
    for net in outcomes:
        pid = ledger.open_position(sig, 10, 1000.0, 980.0, 1040.0, NOW, charges, "PAPER")
        ledger.close_position(pid, 1000.0 + net / 10, NOW, "TARGET" if net > 0 else "STOP_LOSS",
                              charges, gross_pnl=net + 40.0, net_pnl=net)
    report = ledger.performance(30_000.0)
    assert report.closed_trades == 4
    assert report.wins == 2 and report.losses == 2
    assert report.win_rate_pct == pytest.approx(50.0)
    assert report.net_pnl == pytest.approx(300.0)
    assert report.gross_pnl == pytest.approx(300.0 + 160.0)
    assert report.total_charges == pytest.approx(160.0)  # 4 trades x (entry 20 + exit 20)
    assert report.avg_win == pytest.approx(750.0)
    assert report.avg_loss == pytest.approx(600.0)
    assert report.expectancy_per_trade == pytest.approx(0.5 * 750.0 - 0.5 * 600.0)
    assert report.profit_factor == pytest.approx(1500.0 / 1200.0, rel=1e-3)
    # Equity path: 30000 -> 31000 -> 31500 -> 30700 -> 30300. Peak 31500, final trough 30300: 1200.
    assert report.max_drawdown_inr == pytest.approx(1200.0)
    assert report.max_drawdown_pct == pytest.approx(1200.0 / 31500.0 * 100, rel=1e-3)


def test_export_csv_writes_every_table(ledger: PortfolioLedger, tmp_path: Path) -> None:
    files = ledger.export_csv(tmp_path / "out")
    names = {f.name for f in files}
    assert {"scans.csv", "signals.csv", "positions.csv", "fills.csv", "equity_snapshots.csv"} <= names
    assert all(f.exists() for f in files)


def test_bar_cursor_round_trip(ledger: PortfolioLedger) -> None:
    assert ledger.bar_cursor("TEST") is None
    ledger.set_bar_cursor("TEST", NOW)
    ledger.set_bar_cursor("TEST", NOW.replace(hour=11))
    assert ledger.bar_cursor("TEST").hour == 11


# ----- Groww free tier and live guard --------------------------------------
class _FakeSDK:
    """Stands in for a growwapi.GrowwAPI instance and records calls."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def get_all_instruments(self):
        self.calls.append(("get_all_instruments", {}))
        return []

    def place_order(self, **kwargs):
        self.calls.append(("place_order", kwargs))
        return {"status": "SUCCESS", "order_id": "X"}


def test_free_tier_client_exposes_no_paid_market_data() -> None:
    paid = ("get_ltp", "get_quote", "get_ohlc", "get_historical_candle_data",
            "get_historical_candles", "get_option_chain", "get_greeks")
    for name in paid:
        assert not hasattr(GrowwFreeTierClient, name), name
        assert name not in GrowwFreeTierClient.ALLOWED_CALLS
    client = GrowwFreeTierClient(_FakeSDK(), SlidingWindowRateLimiter(sleep=lambda s: None))
    with pytest.raises(ForbiddenEndpointError):
        client._call("get_ltp")


def test_free_tier_client_routes_allowed_calls_to_sdk() -> None:
    sdk = _FakeSDK()
    client = GrowwFreeTierClient(sdk, SlidingWindowRateLimiter(sleep=lambda s: None))
    client.get_instruments()
    assert sdk.calls == [("get_all_instruments", {})]


def test_authentication_requires_api_key() -> None:
    with pytest.raises(GrowwAuthError):
        GrowwFreeTierClient.authenticate_from_env({})


def test_authentication_uses_approval_secret_flow() -> None:
    seen = {}

    class FakeGrowwAPI:
        def __init__(self, token: str) -> None:
            seen["token"] = token

        @staticmethod
        def get_access_token(api_key: str, totp=None, secret=None) -> str:
            seen["args"] = (api_key, totp, secret)
            return "TOKEN"

    module = SimpleNamespace(GrowwAPI=FakeGrowwAPI)
    client = GrowwFreeTierClient.authenticate_from_env(
        {"GROWW_API_KEY": "key", "GROWW_API_SECRET": "sec"}, sdk_module=module
    )
    assert seen["args"] == ("key", None, "sec")
    assert seen["token"] == "TOKEN"
    assert isinstance(client, GrowwFreeTierClient)


def test_order_reference_ids_are_short_and_alphanumeric() -> None:
    ids = {new_order_reference_id() for _ in range(200)}
    assert len(ids) == 200
    assert all(len(i) <= 20 and i.isalnum() for i in ids)


def test_live_guard_is_locked_by_default_and_never_calls_groww(caplog) -> None:
    settings = load_settings({})

    def factory():  # must never run while locked
        raise AssertionError("Groww login attempted while live trading is locked")

    guard = LiveBrokerGuard(settings, client_factory=factory)
    request = OrderRequest(trading_symbol="RELIANCE", transaction_type="BUY", quantity=1,
                           product="CNC", order_type="LIMIT", order_reference_id="SFABC123", price=2500.0)
    with caplog.at_level(logging.WARNING):
        with pytest.raises(LiveTradingDisabledError):
            guard.place_order(request)
    text = caplog.text
    for field in ("trading_symbol=RELIANCE", "exchange=NSE", "product=CNC", "order_type=LIMIT",
                  "trigger_price=None", "order_reference_id=SFABC123"):
        assert field in text


def test_live_gate_requires_every_condition() -> None:
    base = load_settings({})
    assert LiveTradingGate(base).check()[0] is False
    enabled = dataclasses.replace(base, live_trading_enabled=True, paper_mode=False, live_confirmation="")
    assert LiveTradingGate(enabled).check()[0] is False  # confirmation phrase missing
    confirmed = dataclasses.replace(enabled, live_confirmation="I_ACCEPT_LIVE_ORDER_RISK")
    assert LiveTradingGate(confirmed).check()[0] is True
    still_paper = dataclasses.replace(confirmed, paper_mode=True)
    assert LiveTradingGate(still_paper).check()[0] is False


def test_fully_open_gate_routes_order_to_client() -> None:
    base = load_settings({})
    open_settings = dataclasses.replace(
        base, live_trading_enabled=True, paper_mode=False, live_confirmation="I_ACCEPT_LIVE_ORDER_RISK"
    )
    sdk = _FakeSDK()
    guard = LiveBrokerGuard(
        open_settings,
        client_factory=lambda: GrowwFreeTierClient(sdk, SlidingWindowRateLimiter(sleep=lambda s: None)),
    )
    request = OrderRequest(trading_symbol="TCS", transaction_type="SELL", quantity=2,
                           product="MIS", order_type="MARKET", order_reference_id="SFZ1")
    guard.place_order(request)
    assert sdk.calls and sdk.calls[0][0] == "place_order"
    assert sdk.calls[0][1]["trading_symbol"] == "TCS"
    assert sdk.calls[0][1]["order_reference_id"] == "SFZ1"


# ----- rate limiting -------------------------------------------------------
def test_rate_limiter_allows_ten_per_second_then_waits() -> None:
    now = [0.0]
    slept: list[float] = []

    def sleep(s: float) -> None:
        slept.append(s)
        now[0] += s

    limiter = SlidingWindowRateLimiter(per_second=10, per_minute=250, clock=lambda: now[0], sleep=sleep)
    for _ in range(10):
        limiter.acquire()
    assert slept == []
    limiter.acquire()  # the 11th call inside the same second must wait
    assert slept and slept[0] == pytest.approx(1.0, abs=0.01)


def test_rate_limiter_enforces_per_minute_budget() -> None:
    now = [0.0]
    slept: list[float] = []

    def sleep(s: float) -> None:
        slept.append(s)
        now[0] += s

    limiter = SlidingWindowRateLimiter(per_second=1000, per_minute=5, clock=lambda: now[0], sleep=sleep)
    for _ in range(5):
        limiter.acquire()
    limiter.acquire()
    assert sum(slept) >= 59.0
