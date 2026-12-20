from datetime import date
from pathlib import Path

from swing.data.calendar import TradingCalendar
from swing.data.validate import validate_daily

from .conftest import make_bars


def test_missing_holiday_coverage_is_a_warning_not_a_crash():
    frame = make_bars(date(2024, 1, 22), date(2024, 1, 26))
    empty_calendar = TradingCalendar.from_csv(Path("/nonexistent/holidays.csv"))
    cleaned, report = validate_daily(frame, "AAA", empty_calendar)
    assert report.ok
    assert len(cleaned) == len(frame)
    assert any("missing-day check skipped" in w for w in report.warnings)
