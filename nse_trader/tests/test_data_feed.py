"""Data layer: normalisation, throttling, caching and offline replay."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

import pandas as pd
import pytest

from nse_trader.config import IST, Instrument, Timeframe, load_settings
from nse_trader.data_feed import (
    BarCache,
    ReplayProvider,
    Throttle,
    YFinanceDataProvider,
    canonicalize,
    frame_to_candles,
    write_replay_csv,
)

from .conftest import synthetic_daily, synthetic_intraday, write_replay

INST = Instrument(symbol="TEST", yahoo_ticker="TEST.NS")


def test_canonicalize_derives_day_change_and_intraday_vwap() -> None:
    raw = synthetic_intraday(days=2)
    frame = canonicalize(raw, Timeframe.INTRADAY_5M)
    assert frame.index.tz is not None
    assert frame["vwap"].notna().all()
    first_day = frame.index.date == frame.index.date[0]
    # VWAP sits inside the bar range at every point of the first session.
    day = frame[first_day]
    assert (day["vwap"] <= day["high"].cummax() + 1e-6).all()
    assert (day["vwap"] >= day["low"].cummin() - 1e-6).all()
    # The first bar of the first session has no previous close, so it is measured from its open.
    assert day["day_change_pct"].iloc[0] == pytest.approx(
        (day["close"].iloc[0] / day["open"].iloc[0] - 1) * 100, abs=1e-3
    )


def test_canonicalize_drops_invalid_bars_and_duplicates() -> None:
    raw = synthetic_daily(5)
    raw.iloc[2, raw.columns.get_loc("high")] = raw.iloc[2]["low"] - 1  # high < low
    raw = pd.concat([raw, raw.iloc[[0]]])  # duplicate timestamp
    frame = canonicalize(raw, Timeframe.DAILY)
    assert len(frame) == 4
    assert (frame["high"] >= frame["low"]).all()


def test_canonicalize_rejects_missing_columns() -> None:
    from nse_trader.data_feed import DataFeedError

    with pytest.raises(DataFeedError):
        canonicalize(pd.DataFrame({"open": [1.0]}), Timeframe.DAILY)


def test_candles_are_validated_and_timezone_aware() -> None:
    frame = canonicalize(synthetic_daily(3), Timeframe.DAILY)
    candles = frame_to_candles("TEST", frame)
    assert len(candles) == 3
    assert candles[0].timestamp.tzinfo is not None
    with pytest.raises(ValueError):
        from nse_trader.data_feed import Candle

        Candle("X", datetime(2024, 1, 1), 1, 1, 1, 1, 1)  # naive timestamp


def test_throttle_enforces_minimum_interval() -> None:
    now = [0.0]
    slept: list[float] = []

    def sleep(s: float) -> None:
        slept.append(s)
        now[0] += s

    throttle = Throttle(1.5, clock=lambda: now[0], sleep=sleep)
    assert throttle.wait() == 0.0  # first call is free
    now[0] += 0.5
    assert throttle.wait() == pytest.approx(1.0)  # waits out the remaining 1.0 s
    assert slept == [pytest.approx(1.0)]


class _CountingProvider(YFinanceDataProvider):
    """YFinance provider whose network download is replaced by a counter."""

    def __init__(self, cache: BarCache, settings, clock) -> None:
        super().__init__(cache, settings, throttle=Throttle(0.0, sleep=lambda s: None), clock=clock)
        self.downloads = 0

    def _download(self, instrument, timeframe):  # type: ignore[override]
        self.downloads += 1
        return synthetic_daily(60, seed=9)


def test_yfinance_cache_serves_repeat_requests_within_ttl(tmp_path: Path) -> None:
    settings = load_settings({"DATA_DIR": str(tmp_path)})
    now = [1_700_000_000.0]
    cache = BarCache(tmp_path / "cache.db")
    provider = _CountingProvider(cache, settings.data, clock=lambda: now[0])

    first = provider.fetch(INST, Timeframe.DAILY)
    second = provider.fetch(INST, Timeframe.DAILY)
    assert provider.downloads == 1
    assert len(first) == len(second) == 60

    now[0] += settings.data.cache_ttl_daily_seconds + 1  # expire the TTL
    provider.fetch(INST, Timeframe.DAILY)
    assert provider.downloads == 2
    cache.close()


def test_replay_csv_provider_supports_as_of_truncation(tmp_path: Path) -> None:
    frame = synthetic_daily(40)
    write_replay(tmp_path, "TEST", frame, "1d")
    provider = ReplayProvider(tmp_path)
    assert provider.available_symbols() == ["TEST"]

    cutoff = frame.index[20].to_pydatetime()
    candles = provider.get_candles(INST, Timeframe.DAILY, as_of=cutoff)
    assert len(candles) == 21
    assert candles[-1].timestamp <= cutoff  # nothing after the cut-off is visible
    last5 = provider.get_candles(INST, Timeframe.DAILY, last_n=5)
    assert len(last5) == 5


def test_replay_missing_symbol_returns_empty(tmp_path: Path) -> None:
    write_replay(tmp_path, "TEST", synthetic_daily(5), "1d")
    provider = ReplayProvider(tmp_path)
    assert provider.fetch(Instrument("OTHER", "OTHER.NS"), Timeframe.DAILY).empty


def test_replay_sqlite_provider_reads_candles(tmp_path: Path) -> None:
    db = tmp_path / "replay.db"
    frame = canonicalize(synthetic_daily(10), Timeframe.DAILY)
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE candles (symbol TEXT, timeframe TEXT, ts TEXT, open REAL, high REAL, "
            "low REAL, close REAL, volume REAL)"
        )
        conn.executemany(
            "INSERT INTO candles VALUES (?,?,?,?,?,?,?,?)",
            [("TEST", "1d", ts.isoformat(), r.open, r.high, r.low, r.close, r.volume)
             for ts, r in frame.iterrows()],
        )
    provider = ReplayProvider(db)
    assert provider.available_symbols() == ["TEST"]
    loaded = provider.fetch(INST, Timeframe.DAILY)
    assert len(loaded) == 10
    assert loaded.index.tz is not None


def test_write_replay_csv_round_trips(tmp_path: Path) -> None:
    frame = canonicalize(synthetic_daily(12), Timeframe.DAILY)
    target = tmp_path / "TEST.1d.csv"
    assert write_replay_csv(frame, target) == 12
    again = ReplayProvider(tmp_path).fetch(INST, Timeframe.DAILY)
    assert len(again) == 12
    assert again["close"].iloc[-1] == pytest.approx(frame["close"].iloc[-1], rel=1e-6)


def test_ist_is_used_for_naive_timestamps(tmp_path: Path) -> None:
    write_replay(tmp_path, "TEST", synthetic_daily(3), "1d")
    loaded = ReplayProvider(tmp_path).fetch(INST, Timeframe.DAILY)
    assert str(loaded.index.tz) in {"Asia/Kolkata", str(IST)}
