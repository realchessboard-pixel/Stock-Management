"""Causal indicators. Each value at row t uses only rows <= t."""

from __future__ import annotations

import pandas as pd


def sma(series: pd.Series, period: int) -> pd.Series:
    return series.rolling(period).mean()


def ema(series: pd.Series, period: int) -> pd.Series:
    return series.ewm(span=period, adjust=False).mean()


def true_range(high: pd.Series, low: pd.Series, close: pd.Series) -> pd.Series:
    prev_close = close.shift(1)
    ranges = pd.concat(
        [high - low, (high - prev_close).abs(), (low - prev_close).abs()],
        axis=1,
    )
    return ranges.max(axis=1)


def atr(high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14) -> pd.Series:
    """Wilder's ATR. Uses an EWM with alpha = 1/period, which matches Wilder's smoothing.

    The first values are biased because the average has not settled. Callers
    should not trade on ATR until at least ``period + 1`` bars exist.
    """
    return true_range(high, low, close).ewm(alpha=1.0 / period, adjust=False).mean()
