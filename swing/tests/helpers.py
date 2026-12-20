from __future__ import annotations

from datetime import date, timedelta

import pandas as pd

from swing.backtest.costs import CostSchedule
from swing.backtest.strategy import Action


class ScriptedStrategy:
    """Returns the action scheduled for (symbol, day). Records what it was shown."""

    name = "scripted"
    warmup = 1

    def __init__(self, schedule: dict | None = None, **_ignored) -> None:
        self.schedule = schedule or {}
        self.seen: list[tuple[str, date, int]] = []

    def decide(self, symbol: str, bars: pd.DataFrame, holding: bool) -> Action:
        day = bars.index[-1]
        self.seen.append((symbol, day, len(bars)))
        return self.schedule.get((symbol, day), Action.HOLD)


def zero_costs() -> CostSchedule:
    return CostSchedule(
        brokerage_per_order=0.0,
        stt_buy_rate=0.0,
        stt_sell_rate=0.0,
        exchange_rate=0.0,
        sebi_rate=0.0,
        stamp_buy_rate=0.0,
        dp_charge_per_sell=0.0,
        gst_rate=0.0,
        slippage_rate=0.0,
    )


def days(start: date, n: int) -> list[date]:
    return [start + timedelta(days=i) for i in range(n)]


def flat_frame(dates: list[date], open_: float = 101.0, high: float = 102.0, low: float = 100.0, close: float = 101.0) -> pd.DataFrame:
    """Constant bars. With high - low = 2 and close inside the range, ATR is exactly 2."""
    return pd.DataFrame(
        {
            "open": [open_] * len(dates),
            "high": [high] * len(dates),
            "low": [low] * len(dates),
            "close": [close] * len(dates),
            "volume": [1_000_000.0] * len(dates),
        },
        index=pd.Index(dates, name="date"),
    )


class SmaCross:
    """Test-only strategy: long when fast SMA is above slow SMA. Not a trading strategy."""

    name = "sma_cross"

    def __init__(self, fast: int = 5, slow: int = 20, **_ignored) -> None:
        self.fast, self.slow = int(fast), int(slow)
        self.warmup = self.slow + 1

    def decide(self, symbol, bars, holding):
        close = bars["close"]
        f = close.rolling(self.fast).mean().iloc[-1]
        s = close.rolling(self.slow).mean().iloc[-1]
        if f > s:
            return Action.BUY
        if f < s:
            return Action.SELL
        return Action.HOLD
