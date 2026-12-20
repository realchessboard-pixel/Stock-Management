"""Causal technical indicators on pandas objects.

Every function here only looks backward: the value at row ``i`` depends on
rows ``<= i``. That property lets the replay engine precompute features once
for a whole history without introducing lookahead bias.
"""

from __future__ import annotations

import numpy as np
import pandas as pd


def ema(series: pd.Series, span: int) -> pd.Series:
    """Exponential moving average with the standard alpha = 2 / (span + 1)."""
    if span < 1:
        raise ValueError("span must be >= 1")
    return series.ewm(span=span, adjust=False, min_periods=span).mean()


def rsi(close: pd.Series, period: int = 14) -> pd.Series:
    """Relative Strength Index using Wilder's smoothing.

    Returns values in [0, 100]. Where average loss is zero the RSI is 100.
    """
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = gain.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
    avg_loss = loss.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    out = 100.0 - (100.0 / (1.0 + rs))
    return out.where(avg_loss != 0.0, 100.0)


def atr(high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14) -> pd.Series:
    """Average True Range using Wilder's smoothing."""
    prev_close = close.shift(1)
    true_range = pd.concat(
        [high - low, (high - prev_close).abs(), (low - prev_close).abs()], axis=1
    ).max(axis=1)
    return true_range.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()


def typical_price(df: pd.DataFrame) -> pd.Series:
    """(High + Low + Close) / 3."""
    return (df["high"] + df["low"] + df["close"]) / 3.0


def session_vwap(df: pd.DataFrame) -> pd.Series:
    """Cumulative intraday VWAP that resets at each session (calendar date in IST).

    Requires a tz-aware DatetimeIndex and columns high, low, close, volume.
    """
    tp = typical_price(df)
    pv = tp * df["volume"]
    session = pd.Series(df.index.date, index=df.index)
    cum_pv = pv.groupby(session).cumsum()
    cum_vol = df["volume"].groupby(session).cumsum().replace(0.0, np.nan)
    return cum_pv / cum_vol


def rolling_vwap(df: pd.DataFrame, window: int) -> pd.Series:
    """Rolling VWAP over the last ``window`` bars: an anchored-VWAP proxy for daily data."""
    tp = typical_price(df)
    num = (tp * df["volume"]).rolling(window, min_periods=window).sum()
    den = df["volume"].rolling(window, min_periods=window).sum().replace(0.0, np.nan)
    return num / den


def daily_from_intraday(df: pd.DataFrame) -> pd.DataFrame:
    """Aggregate intraday bars into daily OHLCV, indexed by session date (tz-naive)."""
    grouped = df.groupby(df.index.date)
    daily = pd.DataFrame(
        {
            "open": grouped["open"].first(),
            "high": grouped["high"].max(),
            "low": grouped["low"].min(),
            "close": grouped["close"].last(),
            "volume": grouped["volume"].sum(),
        }
    )
    daily.index = pd.to_datetime(daily.index)
    return daily
