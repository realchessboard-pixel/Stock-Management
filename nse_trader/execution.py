"""Order execution: paper broker, Groww free-tier client and locked live guard.

Routing rules:

* ``PaperBroker`` is the default and the only path used unless every live guard
  is satisfied. It simulates adverse slippage, stop and target fills on bar
  ranges, end-of-day square-off for intraday, and full Indian charges.
* ``GrowwFreeTierClient`` wraps the official ``growwapi`` SDK and exposes only
  free-tier calls: instruments, holdings, positions and order placement. Paid
  market-data endpoints (LTP, quote, OHLC, historical and option data) are
  deliberately not exposed, so they cannot be reached by accident.
* ``LiveBrokerGuard`` is the only object that can send an order to Groww. It
  logs every ``place_order`` request and refuses to send unless
  ``LIVE_TRADING_ENABLED`` is true, ``PAPER_MODE`` is false and the
  confirmation phrase is set.
"""

from __future__ import annotations

import logging
import os
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Deque, Mapping, Optional

from .config import Direction, IST, LIVE_CONFIRMATION_PHRASE, Product, Settings
from .costs import IndianCostModel
from .portfolio_ledger import PortfolioLedger, PositionRecord
from .risk_manager import AccountState
from .scanner import TradeSignal

logger = logging.getLogger(__name__)


class ExecutionError(RuntimeError):
    """Base class for execution failures."""


class LiveTradingDisabledError(ExecutionError):
    """Raised when a live order is attempted while live trading is locked."""


class ForbiddenEndpointError(ExecutionError):
    """Raised when code asks the free-tier client for a paid or unlisted endpoint."""


class GrowwAuthError(ExecutionError):
    """Raised when Groww credentials are missing or authentication fails."""


# ----------------------------------------------------------------------------
# Paper trading
# ----------------------------------------------------------------------------
@dataclass(frozen=True)
class ExitEvent:
    """A simulated exit produced by a bar."""

    position_id: int
    price: float
    reason: str


@dataclass(frozen=True)
class PortfolioValue:
    """Mark-to-market view of the paper account."""

    equity: float
    committed_notional: float
    unrealized_net: float
    realized_net: float
    open_count: int
    open_symbols: frozenset[str] = field(default_factory=frozenset)


