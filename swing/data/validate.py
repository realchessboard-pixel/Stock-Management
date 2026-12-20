"""Daily-bar quality checks.

Two severities:
- ERROR: the series is rejected for that symbol (duplicate dates, NaN or
  non-positive prices, high < low, close outside the high-low range,
  negative volume, unsorted index).
- WARNING: the series is kept but the issue is recorded (very large
  one-day moves that may be corporate actions or bad prints, and trading
  days missing from the series).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Optional

import pandas as pd

from .calendar import HolidayCoverageError, TradingCalendar

REQUIRED_COLUMNS = ("open", "high", "low", "close", "volume")
LARGE_MOVE_PCT = 25.0


class DataQualityError(ValueError):
    """The series has errors and must not be used."""


@dataclass
class ValidationReport:
    symbol: str
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def validate_daily(
    frame: pd.DataFrame,
    symbol: str,
    calendar: Optional[TradingCalendar] = None,
) -> tuple[pd.DataFrame, ValidationReport]:
    """Return a cleaned copy and a report. Raise nothing; the caller decides.

    The index must be dates (``datetime.date`` or ``pd.Timestamp`` at midnight).
    The returned frame has a ``date`` index of ``datetime.date`` values.
    """
    report = ValidationReport(symbol=symbol)

    missing_cols = [c for c in REQUIRED_COLUMNS if c not in frame.columns]
    if missing_cols:
        report.errors.append(f"missing columns: {missing_cols}")
        return frame.iloc[0:0], report

    df = frame.loc[:, list(REQUIRED_COLUMNS)].copy()
    df.index = pd.Index([_as_date(v) for v in df.index], name="date")

    if df.empty:
        report.errors.append("no rows")
        return df, report

    if df.index.has_duplicates:
        dupes = sorted({str(d) for d in df.index[df.index.duplicated()]})
        report.errors.append(f"duplicate dates: {dupes[:5]}")

    if not df.index.is_monotonic_increasing:
        report.errors.append("dates are not sorted ascending")

    if df[list(REQUIRED_COLUMNS)].isna().any().any():
        bad = df.index[df[list(REQUIRED_COLUMNS)].isna().any(axis=1)]
        report.errors.append(f"NaN values on {len(bad)} rows, first {str(bad[0])}")

    prices = df[["open", "high", "low", "close"]]
    if (prices <= 0).any().any():
        report.errors.append("non-positive prices present")

    if (df["high"] < df["low"]).any():
        report.errors.append("high below low on some rows")

    inside = (df["close"] <= df["high"]) & (df["close"] >= df["low"])
    if not inside.all():
        report.errors.append("close outside high-low range on some rows")

    if (df["volume"] < 0).any():
        report.errors.append("negative volume present")

    if report.errors:
        return df, report

    df = df.sort_index()
    returns_pct = df["close"].pct_change().abs() * 100
    big = returns_pct[returns_pct > LARGE_MOVE_PCT]
    for day, move in big.items():
        report.warnings.append(f"{day} moved {move:.1f}% in one session (check corporate action or bad print)")

    if calendar is not None and len(df) > 1:
        try:
            expected = _expected_sessions(calendar, df.index[0], df.index[-1])
        except HolidayCoverageError as exc:
            report.warnings.append(f"missing-day check skipped: {exc}")
        else:
            missing = sorted(expected - set(df.index))
            if missing:
                report.warnings.append(f"{len(missing)} trading days missing, first {missing[0]}")

    return df, report


def ensure_valid(frame: pd.DataFrame, symbol: str, calendar: Optional[TradingCalendar] = None) -> pd.DataFrame:
    cleaned, report = validate_daily(frame, symbol, calendar)
    if not report.ok:
        raise DataQualityError(f"{symbol}: " + "; ".join(report.errors))
    return cleaned


def _as_date(value) -> date:
    if isinstance(value, pd.Timestamp):
        return value.date()
    if isinstance(value, date):
        return value
    return pd.Timestamp(value).date()


def _expected_sessions(calendar: TradingCalendar, start: date, end: date) -> set[date]:
    sessions: set[date] = set()
    cursor = start
    while cursor <= end:
        if calendar.is_trading_day(cursor):
            sessions.add(cursor)
        cursor += timedelta(days=1)
    return sessions


__all__ = ["validate_daily", "ensure_valid", "ValidationReport", "DataQualityError", "REQUIRED_COLUMNS"]
