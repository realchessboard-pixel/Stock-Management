from datetime import date

import pandas as pd
import pytest

from swing.data.validate import DataQualityError, ensure_valid, validate_daily

from .conftest import make_bars


def test_clean_series_passes(calendar):
    frame = make_bars(date(2024, 1, 22), date(2024, 1, 26))
    cleaned, report = validate_daily(frame, "AAA", calendar)
    assert report.ok
    assert len(cleaned) == len(frame)


def test_duplicate_dates_are_an_error():
    frame = make_bars(date(2024, 1, 22), date(2024, 1, 24))
    frame = pd.concat([frame, frame.iloc[[0]]])
    _, report = validate_daily(frame, "AAA")
    assert not report.ok
    assert any("duplicate" in e for e in report.errors)


def test_nan_is_an_error():
    frame = make_bars(date(2024, 1, 22), date(2024, 1, 24))
    frame.iloc[1, frame.columns.get_loc("close")] = float("nan")
    _, report = validate_daily(frame, "AAA")
    assert any("NaN" in e for e in report.errors)


def test_non_positive_price_is_an_error():
    frame = make_bars(date(2024, 1, 22), date(2024, 1, 24))
    frame.iloc[0, frame.columns.get_loc("low")] = 0.0
    _, report = validate_daily(frame, "AAA")
    assert any("non-positive" in e for e in report.errors)


def test_high_below_low_is_an_error():
    frame = make_bars(date(2024, 1, 22), date(2024, 1, 24))
    frame.iloc[1, frame.columns.get_loc("high")] = frame.iloc[1]["low"] - 1
    _, report = validate_daily(frame, "AAA")
    assert any("high below low" in e for e in report.errors)


def test_close_outside_range_is_an_error():
    frame = make_bars(date(2024, 1, 22), date(2024, 1, 24))
    frame.iloc[1, frame.columns.get_loc("close")] = frame.iloc[1]["high"] + 10
    _, report = validate_daily(frame, "AAA")
    assert any("close outside" in e for e in report.errors)


def test_negative_volume_is_an_error():
    frame = make_bars(date(2024, 1, 22), date(2024, 1, 24))
    frame.iloc[0, frame.columns.get_loc("volume")] = -1
    _, report = validate_daily(frame, "AAA")
    assert any("negative volume" in e for e in report.errors)


def test_unsorted_dates_are_an_error():
    frame = make_bars(date(2024, 1, 22), date(2024, 1, 24)).iloc[::-1]
    _, report = validate_daily(frame, "AAA")
    assert any("not sorted" in e for e in report.errors)


def test_missing_column_is_an_error():
    frame = make_bars(date(2024, 1, 22), date(2024, 1, 24)).drop(columns=["volume"])
    _, report = validate_daily(frame, "AAA")
    assert any("missing columns" in e for e in report.errors)


def test_large_move_is_a_warning_not_an_error():
    frame = make_bars(date(2024, 1, 22), date(2024, 1, 24))
    frame.iloc[1, frame.columns.get_loc("close")] = frame.iloc[0]["close"] * 1.5
    frame.iloc[1, frame.columns.get_loc("high")] = frame.iloc[1]["close"] * 1.01
    cleaned, report = validate_daily(frame, "AAA")
    assert report.ok
    assert any("moved" in w for w in report.warnings)
    assert len(cleaned) == len(frame)


def test_missing_trading_day_is_a_warning(calendar):
    frame = make_bars(date(2024, 1, 22), date(2024, 1, 26)).drop(pd.Timestamp("2024-01-24").date())
    _, report = validate_daily(frame, "AAA", calendar)
    assert report.ok
    assert any("missing" in w for w in report.warnings)


def test_ensure_valid_raises_on_error():
    frame = make_bars(date(2024, 1, 22), date(2024, 1, 24))
    frame.iloc[0, frame.columns.get_loc("volume")] = -5
    with pytest.raises(DataQualityError):
        ensure_valid(frame, "AAA")


def test_empty_frame_is_an_error():
    empty = make_bars(date(2024, 1, 22), date(2024, 1, 24)).iloc[0:0]
    _, report = validate_daily(empty, "AAA")
    assert not report.ok