class PaperBroker:
    """Simulated broker that fills against bar data and records everything in the ledger.

    Args:
        ledger: Persistence layer.
        costs: Indian cost model.
        starting_capital: Capital the paper account started with.
    """

    MODE = "PAPER"

    def __init__(self, ledger: PortfolioLedger, costs: IndianCostModel, starting_capital: float) -> None:
        self.ledger = ledger
        self.costs = costs
        self.starting_capital = starting_capital

    # ----- fills ---------------------------------------------------------
    def _slipped(self, price: float, buy: bool, product: Product) -> tuple[float, float]:
        slip = self.costs.schedule(product).slippage_pct
        fill = price * (1.0 + slip) if buy else price * (1.0 - slip)
        fill = round(fill, 2)
        return fill, round(abs(fill - price), 4)

    def open_position(
        self,
        signal: TradeSignal,
        quantity: int,
        reference_price: float,
        ts: datetime,
        signal_id: Optional[int] = None,
    ) -> Optional[int]:
        """Fill an approved entry at ``reference_price`` plus adverse slippage.

        Returns the new position id, or None when the fill would already sit
        beyond the stop (a gap through the stop), in which case no trade is taken.
        """
        is_long = signal.direction is Direction.LONG
        fill, slip = self._slipped(reference_price, buy=is_long, product=signal.product)
        if (is_long and fill <= signal.stop_loss) or (not is_long and fill >= signal.stop_loss):
            logger.info("%s: entry fill %.2f already through stop %.2f; skipped", signal.symbol, fill, signal.stop_loss)
            return None
        charges = self.costs.leg_charges(signal.direction, fill, quantity, signal.product)
        position_id = self.ledger.open_position(
            signal=signal,
            quantity=quantity,
            fill_price=fill,
            stop_loss=signal.stop_loss,
            target_price=signal.target_price,
            opened_at=ts,
            entry_charges=charges,
            mode=self.MODE,
            signal_id=signal_id,
        )
        self.ledger.record_fill(
            position_id, ts, "BUY" if is_long else "SELL", quantity,
            reference_price, fill, slip, charges, self.MODE, "entry",
        )
        logger.info(
            "PAPER ENTRY %s %s qty=%d fill=%.2f stop=%.2f target=%.2f charges=%.2f",
            signal.direction.value, signal.symbol, quantity, fill,
            signal.stop_loss, signal.target_price, charges.total,
        )
        return position_id

    def close_position(
        self, position: PositionRecord, reference_price: float, ts: datetime, reason: str
    ) -> float:
        """Exit a position at ``reference_price`` with adverse slippage. Returns net P&L."""
        is_long = position.direction is Direction.LONG
        exit_buy = not is_long  # a long exits by selling, a short exits by buying
        fill, slip = self._slipped(reference_price, buy=exit_buy, product=position.product)
        exit_charges = self.costs.leg_charges(
            Direction.SHORT if is_long else Direction.LONG, fill, position.quantity, position.product
        )
        gross = self.costs.gross_pnl(position.direction, position.entry_price, fill, position.quantity)
        net = round(gross - position.entry_charges - exit_charges.total, 2)
        self.ledger.close_position(position.id, fill, ts, reason, exit_charges, gross, net)
        self.ledger.record_fill(
            position.id, ts, "SELL" if is_long else "BUY", position.quantity,
            reference_price, fill, slip, exit_charges, self.MODE, reason,
        )
        logger.info(
            "PAPER EXIT %s %s qty=%d fill=%.2f reason=%s gross=%.2f net=%.2f",
            position.direction.value, position.symbol, position.quantity, fill, reason, gross, net,
        )
        return net

    # ----- bar simulation ------------------------------------------------
    @staticmethod
    def exit_for_bar(
        position: PositionRecord, bar_open: float, bar_high: float, bar_low: float
    ) -> Optional[tuple[float, str]]:
        """Decide whether a bar's range hits the stop or target.

        Gap-throughs fill at the bar open. If one bar could have touched both
        the stop and the target, the stop is assumed to have hit first, which
        is the conservative choice.
        """
        if position.direction is Direction.LONG:
            if bar_low <= position.stop_loss:
                return min(bar_open, position.stop_loss), "STOP_LOSS"
            if bar_high >= position.target_price:
                return max(bar_open, position.target_price), "TARGET"
        else:
            if bar_high >= position.stop_loss:
                return max(bar_open, position.stop_loss), "STOP_LOSS"
            if bar_low <= position.target_price:
                return min(bar_open, position.target_price), "TARGET"
        return None

    def process_bar(
        self, position: PositionRecord, bar_open: float, bar_high: float, bar_low: float, ts: datetime
    ) -> Optional[ExitEvent]:
        """Check a bar against an open position and close it if the stop or target is hit."""
        hit = self.exit_for_bar(position, bar_open, bar_high, bar_low)
        if hit is None:
            return None
        price, reason = hit
        self.close_position(position, price, ts, reason)
        return ExitEvent(position.id, price, reason)

    def square_off_intraday(self, price_lookup: Mapping[str, float], ts: datetime) -> list[ExitEvent]:
        """Close every open intraday position at the supplied price (end-of-day flatten)."""
        events: list[ExitEvent] = []
        for pos in self.ledger.open_positions():
            if pos.product is not Product.INTRADAY:
                continue
            price = price_lookup.get(pos.symbol, pos.entry_price)
            self.close_position(pos, price, ts, "EOD_SQUAREOFF")
            events.append(ExitEvent(pos.id, price, "EOD_SQUAREOFF"))
        return events

    def kill_switch_flatten(self, price_lookup: Mapping[str, float], ts: datetime) -> list[ExitEvent]:
        """Flatten intraday positions when the daily kill switch fires."""
        events: list[ExitEvent] = []
        for pos in self.ledger.open_positions():
            if pos.product is not Product.INTRADAY:
                continue
            price = price_lookup.get(pos.symbol, pos.entry_price)
            self.close_position(pos, price, ts, "KILL_SWITCH_FLATTEN")
            events.append(ExitEvent(pos.id, price, "KILL_SWITCH_FLATTEN"))
        return events

    # ----- valuation -----------------------------------------------------
    def valuation(self, marks: Mapping[str, float]) -> PortfolioValue:
        """Equity, committed capital and unrealised P&L using the supplied marks.

        Equity = starting capital + realised net P&L + unrealised net P&L, where
        unrealised P&L is already reduced by the entry charges paid.
        """
        realized = sum(p.net_pnl or 0.0 for p in self.ledger.closed_positions())
        unrealized = 0.0
        committed = 0.0
        symbols: set[str] = set()
        open_positions = self.ledger.open_positions()
        for pos in open_positions:
            mark = marks.get(pos.symbol, pos.entry_price)
            gross = self.costs.gross_pnl(pos.direction, pos.entry_price, mark, pos.quantity)
            unrealized += gross - pos.entry_charges
            committed += pos.entry_price * pos.quantity
            symbols.add(pos.symbol)
        equity = self.starting_capital + realized + unrealized
        return PortfolioValue(
            equity=round(equity, 2),
            committed_notional=round(committed, 2),
            unrealized_net=round(unrealized, 2),
            realized_net=round(realized, 2),
            open_count=len(open_positions),
            open_symbols=frozenset(symbols),
        )

    def account_state(
        self,
        now: datetime,
        day_start_equity: float,
        marks: Mapping[str, float],
        last_loss_exit: Mapping[str, datetime],
    ) -> AccountState:
        """Build the AccountState consumed by the risk manager."""
        value = self.valuation(marks)
        return AccountState(
            equity=value.equity,
            day_start_equity=day_start_equity,
            open_symbols=value.open_symbols,
            open_count=value.open_count,
            committed_notional=value.committed_notional,
            last_loss_exit=dict(last_loss_exit),
            now=now.astimezone(IST),
        )


