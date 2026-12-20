"""The interface every strategy must implement.

A strategy sees only the bars up to and including the decision day. It
returns an intent. The engine decides fills, sizing and stops. A strategy
never sizes, prices, or places an order itself.
"""

from __future__ import annotations

from enum import Enum
from typing import Protocol

import pandas as pd


class Action(str, Enum):
    BUY = "BUY"
    SELL = "SELL"
    HOLD = "HOLD"


class Strategy(Protocol):
    name: str
    warmup: int  # minimum bars before decide() may return anything but HOLD

    def decide(self, symbol: str, bars: pd.DataFrame, holding: bool) -> Action:
        """Called at the close of the last row of ``bars``. Must not look beyond it."""
        ...
