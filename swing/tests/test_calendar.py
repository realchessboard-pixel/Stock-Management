from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from swing.data.calendar import HolidayCoverageError, TradingCalendar

IST = ZoneInfo("Asia/Kolkata")


def test_weekend_is_not_a_trading_day(calendar):
    assert not calendar.is_trading_day(date(2024, 1, 6))  # Saturday
    assert not calendar.is_trading_day(date(2024, 1, 7))  # Sunday


def test_listed_holiday_is_not_a_trading_day(calendar):
    assert not calendar.is_trading_day(date(2024, 1, 26))


def test_ordinary_weekday_is_a_trading_day(calendar):
    assert calendar.is_trading_day(date(2024, 1, 25))


def test_previous_and_next_skip_weekend_and_holiday(calendar):
    # Mon 29 Jan: back over Sun 28, Sat 27, holiday Fri 26 -> Thu 25.
    assert calendar.previous_trading_day(date(2024, 1, 29)) == date(2024, 1, 25)
    assert calendar.next_trading_day(date(2024, 1, 25)) == date(2024, 1, 29)


def test_missing_year_fails_closed():
    cal = TradingCalendar.with_holidays([], years=[2024])
    with pytest.raises(HolidayCoverageError):
        cal.is_trading_day(date(2030, 6, 3))


def test_last_completed_session_before_close_is_previous_day(calendar):
    # Thursday 25 Jan 2024 at 14:00 IST: today's bar is not final yet.
    now = datetime(2024, 1, 25, 14, 0, tzinfo=IST)
    assert calendar.last_completed_session(now) == date(2024, 1, 24)


def test_last_completed_session_after_close_is_today(calendar):
    now = datetime(2024, 1, 25, 15, 45, tzinfo=IST)
    assert calendar.last_completed_session(now) == date(2024, 1, 25)


def test_last_completed_session_uses_ist_not_utc(calendar):
    # 10:00 UTC on 25 Jan is 15:30 IST: exactly the close, so today is final.
    now = datetime(2024, 1, 25, 10, 0, tzinfo=ZoneInfo("UTC"))
    assert calendar.last_completed_session(now) == date(2024, 1, 25)


def test_last_completed_session_on_saturday_is_friday(calendar):
    now = datetime(2024, 1, 6, 12, 0, tzinfo=IST)
    assert calendar.last_completed_session(now) == date(2024, 1, 5)


def test_naive_datetime_is_rejected(calendar):
    with pytest.raises(ValueError):
        calendar.last_completed_session(datetime(2024, 1, 25, 16, 0))


def test_from_csv_reads_holidays(tmp_path):
    path = tmp_path / "h.csv"
    path.write_text("date,name,source\n2025-08-15,Independence Day,test\n", encoding="utf-8")
    cal = TradingCalendar.from_csv(path)
    assert not cal.is_trading_day(date(2025, 8, 15))
    assert 2025 in cal.covered_years


def test_from_csv_missing_file_has_no_coverage(tmp_path):
    cal = TradingCalendar.from_csv(tmp_path / "absent.csv")
    with pytest.raises(HolidayCoverageError):
        cal.is_trading_day(date(2025, 1, 2))
