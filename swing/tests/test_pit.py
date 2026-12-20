from datetime import date

import pytest

from swing.data.pit import LookaheadError, bars_as_of, next_open

from .conftest import make_bars


def test_bars_as_of_excludes_future_rows():
    frame = make_bars(date(2024, 1, 22), date(2024, 1, 31))
    known = bars_as_of(frame, date(2024, 1, 25))
    assert known.index.max() == date(2024, 1, 25)
    assert all(d <= date(2024, 1, 25) for d in known.index)


def test_features_do_not_change_when_future_bars_are_added():
    """A simple trailing average at day D must match whether or not later bars exist."""
    full = make_bars(date(2024, 1, 22), date(2024, 2, 9))
    decision = date(2024, 1, 31)

    def sma20(frame):
        known = bars_as_of(frame, decision)
        return known["close"].tail(20).mean()

    truncated = full.loc[[d for d in full.index if d <= decision]]
    assert sma20(full) == pytest.approx(sma20(truncated))


def test_next_open_is_the_following_bar_not_the_same_day():
    frame = make_bars(date(2024, 1, 22), date(2024, 1, 31))
    day, price = next_open(frame, date(2024, 1, 25))
    assert day == date(2024, 1, 26)
    assert price == pytest.approx(float(frame.loc[date(2024, 1, 26), "open"]))


def test_next_open_raises_when_no_later_bar_exists():
    frame = make_bars(date(2024, 1, 22), date(2024, 1, 31))
    with pytest.raises(LookaheadError):
        next_open(frame, date(2024, 1, 31))
