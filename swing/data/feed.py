"""Coordinates universe, provider, validation and cache.

``DataFeed.history`` returns validated daily bars for each symbol. It fetches
only the days the cache lacks, validates new rows before storing them, and
keeps going when one symbol fails. Failures are returned in the result, not
raised, so one bad ticker does not hide the rest of the universe.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Optional

import pandas as pd

from .calendar import TradingCalendar
from .provider import MarketDataProvider, ProviderError
from .store import BarStore
from .universe import Universe
from .validate import ValidationReport, validate_daily


@dataclass
class FeedResult:
    frames: dict[str, pd.DataFrame] = field(default_factory=dict)
    failures: dict[str, str] = field(default_factory=dict)
    warnings: dict[str, list[str]] = field(default_factory=dict)
    fetched_symbols: list[str] = field(default_factory=list)

    @property
    def ok_symbols(self) -> list[str]:
        return sorted(self.frames)


class DataFeed:
    def __init__(
        self,
        provider: MarketDataProvider,
        store: BarStore,
        universe: Universe,
        calendar: TradingCalendar,
    ) -> None:
        self.provider = provider
        self.store = store
        self.universe = universe
        self.calendar = calendar

    def history(
        self,
        start: date,
        end: date,
        symbols: Optional[list[str]] = None,
        refresh: bool = False,
    ) -> FeedResult:
        if end < start:
            raise ValueError("end must be on or after start")
        wanted = symbols if symbols is not None else list(self.universe.symbols)
        result = FeedResult()

        for symbol in wanted:
            try:
                ticker = self.universe.yahoo_ticker(symbol)
            except KeyError:
                result.failures[symbol] = "not in universe"
                continue

            try:
                self._ensure_cached(symbol, ticker, start, end, refresh, result)
            except ProviderError as exc:
                result.failures[symbol] = str(exc)
                continue

            frame = self.store.load(symbol, start, end)
            if frame.empty:
                result.failures[symbol] = f"no cached bars between {start} and {end}"
                continue
            result.frames[symbol] = frame

        return result

    def _ensure_cached(
        self,
        symbol: str,
        ticker: str,
        start: date,
        end: date,
        refresh: bool,
        result: FeedResult,
    ) -> None:
        last = self.store.last_date(symbol)
        first = self.store.first_date(symbol)

        if refresh or last is None or first is None:
            windows = [(start, end)]
        else:
            windows = []
            if start < first:
                windows.append((start, first - timedelta(days=1)))
            if end > last:
                windows.append((last + timedelta(days=1), end))

        initial = refresh or last is None or first is None
        for win_start, win_end in windows:
            if win_end < win_start:
                continue
            raw = self.provider.fetch_daily(symbol, ticker, win_start, win_end)
            if raw.empty:
                if initial:
                    raise ProviderError(f"no rows for {win_start}..{win_end}")
                continue  # incremental window with no new bars yet (weekend, holiday, data not published)
            cleaned, report = validate_daily(raw, symbol, self.calendar)
            _record_warnings(result, symbol, report)
            if not report.ok:
                raise ProviderError("validation failed: " + "; ".join(report.errors))
            self.store.upsert(symbol, cleaned, source=self.provider.name)
            result.fetched_symbols.append(symbol)


def _record_warnings(result: FeedResult, symbol: str, report: ValidationReport) -> None:
    if report.warnings:
        result.warnings.setdefault(symbol, []).extend(report.warnings)
