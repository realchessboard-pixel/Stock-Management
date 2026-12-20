"""Hard risk guardrails and pre-trade approval.

No order, paper or live, is created without passing :meth:`RiskManager.evaluate`.
The checks are:

1. Daily kill switch: once day P&L falls to -MAX_DAILY_LOSS_PCT of day-start equity,
   no new entries are approved for the rest of the day.
2. Maximum open positions and no duplicate positions in the same symbol.
3. Re-entry cooldown after a losing exit in the same symbol.
4. Market hours, weekends and NSE holidays, with separate entry cut-offs per product.
5. Shorting only for intraday products and only when enabled in config.
6. Liquidity floors (average volume and minimum price) re-checked at approval time.
7. Position size from risk budget: risk = equity x MAX_RISK_PER_TRADE_PCT,
   shares = budget / (entry - stop), then reduced until the net risk
   *after* estimated charges and slippage fits inside the budget.
8. Free-capital check and a notional cap.
9. Net reward:risk after estimated round-trip charges must meet the minimum.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, time
from typing import Mapping, Optional

from .config import IST, Direction, Product, RiskLimits, SessionRules
from .costs import ChargeBreakdown, IndianCostModel
from .scanner import TradeSignal


@dataclass(frozen=True)
class AccountState:
    """Point-in-time account view used for approval decisions.

    Attributes:
        equity: Cash plus unrealised P&L on open positions, net of entry charges.
        day_start_equity: Equity at the start of the trading day.
        open_symbols: Symbols with an open position.
        open_count: Number of open positions.
        committed_notional: Sum of open positions' entry value.
        last_loss_exit: Latest losing exit time per symbol, for the cooldown.
        now: Current time, timezone-aware IST.
    """

    equity: float
    day_start_equity: float
    open_symbols: frozenset[str]
    open_count: int
    committed_notional: float
    last_loss_exit: Mapping[str, datetime]
    now: datetime

    @property
    def day_pnl(self) -> float:
        """Equity change since the start of the day, in INR."""
        return self.equity - self.day_start_equity

    @property
    def day_pnl_pct(self) -> float:
        """Equity change since the start of the day, as a percent of day-start equity."""
        if self.day_start_equity <= 0:
            return -100.0
        return self.day_pnl / self.day_start_equity * 100.0


@dataclass(frozen=True)
class RiskDecision:
    """Result of pre-trade risk evaluation.

    Attributes:
        approved: True only when ``blocks`` is empty and quantity is at least 1.
        quantity: Approved share count (0 when blocked).
        notional: quantity x entry price.
        round_trip_charges: Estimated statutory and broker charges for entry to target.
        est_slippage: Estimated slippage cost for both legs, in INR.
        net_risk: Expected loss at the stop, after charges and slippage, in INR.
        net_reward: Expected gain at the target, after charges and slippage, in INR.
        net_reward_risk: net_reward / net_risk.
        blocks: Every reason the trade was rejected. Empty when approved.
    """

    approved: bool
    quantity: int
    notional: float
    round_trip_charges: ChargeBreakdown
    est_slippage: float
    net_risk: float
    net_reward: float
    net_reward_risk: float
    blocks: tuple[str, ...]


class RiskManager:
    """Approves or rejects trade signals against the configured guardrails.

    Args:
        limits: Risk limits.
        costs: Indian cost model used for charge estimates.
        session: Session times and holidays.
    """

    def __init__(
        self,
        limits: RiskLimits,
        costs: IndianCostModel,
        session: SessionRules,
        intraday_shorts_enabled: bool = False,
    ) -> None:
        self.limits = limits
        self.costs = costs
        self.session = session
        self.intraday_shorts_enabled = intraday_shorts_enabled

    # ----- market hours -------------------------------------------------
    def entry_window_block(self, now: datetime, product: Product) -> Optional[str]:
        """Return a reason string if new entries are not allowed at ``now``, else None."""
        local = now.astimezone(IST)
        if local.weekday() >= 5:
            return "market closed: weekend"
        if local.date() in self.session.holidays:
            return f"market closed: NSE holiday {local.date().isoformat()}"
        cutoff: time = (
            self.session.intraday_entry_cutoff
            if product is Product.INTRADAY
            else self.session.delivery_entry_cutoff
        )
        current = local.time()
        if current < self.session.open_time:
            return f"market not open yet (opens {self.session.open_time.strftime('%H:%M')} IST)"
        if current >= cutoff:
            return f"entry cut-off passed ({cutoff.strftime('%H:%M')} IST for {product.value})"
        return None

    # ----- kill switch --------------------------------------------------
    def kill_switch_engaged(self, account: AccountState) -> bool:
        """True when day P&L has reached the daily loss limit."""
        return account.day_pnl_pct <= -self.limits.max_daily_loss_pct

    # ----- sizing and economics -----------------------------------------
    def _slippage_cost(self, signal: TradeSignal, quantity: int) -> float:
        slip = self.costs.schedule(signal.product).slippage_pct
        return 2.0 * slip * signal.entry_price * quantity

    def _net_risk(self, signal: TradeSignal, quantity: int) -> float:
        charges = self.costs.trade_charges(
            signal.direction, signal.entry_price, signal.stop_loss, quantity, signal.product
        ).total
        return signal.risk_per_share * quantity + charges + self._slippage_cost(signal, quantity)

    def _net_reward(self, signal: TradeSignal, quantity: int) -> float:
        charges = self.costs.trade_charges(
            signal.direction, signal.entry_price, signal.target_price, quantity, signal.product
        ).total
        return signal.reward_per_share * quantity - charges - self._slippage_cost(signal, quantity)

    def position_size(self, equity: float, signal: TradeSignal) -> int:
        """Largest share count that keeps net stop-out loss within the per-trade risk budget.

        Sizing is never all-in: the budget is ``equity x MAX_RISK_PER_TRADE_PCT``,
        divided by the per-share stop distance, then capped by notional and
        reduced until charges and slippage fit inside the budget.
        """
        budget = equity * self.limits.max_risk_per_trade_pct / 100.0
        if signal.risk_per_share <= 0 or budget <= 0:
            return 0
        qty = math.floor(budget / signal.risk_per_share)
        max_notional = equity * self.limits.max_position_notional_pct / 100.0
        qty = min(qty, math.floor(max_notional / signal.entry_price))
        while qty > 0 and self._net_risk(signal, qty) > budget:
            qty -= 1
        return max(qty, 0)

    # ----- approval -----------------------------------------------------
    def evaluate(self, signal: TradeSignal, account: AccountState) -> RiskDecision:
        """Run every guardrail and return an approval or a list of block reasons."""
        blocks: list[str] = []
        lim = self.limits

        if self.kill_switch_engaged(account):
            blocks.append(
                f"daily kill switch: day P&L {account.day_pnl_pct:+.2f}% "
                f"reached -{lim.max_daily_loss_pct:.1f}% limit"
            )
        if account.open_count >= lim.max_open_positions:
            blocks.append(f"max open positions reached ({account.open_count}/{lim.max_open_positions})")
        if signal.symbol in account.open_symbols:
            blocks.append(f"already holding an open position in {signal.symbol}")
        last_loss = account.last_loss_exit.get(signal.symbol)
        if last_loss is not None:
            minutes = (account.now - last_loss).total_seconds() / 60.0
            if minutes < lim.reentry_cooldown_minutes:
                blocks.append(
                    f"re-entry cooldown: lost on {signal.symbol} {minutes:.0f} min ago "
                    f"(cooldown {lim.reentry_cooldown_minutes} min)"
                )
        window_block = self.entry_window_block(account.now, signal.product)
        if window_block:
            blocks.append(window_block)
        if signal.direction is Direction.SHORT and (
            signal.product is Product.DELIVERY or not self.intraday_shorts_enabled
        ):
            blocks.append("shorting not permitted for this product or configuration")
        # Written as "not (x >= floor)" so that a missing or NaN value fails closed.
        avg_volume = signal.metrics.get("avg_daily_volume", float("nan"))
        if not (avg_volume >= lim.min_avg_volume):
            blocks.append(f"liquidity below {lim.min_avg_volume:,.0f} average daily volume")
        if not (signal.entry_price >= lim.min_price):
            blocks.append(f"price below minimum {lim.min_price:.2f}")

        qty = self.position_size(account.equity, signal)
        free_capital = account.equity - account.committed_notional
        if qty > 0 and qty * signal.entry_price > free_capital:
            qty = max(0, math.floor(free_capital / signal.entry_price))
        if qty < 1:
            blocks.append("risk budget too small to buy one share at this stop distance")

        if qty >= 1:
            net_risk = self._net_risk(signal, qty)
            net_reward = self._net_reward(signal, qty)
            ratio = net_reward / net_risk if net_risk > 0 else 0.0
            charges = self.costs.trade_charges(
                signal.direction, signal.entry_price, signal.target_price, qty, signal.product
            )
            if ratio < lim.min_net_reward_risk:
                blocks.append(
                    f"net reward:risk {ratio:.2f} after charges below minimum {lim.min_net_reward_risk:.2f}"
                )
        else:
            net_risk = net_reward = ratio = 0.0
            charges = ChargeBreakdown()

        return RiskDecision(
            approved=not blocks,
            quantity=qty if not blocks else 0,
            notional=round(qty * signal.entry_price, 2),
            round_trip_charges=charges,
            est_slippage=round(self._slippage_cost(signal, qty), 2) if qty >= 1 else 0.0,
            net_risk=round(net_risk, 2),
            net_reward=round(net_reward, 2),
            net_reward_risk=round(ratio, 3),
            blocks=tuple(blocks),
        )
