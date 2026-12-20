"""Symbol universe loaded from ``config/nifty50_universe.csv``.

Each row has a ``verified`` column. The shipped file is marked ``false``
because the list has not yet been checked against NSE's official index
file. ``load_universe`` returns the warning text so the caller can show it.

This is a *current-constituents* list. Backtests run on it have survivorship
bias: stocks that were removed from the index are not included.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path

SURVIVORSHIP_WARNING = (
    "Universe is the current constituent list only. Backtests on it exclude "
    "past index members that were removed, which overstates results."
)


class UniverseError(ValueError):
    pass


@dataclass(frozen=True)
class Instrument:
    symbol: str
    yahoo_ticker: str
    verified: bool
    note: str


@dataclass(frozen=True)
class Universe:
    instruments: tuple[Instrument, ...]
    warnings: tuple[str, ...]

    @property
    def symbols(self) -> tuple[str, ...]:
        return tuple(i.symbol for i in self.instruments)

    def yahoo_ticker(self, symbol: str) -> str:
        for inst in self.instruments:
            if inst.symbol == symbol:
                return inst.yahoo_ticker
        raise KeyError(symbol)


def load_universe(path: Path) -> Universe:
    if not path.exists():
        raise UniverseError(f"universe file not found: {path}")

    instruments: list[Instrument] = []
    seen: set[str] = set()
    with path.open(newline="", encoding="utf-8") as fh:
        for line_no, row in enumerate(csv.DictReader(fh), start=2):
            symbol = (row.get("symbol") or "").strip().upper()
            ticker = (row.get("yahoo_ticker") or "").strip()
            if not symbol or not ticker:
                raise UniverseError(f"{path.name} line {line_no}: symbol and yahoo_ticker are required")
            if symbol in seen:
                raise UniverseError(f"{path.name} line {line_no}: duplicate symbol {symbol}")
            if not ticker.endswith(".NS"):
                raise UniverseError(f"{path.name} line {line_no}: NSE tickers must end in .NS")
            seen.add(symbol)
            verified = (row.get("verified") or "").strip().lower() == "true"
            instruments.append(
                Instrument(symbol=symbol, yahoo_ticker=ticker, verified=verified, note=(row.get("note") or "").strip())
            )

    if not instruments:
        raise UniverseError(f"{path.name} contains no instruments")

    warnings = [SURVIVORSHIP_WARNING]
    unverified = [i.symbol for i in instruments if not i.verified]
    if unverified:
        warnings.append(
            f"{len(unverified)} of {len(instruments)} symbols are not verified against NSE's index file"
        )
    return Universe(instruments=tuple(instruments), warnings=tuple(warnings))
