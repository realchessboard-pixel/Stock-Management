from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import pytest

from swing.data.calendar import TradingCalendar
from swing.data.provider import MarketDataProvider, ProviderError
from swing.data.store import BarStore
from swing.data.universe import Universe, load_universe

SYNTHETIC_START = date(2024, 1, 1)


def weekday_range(start: date, end: date) -> list[date]:
    days, cursor = [], start
    while cursor <= end:
        if cursor.weekday() < 5:
            days.append(cursor)
        cursor += timedelta(days=1)
    return days


def make_bars(start: date, end: date, base: float = 100.0, drift: float = 0.05) -> pd.DataFrame:
    """Deterministic weekday bars. Prices stay positive and OHLC is consistent."""
    rows = []
    price = base
    for i, day in enumerate(weekday_range(start, end)):
        price = price * (1 + drift / 100) + (0.5 if i % 2 else -0.3)
        open_ = round(price * 0.998, 2)
        close = round(price, 2)
        high = round(max(open_, close) * 1.01, 2)
        low = round(min(open_, close) * 0.99, 2)
        rows.append({"date": day, "open": open_, "high": high, "low": low, "close": close, "volume": 1_000_000.0 + i})
    return pd.DataFrame(rows).set_index("date")


class FakeProvider(MarketDataProvider):
    """Serves synthetic bars and records each call. Can fail chosen symbols."""

    name = "fake"

    def __init__(self, fail: set[str] | None = None, bad_data: set[str] | None = None) -> None:
        self.calls: list[tuple[str, date, date]] = []
        self.fail = fail or set()
        self.bad_data = bad_data or set()

    def fetch_daily(self, symbol, ticker, start, end):
        self.calls.append((symbol, start, end))
        if symbol in self.fail:
            raise ProviderError(f"{symbol}: simulated outage")
        frame = make_bars(start, end)
        if symbol in self.bad_data:
            frame.iloc[2, frame.columns.get_loc("high")] = frame.iloc[2]["low"] - 5  # high below low
        return frame


@pytest.fixture
def calendar() -> TradingCalendar:
    # One holiday (Republic Day style) and coverage for 2024 and 2025.
    return TradingCalendar.with_holidays([date(2024, 1, 26)], years=[2024, 2025])


@pytest.fixture
def universe(tmp_path: Path) -> Universe:
    path = tmp_path / "universe.csv"
    path.write_text(
        "symbol,yahoo_ticker,verified,note\n"
        "AAA,AAA.NS,true,ok\n"
        "BBB,BBB.NS,false,unverified\n"
        "CCC,CCC.NS,true,ok\n",
        encoding="utf-8",
    )
    return load_universe(path)


@pytest.fixture
def store(tmp_path: Path) -> BarStore:
    return BarStore(tmp_path / "data" / "bars.db")