# ----------------------------------------------------------------------------
# Groww free-tier client
# ----------------------------------------------------------------------------
class SlidingWindowRateLimiter:
    """Enforces a per-second and a per-minute request budget.

    Groww's limits for order placement are 10 requests per second and 250
    per minute. The limiter sleeps rather than failing, so callers never
    exceed the budget.
    """

    def __init__(
        self,
        per_second: int = 10,
        per_minute: int = 250,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._per_second = per_second
        self._per_minute = per_minute
        self._clock = clock
        self._sleep = sleep
        self._stamps: Deque[float] = deque()

    def acquire(self) -> None:
        """Block until one more request fits inside both windows."""
        while True:
            now = self._clock()
            while self._stamps and now - self._stamps[0] >= 60.0:
                self._stamps.popleft()
            recent = [t for t in self._stamps if now - t < 1.0]
            waits: list[float] = []
            if len(recent) >= self._per_second:
                # The stamp at this index must age out before another call fits.
                pivot = recent[len(recent) - self._per_second]
                waits.append(1.0 - (now - pivot))
            if len(self._stamps) >= self._per_minute:
                waits.append(60.0 - (now - self._stamps[0]))
            if not waits:
                self._stamps.append(now)
                return
            self._sleep(max(max(waits), 0.001))


@dataclass(frozen=True)
class OrderRequest:
    """Parameters of one Groww order, mirroring ``GrowwAPI.place_order``."""

    trading_symbol: str
    transaction_type: str  # "BUY" or "SELL"
    quantity: int
    product: str  # "CNC" (delivery) or "MIS" (intraday)
    order_type: str  # "LIMIT", "MARKET", "SL" or "SL_M"
    order_reference_id: str
    exchange: str = "NSE"
    segment: str = "CASH"
    validity: str = "DAY"
    price: float = 0.0
    trigger_price: Optional[float] = None

    def sdk_kwargs(self) -> dict[str, Any]:
        """Keyword arguments in the exact shape ``GrowwAPI.place_order`` expects."""
        return {
            "validity": self.validity,
            "exchange": self.exchange,
            "order_type": self.order_type,
            "product": self.product,
            "quantity": self.quantity,
            "segment": self.segment,
            "trading_symbol": self.trading_symbol,
            "transaction_type": self.transaction_type,
            "order_reference_id": self.order_reference_id,
            "price": self.price,
            "trigger_price": self.trigger_price,
        }


def new_order_reference_id() -> str:
    """Generate an alphanumeric reference of 20 characters, unique per order."""
    return f"SF{uuid.uuid4().hex[:18].upper()}"


class GrowwFreeTierClient:
    """Thin, whitelisted wrapper around the official ``growwapi`` SDK.

    Only the methods below are reachable. Anything else on the SDK object,
    including every paid live-data and historical-data call, is not exposed.

    Args:
        sdk: An authenticated ``growwapi.GrowwAPI`` instance (or a test double).
        limiter: Shared rate limiter applied to every call.
    """

    ALLOWED_CALLS: frozenset[str] = frozenset(
        {"get_instruments", "get_holdings", "get_positions", "place_order"}
    )

    def __init__(self, sdk: Any, limiter: Optional[SlidingWindowRateLimiter] = None) -> None:
        self._sdk = sdk
        self._limiter = limiter or SlidingWindowRateLimiter()

    @classmethod
    def authenticate_from_env(
        cls, env: Optional[Mapping[str, str]] = None, sdk_module: Any = None
    ) -> "GrowwFreeTierClient":
        """Create an authenticated client from environment variables.

        Reads ``GROWW_API_KEY`` plus one of:

        * ``GROWW_TOTP_SECRET``: generates a TOTP code with ``pyotp`` and uses
          the TOTP access flow.
        * ``GROWW_API_SECRET``: uses the approval (secret) access flow.

        Args:
            env: Mapping to read from. Defaults to ``os.environ``.
            sdk_module: Optional injected ``growwapi`` module, for tests.

        Raises:
            GrowwAuthError: If credentials are missing or authentication fails.
        """
        env = os.environ if env is None else env
        api_key = env.get("GROWW_API_KEY", "").strip()
        api_secret = env.get("GROWW_API_SECRET", "").strip()
        totp_secret = env.get("GROWW_TOTP_SECRET", "").strip()
        if not api_key:
            raise GrowwAuthError("GROWW_API_KEY is not set")
        if sdk_module is None:
            try:
                import growwapi as sdk_module  # type: ignore[no-redef]
            except ImportError as exc:
                raise GrowwAuthError("growwapi is not installed: pip install growwapi") from exc

        try:
            # ---- LIVE HOOK: Groww authentication -----------------------------
            if totp_secret:
                import pyotp

                code = pyotp.TOTP(totp_secret).now()
                token = sdk_module.GrowwAPI.get_access_token(api_key=api_key, totp=code)
            elif api_secret:
                token = sdk_module.GrowwAPI.get_access_token(api_key=api_key, secret=api_secret)
            else:
                raise GrowwAuthError("set GROWW_TOTP_SECRET or GROWW_API_SECRET")
            sdk = sdk_module.GrowwAPI(token)
            # ---- end LIVE HOOK ----------------------------------------------
        except GrowwAuthError:
            raise
        except Exception as exc:  # SDK and network errors
            raise GrowwAuthError(f"Groww authentication failed: {exc}") from exc
        return cls(sdk)

    def _call(self, name: str, *args: Any, **kwargs: Any) -> Any:
        if name not in self.ALLOWED_CALLS:
            raise ForbiddenEndpointError(f"{name} is not a free-tier call")
        self._limiter.acquire()
        return getattr(self._sdk, self._SDK_NAMES[name])(*args, **kwargs)

    _SDK_NAMES: Mapping[str, str] = {
        "get_instruments": "get_all_instruments",
        "get_holdings": "get_holdings_for_user",
        "get_positions": "get_positions_for_user",
        "place_order": "place_order",
    }

    def get_instruments(self) -> Any:
        """Full instrument master as a DataFrame (free)."""
        return self._call("get_instruments")

    def get_holdings(self) -> dict:
        """Holdings for the connected account (free)."""
        return self._call("get_holdings")

    def get_positions(self, segment: Optional[str] = None) -> dict:
        """Open positions for the connected account (free)."""
        return self._call("get_positions", segment=segment)

    def place_order(self, request: OrderRequest) -> dict:
        """Send an order to Groww. Only LiveBrokerGuard should call this."""
        return self._call("place_order", **request.sdk_kwargs())


class LiveTradingGate:
    """Single source of truth for whether a live order may be sent."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def check(self) -> tuple[bool, str]:
        """Return (allowed, reason). Every condition must hold."""
        if not self.settings.live_trading_enabled:
            return False, "LIVE_TRADING_ENABLED is False"
        if self.settings.paper_mode:
            return False, "PAPER_MODE is True"
        if self.settings.live_confirmation != LIVE_CONFIRMATION_PHRASE:
            return False, "LIVE_CONFIRMATION phrase is missing or wrong"
        return True, "all live guards satisfied"


class LiveBrokerGuard:
    """Locked live order path. Logs every request and refuses unless the gate is open.

    Args:
        settings: Resolved settings (used for the gate).
        client_factory: Returns an authenticated GrowwFreeTierClient. Called only
            after the gate opens, so no login happens while live trading is locked.
    """

    def __init__(
        self,
        settings: Settings,
        client_factory: Optional[Callable[[], GrowwFreeTierClient]] = None,
    ) -> None:
        self.gate = LiveTradingGate(settings)
        self._client_factory = client_factory or GrowwFreeTierClient.authenticate_from_env
        self._client: Optional[GrowwFreeTierClient] = None

    @staticmethod
    def log_request(request: OrderRequest) -> None:
        """Log every parameter of a would-be groww.place_order call."""
        logger.warning(
            "groww.place_order(trading_symbol=%s, transaction_type=%s, quantity=%d, "
            "exchange=%s, segment=%s, product=%s, order_type=%s, price=%s, "
            "trigger_price=%s, validity=%s, order_reference_id=%s)",
            request.trading_symbol, request.transaction_type, request.quantity,
            request.exchange, request.segment, request.product, request.order_type,
            request.price, request.trigger_price, request.validity, request.order_reference_id,
        )

    def place_order(self, request: OrderRequest) -> dict:
        """Send a live order if and only if every guard is open.

        Raises:
            LiveTradingDisabledError: When any guard is closed (the default).
        """
        self.log_request(request)
        allowed, reason = self.gate.check()
        if not allowed:
            logger.warning("LIVE ORDER BLOCKED: %s. Nothing was sent to Groww.", reason)
            raise LiveTradingDisabledError(f"live order blocked: {reason}")
        if self._client is None:
            self._client = self._client_factory()
        # ---- LIVE HOOK: groww.place_order -----------------------------------
        response = self._client.place_order(request)
        # ---- end LIVE HOOK --------------------------------------------------
        logger.warning("LIVE ORDER SENT ref=%s response=%s", request.order_reference_id, response)
        return response
