"""Market-data providers.

``YahooProvider`` uses yfinance with ``auto_adjust=True`` so that OHLC is
split- and dividend-adjusted. Its network call is injectable, so the tests
never reach Yahoo. Bonus-issue adjustment on Yahoo data is not verified here;
the validator's large-move warning is the backstop.

``CsvProvider`` reads ``<dir>/<SYMBOL>.csv`` files. It is for offline runs
and for anything exported from another source.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import date, timedelta
from pathlib import Path
from typing import Callable, Optional

import pandas as pd


class ProviderError(RuntimeError):
    """A provider could not return data for a symbol."""


class MarketDataProvider(ABC):
    name: str = "provider"

    @abstractmethod
    def fetch_daily(self, symbol: str, ticker: str, start: date, end: date) -> pd.DataFrame:
        """Daily bars for ``start`` to ``end`` inclusive, indexed by date."""


HistoryFn = Callable[[str, date, date], pd.DataFrame]


def _yahoo_history(ticker: str, start: date, end_inclusive: date) -> pd.DataFrame:
    import yfinance as yf  # imported lazily so tests do not need network

    # yfinance treats ``end`` as exclusive, so add one day.
    return yf.Ticker(ticker).history(
        start=start.isoformat(),
        end=(end_inclusive + timedelta(days=1)).isoformat(),
        auto_adjust=True,
        actions=False,
    )


class YahooProvider(MarketDataProvider):
    name = "yahoo"

    def __init__(self, history_fn: Optional[HistoryFn] = None) -> None:
        self._history = history_fn or _yahoo_history

    def fetch_daily(self, symbol: str, ticker: str, start: date, end: date) -> pd.DataFrame:
        try:
            raw = self._history(ticker, start, end)
        except Exception as exc:  # network, rate limit, delisting: all reported the same way
            raise ProviderError(f"{symbol}: yahoo request failed: {exc}") from exc
        if raw is None or len(raw) == 0:
            return _empty_frame()  # "no bars in this window" is a valid answer; the feed decides
        return _normalise_ohlcv(raw, symbol)


class CsvProvider(MarketDataProvider):
    name = "csv"

    def __init__(self, directory: Path) -> None:
        self.directory = Path(directory)

    def fetch_daily(self, symbol: str, ticker: str, start: date, end: date) -> pd.DataFrame:
        path = self.directory / f"{symbol}.csv"
        if not path.exists():
            raise ProviderError(f"{symbol}: no file at {path}")
        raw = pd.read_csv(path)
        if "date" not in raw.columns:
            raise ProviderError(f"{symbol}: {path.name} needs a 'date' column")
        raw = raw.set_index(pd.to_datetime(raw.pop("date")).dt.date)
        frame = _normalise_ohlcv(raw, symbol)
        inside = [d for d in frame.index if start <= d <= end]
        return frame.loc[inside] if inside else _empty_frame()


def _empty_frame() -> pd.DataFrame:
    return pd.DataFrame(
        columns=["open", "high", "low", "close", "volume"],
        index=pd.Index([], name="date"),
        dtype=float,
    )


def _normalise_ohlcv(raw: pd.DataFrame, symbol: str) -> pd.DataFrame:
    frame = raw.copy()
    if isinstance(frame.columns, pd.MultiIndex):
        frame.columns = [str(c[0]) for c in frame.columns]
    frame.columns = [str(c).strip().lower() for c in frame.columns]
    missing = [c for c in ("open", "high", "low", "close", "volume") if c not in frame.columns]
    if missing:
        raise ProviderError(f"{symbol}: response is missing columns {missing}")
    frame = frame[["open", "high", "low", "close", "volume"]].astype(float)
    frame.index = pd.Index([_to_date(v) for v in frame.index], name="date")
    return frame


def _to_date(value) -> date:
    if isinstance(value, pd.Timestamp):
        return value.date()
    if isinstance(value, date):
        return value
    return pd.Timestamp(value).date()
