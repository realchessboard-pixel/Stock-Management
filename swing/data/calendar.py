"""NSE trading calendar in Asia/Kolkata.

Holidays come from ``config/nse_holidays.csv``. The shipped file is empty
because the official NSE list has not been loaded yet. Asking about a year
with no holiday rows raises ``HolidayCoverageError`` so that the system
cannot silently treat an exchange holiday as a trading day.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Iterable
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
MARKET_OPEN = time(9, 15)
MARKET_CLOSE = time(15, 30)


class HolidayCoverageError(RuntimeError):
    """Raised when no holiday data exists for a year that is being queried."""


@dataclass
class TradingCalendar:
    holidays: set[date] = field(default_factory=set)
    covered_years: set[int] = field(default_factory=set)

    @classmethod
    def from_csv(cls, path: Path) -> "TradingCalendar":
        holidays: set[date] = set()
        years: set[int] = set()
        if path.exists():
            with path.open(newline="", encoding="utf-8") as fh:
                for row in csv.DictReader(fh):
                    raw = (row.get("date") or "").strip()
                    if not raw:
                        continue
                    day = date.fromisoformat(raw)
                    holidays.add(day)
                    years.add(day.year)
        return cls(holidays=holidays, covered_years=years)

    @classmethod
    def with_holidays(cls, holidays: Iterable[date], years: Iterable[int]) -> "TradingCalendar":
        return cls(holidays=set(holidays), covered_years=set(years))

    def require_coverage(self, day: date) -> None:
        if day.year not in self.covered_years:
            raise HolidayCoverageError(
                f"no NSE holiday data for {day.year}; add that year to config/nse_holidays.csv"
            )

    def is_trading_day(self, day: date) -> bool:
        self.require_coverage(day)
        return day.weekday() < 5 and day not in self.holidays

    def previous_trading_day(self, day: date) -> date:
        cursor = day - timedelta(days=1)
        while not self.is_trading_day(cursor):
            cursor -= timedelta(days=1)
        return cursor

    def next_trading_day(self, day: date) -> date:
        cursor = day + timedelta(days=1)
        while not self.is_trading_day(cursor):
            cursor += timedelta(days=1)
        return cursor

    def last_completed_session(self, now: datetime) -> date:
        """Latest trading day whose daily bar is final at ``now`` (IST).

        A daily bar is only final after the 15:30 close, so before that the
        most recent completed session is the previous trading day.
        """
        local = _to_ist(now)
        today = local.date()
        if self.is_trading_day(today) and local.time() >= MARKET_CLOSE:
            return today
        return self.previous_trading_day(today)


def _to_ist(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        raise ValueError("datetime must be timezone-aware")
    return moment.astimezone(IST)
