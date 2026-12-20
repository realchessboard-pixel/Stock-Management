"""Zero-cost market data layer.

This module never calls Groww's paid Live Data, LTP, OHLC or Historical Candle
APIs. Price data comes from:

* :class:`YFinanceDataProvider`: free Yahoo Finance history, throttled, with a
  local SQLite cache so repeated scans do not hammer the endpoint.
* :class:`ReplayProvider`: CSV or SQLite files on disk for offline backtests
  and tests.

Both produce the same canonical structures: a tz-aware IST DataFrame indexed
by timestamp with open/high/low/close/volume, plus derived ``vwap`` (intraday
only) and ``day_change_pct``. :func:`frame_to_candles` converts that frame into
immutable :class:`Candle` records.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

import pandas as pd

from .config import IST, DataSettings, Instrument, Timeframe
from .indicators import session_vwap

logger = logging.getLogger(__name__)

REQUIRED_COLUMNS: tuple[str, ...] = ("open", "high", "low", "close", "volume")


class DataFeedError(RuntimeError):
    """Raised when market data cannot be obtained or is unusable."""


@dataclass(frozen=True)
class Candle:
    """One normalised OHLCV bar.

    Attributes:
        symbol: Clean trading symbol (e.g. "RELIANCE").
        timestamp: Bar timestamp, timezone-aware in IST.
        open, high, low, close: Prices in INR.
        volume: Shares traded in the bar.
        vwap: Session VWAP up to and including this bar (intraday only).
        day_change_pct: Percent change versus the previous session close.
    """

    symbol: str
    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float
    vwap: Optional[float] = None
    day_change_pct: Optional[float] = None

    def __post_init__(self) -> None:
        if self.timestamp.tzinfo is None:
            raise ValueError("Candle.timestamp must be timezone-aware")
        if min(self.open, self.high, self.low, self.close) <= 0:
            raise ValueError(f"{self.symbol} {self.timestamp}: prices must be positive")
        if self.high < self.low:
            raise ValueError(f"{self.symbol} {self.timestamp}: high < low")
        if self.volume < 0:
            raise ValueError(f"{self.symbol} {self.timestamp}: negative volume")


def canonicalize(raw: pd.DataFrame, timeframe: Timeframe) -> pd.DataFrame:
    """Turn any OHLCV frame into the canonical form used across the system.

    Steps: lower-case columns, coerce the index to tz-aware IST, drop invalid
    or duplicate rows, then derive ``vwap`` (intraday) and ``day_change_pct``.

    Args:
        raw: Frame with a datetime index (or ``timestamp`` column) and OHLCV columns.
        timeframe: Bar size, used to decide whether intraday VWAP applies.

    Returns:
        A new DataFrame sorted by time with columns open, high, low, close,
        volume, vwap, day_change_pct.

    Raises:
        DataFeedError: If required columns are missing.
    """
    df = raw.copy()
    df.columns = [str(c).lower() for c in df.columns]
    if "timestamp" in df.columns:
        df = df.set_index("timestamp")
    missing = [c for c in REQUIRED_COLUMNS if c not in df.columns]
    if missing:
        raise DataFeedError(f"missing columns: {missing}")

    index = pd.to_datetime(df.index)
    if index.tz is None:
        index = index.tz_localize(IST)
    else:
        index = index.tz_convert(IST)
    df.index = index
    df = df[list(REQUIRED_COLUMNS)].astype(float)
    df["volume"] = df["volume"].fillna(0.0)
    df = df.dropna(subset=["open", "high", "low", "close"])
    df = df[(df[["open", "high", "low", "close"]] > 0).all(axis=1) & (df["high"] >= df["low"])]
    df = df[~df.index.duplicated(keep="last")].sort_index()

    session = pd.Series(df.index.date, index=df.index)
    session_last_close = df["close"].groupby(session.values).last()
    prev_session_close = session.map(session_last_close.shift(1))
    if timeframe is Timeframe.DAILY:
        df["day_change_pct"] = df["close"].pct_change() * 100.0
        df["vwap"] = float("nan")
    else:
        first_open = df["open"].groupby(session.values).transform("first")
        reference = prev_session_close.fillna(first_open)
        df["day_change_pct"] = (df["close"] / reference - 1.0) * 100.0
        df["vwap"] = session_vwap(df)
    return df.round({"day_change_pct": 4, "vwap": 4})


def frame_to_candles(symbol: str, frame: pd.DataFrame) -> list[Candle]:
    """Convert a canonical frame into immutable Candle records."""
    candles: list[Candle] = []
    for ts, row in frame.iterrows():
        vwap = None if pd.isna(row.get("vwap")) else float(row["vwap"])
        dcp = None if pd.isna(row.get("day_change_pct")) else float(row["day_change_pct"])
        candles.append(
            Candle(
                symbol=symbol,
                timestamp=ts.to_pydatetime(),
                open=float(row["open"]),
                high=float(row["high"]),
                low=float(row["low"]),
                close=float(row["close"]),
                volume=float(row["volume"]),
                vwap=vwap,
                day_change_pct=dcp,
            )
        )
    return candles


class MarketDataProvider(ABC):
    """Interface every price source implements."""

    name: str = "base"

    @abstractmethod
    def fetch(self, instrument: Instrument, timeframe: Timeframe) -> pd.DataFrame:
        """Return a canonical frame of bars for the instrument (see :func:`canonicalize`)."""

    def get_candles(
        self,
        instrument: Instrument,
        timeframe: Timeframe,
        as_of: Optional[datetime] = None,
        last_n: Optional[int] = None,
    ) -> list[Candle]:
        """Return Candle records, optionally truncated to bars at or before ``as_of``.

        Args:
            instrument: Symbol to fetch.
            timeframe: Bar size.
            as_of: If given, drop bars stamped after this time (no lookahead).
            last_n: If given, keep only the most recent ``last_n`` bars.
        """
        frame = self.fetch(instrument, timeframe)
        if as_of is not None:
            frame = frame[frame.index <= as_of]
        if last_n is not None:
            frame = frame.tail(last_n)
        return frame_to_candles(instrument.symbol, frame)


class Throttle:
    """Enforces a minimum interval between outbound requests.

    The clock and sleep functions are injectable so tests run instantly.
    """

    def __init__(
        self,
        min_interval_seconds: float,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._min_interval = max(0.0, min_interval_seconds)
        self._clock = clock
        self._sleep = sleep
        self._last: Optional[float] = None

    def wait(self) -> float:
        """Block until the next request is allowed. Returns seconds slept."""
        slept = 0.0
        now = self._clock()
        if self._last is not None:
            remaining = self._min_interval - (now - self._last)
            if remaining > 0:
                self._sleep(remaining)
                slept = remaining
                now = self._clock()
        self._last = now
        return slept


class BarCache:
    """SQLite cache of normalised bars with per-series time-to-live."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path)
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS cache_meta (
                series_key TEXT PRIMARY KEY,
                fetched_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS cached_bars (
                series_key TEXT NOT NULL,
                ts TEXT NOT NULL,
                open REAL, high REAL, low REAL, close REAL, volume REAL,
                vwap REAL, day_change_pct REAL,
                PRIMARY KEY (series_key, ts)
            );
            """
        )

    def get(self, series_key: str, max_age_seconds: float, now: float) -> Optional[pd.DataFrame]:
        """Return cached bars if fresh enough, otherwise None."""
        row = self._conn.execute(
            "SELECT fetched_at FROM cache_meta WHERE series_key = ?", (series_key,)
        ).fetchone()
        if row is None or now - row[0] > max_age_seconds:
            return None
        frame = pd.read_sql_query(
            "SELECT ts, open, high, low, close, volume, vwap, day_change_pct "
            "FROM cached_bars WHERE series_key = ? ORDER BY ts",
            self._conn,
            params=(series_key,),
        )
        if frame.empty:
            return None
        frame.index = pd.to_datetime(frame.pop("ts"), utc=True).dt.tz_convert(IST)
        return frame

    def put(self, series_key: str, frame: pd.DataFrame, now: float) -> None:
        """Replace all cached bars for a series."""
        with self._conn:
            self._conn.execute("DELETE FROM cached_bars WHERE series_key = ?", (series_key,))
            rows = [
                (
                    series_key,
                    ts.isoformat(),
                    float(r["open"]), float(r["high"]), float(r["low"]),
                    float(r["close"]), float(r["volume"]),
                    None if pd.isna(r["vwap"]) else float(r["vwap"]),
                    None if pd.isna(r["day_change_pct"]) else float(r["day_change_pct"]),
                )
                for ts, r in frame.iterrows()
            ]
            self._conn.executemany(
                "INSERT INTO cached_bars VALUES (?,?,?,?,?,?,?,?,?)", rows
            )
            self._conn.execute(
                "INSERT OR REPLACE INTO cache_meta VALUES (?, ?)", (series_key, now)
            )

    def close(self) -> None:
        """Close the underlying connection."""
        self._conn.close()


class YFinanceDataProvider(MarketDataProvider):
    """Free Yahoo Finance history via the ``yfinance`` package.

    Requests are throttled and cached. Scans within the cache TTL make no
    network calls at all.
    """

    name = "yfinance"

    def __init__(
        self,
        cache: BarCache,
        settings: DataSettings,
        throttle: Optional[Throttle] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._cache = cache
        self._settings = settings
        self._throttle = throttle or Throttle(settings.min_request_interval_seconds)
        self._clock = clock
        self.network_calls = 0

    def _ttl(self, timeframe: Timeframe) -> float:
        if timeframe is Timeframe.DAILY:
            return float(self._settings.cache_ttl_daily_seconds)
        return float(self._settings.cache_ttl_intraday_seconds)

    def _period(self, timeframe: Timeframe) -> str:
        if timeframe is Timeframe.DAILY:
            return self._settings.history_period_daily
        return self._settings.history_period_intraday

    def fetch(self, instrument: Instrument, timeframe: Timeframe) -> pd.DataFrame:
        """Fetch bars, serving from cache when fresh."""
        now = self._clock()
        key = f"{self.name}|{instrument.symbol}|{timeframe.value}"
        cached = self._cache.get(key, self._ttl(timeframe), now)
        if cached is not None:
            return cached

        raw = self._download(instrument, timeframe)
        frame = canonicalize(raw, timeframe) if not raw.empty else pd.DataFrame(
            columns=[*REQUIRED_COLUMNS, "vwap", "day_change_pct"]
        )
        if not frame.empty:
            self._cache.put(key, frame, now)
        return frame

    def _download(self, instrument: Instrument, timeframe: Timeframe) -> pd.DataFrame:
        try:
            import yfinance as yf
        except ImportError as exc:  # pragma: no cover - depends on environment
            raise DataFeedError("yfinance is not installed: pip install yfinance") from exc

        last_error: Optional[Exception] = None
        for attempt in range(self._settings.max_retries + 1):
            self._throttle.wait()
            self.network_calls += 1
            try:
                raw = yf.Ticker(instrument.yahoo_ticker).history(
                    period=self._period(timeframe),
                    interval=timeframe.value,
                    auto_adjust=False,
                    actions=False,
                )
                if raw is None:
                    raw = pd.DataFrame()
                return raw
            except Exception as exc:  # network and parsing errors are retried
                last_error = exc
                backoff = 2.0 ** attempt
                logger.warning(
                    "yfinance fetch failed for %s (attempt %d): %s; retrying in %.1fs",
                    instrument.yahoo_ticker, attempt + 1, exc, backoff,
                )
                time.sleep(backoff)
        raise DataFeedError(
            f"giving up on {instrument.yahoo_ticker} after retries: {last_error}"
        )


class ReplayProvider(MarketDataProvider):
    """Offline provider reading historical bars from a directory or SQLite file.

    Directory layout: one ``<SYMBOL>.<timeframe>.csv`` per instrument and
    timeframe, for example ``RELIANCE.1d.csv`` or ``RELIANCE.5m.csv``, with
    columns ``timestamp,open,high,low,close,volume``. Timestamps without a zone
    are read as IST.

    SQLite layout: table ``candles(symbol, timeframe, ts, open, high, low,
    close, volume)``.
    """

    name = "replay"

    def __init__(self, source: Path) -> None:
        self.source = source
        if not source.exists():
            raise DataFeedError(f"replay source not found: {source}")

    def available_symbols(self) -> list[str]:
        """Symbols with replay data available."""
        if self.source.is_dir():
            return sorted({p.name.split(".")[0] for p in self.source.glob("*.1d.csv")})
        with sqlite3.connect(self.source) as conn:
            rows = conn.execute("SELECT DISTINCT symbol FROM candles ORDER BY symbol").fetchall()
        return [r[0] for r in rows]

    def fetch(self, instrument: Instrument, timeframe: Timeframe) -> pd.DataFrame:
        """Load all bars for the instrument and timeframe from disk."""
        if self.source.is_dir():
            path = self.source / f"{instrument.symbol}.{timeframe.value}.csv"
            if not path.is_file():
                return pd.DataFrame()
            raw = pd.read_csv(path)
        else:
            with sqlite3.connect(self.source) as conn:
                raw = pd.read_sql_query(
                    "SELECT ts AS timestamp, open, high, low, close, volume FROM candles "
                    "WHERE symbol = ? AND timeframe = ? ORDER BY ts",
                    conn,
                    params=(instrument.symbol, timeframe.value),
                )
        if raw.empty:
            return pd.DataFrame()
        return canonicalize(raw, timeframe)


def replay_csv_name(symbol: str, timeframe: Timeframe) -> str:
    """File name used by :class:`ReplayProvider` for a symbol and timeframe."""
    return f"{symbol}.{timeframe.value}.csv"


def write_replay_csv(frame: pd.DataFrame, path: Path) -> int:
    """Write a canonical frame to the replay CSV layout. Returns rows written."""
    path.parent.mkdir(parents=True, exist_ok=True)
    out = frame[list(REQUIRED_COLUMNS)].copy()
    out.index.name = "timestamp"
    out.to_csv(path)
    return len(out)
