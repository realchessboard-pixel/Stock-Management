"""Point-in-time helpers that keep backtests free of lookahead.

Rule: a decision made at the close of day ``D`` may use bars dated ``<= D``
only. An order decided on ``D`` fills at the open of the next trading day,
which is the first bar dated ``> D``.
"""

from __future__ import annotations

from datetime import date

import pandas as pd


class LookaheadError(RuntimeError):
    """Raised when code asks for bars that would not yet be known."""


def bars_as_of(frame: pd.DataFrame, decision_day: date) -> pd.DataFrame:
    """Bars known at the close of ``decision_day`` (inclusive)."""
    return frame.loc[[d for d in frame.index if d <= decision_day]]


def next_open(frame: pd.DataFrame, decision_day: date) -> tuple[date, float]:
    """Date and open price of the first bar after ``decision_day``.

    Raises ``LookaheadError`` if that bar is not in the frame, because the
    fill price is not known yet.
    """
    later = [d for d in frame.index if d > decision_day]
    if not later:
        raise LookaheadError(f"no bar after {decision_day} is available yet")
    day = min(later)
    return day, float(frame.loc[day, "open"])
