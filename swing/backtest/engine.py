"""Daily event loop: next-open fills, sizing, stops and costs.

Timing for each trading day D, in this order:
  A. Orders decided at the close of D-1 fill at today's open. Sells first,
     then buys, so that sells free up cash and slots.
  B. Stops are checked on today's bar for every held position, including
     positions bought at today's open. A gap through the stop fills at the
     open. An intraday touch fills at the stop price. Both fills are adjusted
     for slippage.
  C. Equity is marked to today's close.
  D. Strategies see bars up to and including today's close and return an
     intent. Intents are queued for D+1. Nothing fills at the decision price.

Stops are fixed at entry: entry reference price minus stop_atr_mult * ATR at
the signal close. There is no trailing stop and no profit target. Exits come
from the strategy's SELL signal or from the stop. There is no leverage, no
short selling and no averaging down.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date
from typing import Mapping, Optional

import pandas as pd

from .costs import BUY, SELL, CostSchedule
from .indicators import atr
from .strategy import Action, Strategy


class EngineConfigError(ValueError):
    pass


@dataclass(frozen=True)
class RiskConfig:
    capital: float = 50_000.0
    risk_per_trade: float = 0.01
    max_position_fraction: float = 0.20
    max_positions: int = 5
    stop_atr_mult: float = 2.0
    atr_period: int = 14

    def __post_init__(self) -> None:
        if self.capital <= 0:
            raise EngineConfigError("capital must be positive")
        if not 0 < self.risk_per_trade <= 0.05:
            raise EngineConfigError("risk_per_trade must be in (0, 0.05]")
        if not 0 < self.max_position_fraction <= 1:
            raise EngineConfigError("max_position_fraction must be in (0, 1]")
        if self.max_positions < 1:
            raise EngineConfigError("max_positions must be at least 1")
        if self.stop_atr_mult <= 0:
            raise EngineConfigError("stop_atr_mult must be positive")
        if self.atr_period < 1:
            raise EngineConfigError("atr_period must be at least 1")


@dataclass
class Position:
    symbol: str
    qty: int
    entry_date: date
    entry_px: float      # after slippage
    entry_raw: float     # open before slippage
    stop: float
    entry_charges: float


@dataclass(frozen=True)
class Trade:
    symbol: str
    entry_date: date
    exit_date: date
    qty: int
    entry_px: float
    exit_px: float
    gross_pnl: float     # includes slippage, excludes charges
    charges: float       # entry + exit
    slippage_cost: float # already inside gross_pnl; reported separately
    net_pnl: float       # gross_pnl - charges
    reason: str          # SIGNAL, STOP, STOP_GAP


@dataclass
class _Pending:
    action: Action
    atr: Optional[float]
    equity_at_signal: float


@dataclass
class BacktestResult:
    strategy_name: str
    params: dict
    daily: pd.DataFrame            # index: date; columns equity, cash, positions
    trades: list[Trade]
    open_positions: list[Position]
    notes: list[str] = field(default_factory=list)

    @property
    def total_charges(self) -> float:
        return sum(t.charges for t in self.trades)

    @property
    def total_slippage(self) -> float:
        return sum(t.slippage_cost for t in self.trades)


def run_backtest(
    frames: Mapping[str, pd.DataFrame],
    strategy: Strategy,
    risk: RiskConfig,
    costs: CostSchedule,
    start: date,
    end: date,
    params: Optional[dict] = None,
) -> BacktestResult:
    """Run one strategy over validated daily frames between start and end inclusive.

    ``frames`` maps symbol to a date-indexed frame with open, high, low, close
    and volume columns, as produced by the Phase 1 feed.
    """
    if end < start:
        raise EngineConfigError("end must be on or after start")

    index = {sym: {d: i for i, d in enumerate(f.index)} for sym, f in frames.items()}
    dates = sorted({d for f in frames.values() for d in f.index if start <= d <= end})
    notes: list[str] = []

    cash = risk.capital
    positions: dict[str, Position] = {}
    pending: dict[str, _Pending] = {}
    last_close: dict[str, float] = {}
    trades: list[Trade] = []
    rows: list[dict] = []

    def bar(sym: str, day: date) -> Optional[pd.Series]:
        i = index[sym].get(day)
        return None if i is None else frames[sym].iloc[i]

    for day in dates:
        # A. Orders queued at yesterday's close fill at today's open.
        for sym in sorted(pending, key=lambda s: (pending[s].action is not Action.SELL, s)):
            b = bar(sym, day)
            if b is None:
                continue  # no bar today: order stays queued
            order = pending.pop(sym)
            raw_open = float(b["open"])
            if order.action is Action.SELL:
                if sym in positions:
                    cash, trade = _close(positions.pop(sym), day, raw_open, "SIGNAL", costs, cash)
                    trades.append(trade)
            elif order.action is Action.BUY:
                if sym in positions:
                    continue
                if len(positions) >= risk.max_positions:
                    notes.append(f"{day} {sym}: buy skipped, {risk.max_positions} positions already open")
                    continue
                cash, pos, reason = _open(sym, day, raw_open, order, risk, costs, cash)
                if pos is None:
                    notes.append(f"{day} {sym}: buy skipped, {reason}")
                else:
                    positions[sym] = pos

        # B. Stops on today's bar, including positions opened at today's open.
        for sym in sorted(positions):
            b = bar(sym, day)
            if b is None:
                continue
            pos = positions[sym]
            raw_open, low = float(b["open"]), float(b["low"])
            if raw_open <= pos.stop:
                cash, trade = _close(pos, day, raw_open, "STOP_GAP", costs, cash)
            elif low <= pos.stop:
                cash, trade = _close(pos, day, pos.stop, "STOP", costs, cash)
            else:
                continue
            del positions[sym]
            trades.append(trade)

        # C. Mark to market at today's close.
        for sym in frames:
            b = bar(sym, day)
            if b is not None:
                last_close[sym] = float(b["close"])
        marked = sum(p.qty * last_close[s] for s, p in positions.items())
        equity = cash + marked
        rows.append({"date": day, "equity": equity, "cash": cash, "positions": len(positions)})

        # D. Strategy decisions at today's close, queued for tomorrow.
        for sym in sorted(frames):
            i = index[sym].get(day)
            if i is None or sym in pending:
                continue
            bars = frames[sym].iloc[: i + 1]
            if bars.index[-1] != day:
                raise AssertionError("lookahead guard: bars must end on the decision day")
            if len(bars) < max(strategy.warmup, risk.atr_period + 1):
                continue
            holding = sym in positions
            intent = strategy.decide(sym, bars, holding)
            if intent is Action.BUY and not holding:
                sig_atr = float(atr(bars["high"], bars["low"], bars["close"], risk.atr_period).iloc[-1])
                pending[sym] = _Pending(Action.BUY, sig_atr, equity)
            elif intent is Action.SELL and holding:
                pending[sym] = _Pending(Action.SELL, None, equity)

    daily = pd.DataFrame(rows).set_index("date") if rows else pd.DataFrame(
        columns=["equity", "cash", "positions"]
    )
    if pending:
        notes.append(f"{len(pending)} order(s) still queued at end of window, never filled")
    return BacktestResult(
        strategy_name=strategy.name,
        params=dict(params or {}),
        daily=daily,
        trades=trades,
        open_positions=list(positions.values()),
        notes=notes,
    )


def _open(
    sym: str,
    day: date,
    raw_open: float,
    order: _Pending,
    risk: RiskConfig,
    costs: CostSchedule,
    cash: float,
) -> tuple[float, Optional[Position], str]:
    if order.atr is None or not math.isfinite(order.atr) or order.atr <= 0:
        return cash, None, "ATR unavailable or zero"
    ref = costs.slipped_buy(raw_open)
    stop = ref - risk.stop_atr_mult * order.atr
    if stop <= 0:
        return cash, None, "stop would be at or below zero"
    per_share_risk = ref - stop
    qty = min(
        math.floor(risk.risk_per_trade * order.equity_at_signal / per_share_risk),
        math.floor(risk.max_position_fraction * order.equity_at_signal / ref),
    )
    while qty > 0 and qty * ref + costs.charges(BUY, qty * ref) > cash:
        qty -= 1
    if qty < 1:
        return cash, None, "position size below one share after limits or cash"
    notional = qty * ref
    charges = costs.charges(BUY, notional)
    pos = Position(
        symbol=sym,
        qty=qty,
        entry_date=day,
        entry_px=ref,
        entry_raw=raw_open,
        stop=stop,
        entry_charges=charges,
    )
    return cash - notional - charges, pos, ""


def _close(
    pos: Position,
    day: date,
    raw_px: float,
    reason: str,
    costs: CostSchedule,
    cash: float,
) -> tuple[float, Trade]:
    fill = costs.slipped_sell(raw_px)
    notional = fill * pos.qty
    exit_charges = costs.charges(SELL, notional)
    gross = (fill - pos.entry_px) * pos.qty
    # Slippage costs, both positive: paid above the raw open on entry, below the raw price on exit.
    slip = (pos.entry_px - pos.entry_raw) * pos.qty + (raw_px - fill) * pos.qty
    charges = pos.entry_charges + exit_charges
    trade = Trade(
        symbol=pos.symbol,
        entry_date=pos.entry_date,
        exit_date=day,
        qty=pos.qty,
        entry_px=pos.entry_px,
        exit_px=fill,
        gross_pnl=gross,
        charges=charges,
        slippage_cost=slip,
        net_pnl=gross - charges,
        reason=reason,
    )
    return cash + notional - exit_charges, trade
