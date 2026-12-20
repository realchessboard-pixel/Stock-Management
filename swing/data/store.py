"""SQLite cache of validated daily bars.

Every row records where it came from and when it was stored, so a later
backtest can be traced back to the exact fetch.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Optional

import pandas as pd

SCHEMA = """
CREATE TABLE IF NOT EXISTS daily_bars (
    symbol     TEXT NOT NULL,
    bar_date   TEXT NOT NULL,
    open       REAL NOT NULL,
    high       REAL NOT NULL,
    low        REAL NOT NULL,
    close      REAL NOT NULL,
    volume     REAL NOT NULL,
    source     TEXT NOT NULL,
    stored_at  TEXT NOT NULL,
    PRIMARY KEY (symbol, bar_date)
);
"""


class BarStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as conn:
            conn.executescript(SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path)

    def upsert(self, symbol: str, frame: pd.DataFrame, source: str) -> int:
        """Insert or replace rows. ``frame`` must already be validated."""
        if frame.empty:
            return 0
        stored_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        rows = [
            (
                symbol,
                day.isoformat(),
                float(r["open"]),
                float(r["high"]),
                float(r["low"]),
                float(r["close"]),
                float(r["volume"]),
                source,
                stored_at,
            )
            for day, r in frame.iterrows()
        ]
        with closing(self._connect()) as conn, conn:
            conn.executemany(
                "INSERT OR REPLACE INTO daily_bars VALUES (?,?,?,?,?,?,?,?,?)",
                rows,
            )
        return len(rows)

    def load(self, symbol: str, start: Optional[date] = None, end: Optional[date] = None) -> pd.DataFrame:
        query = "SELECT bar_date, open, high, low, close, volume FROM daily_bars WHERE symbol = ?"
        params: list = [symbol]
        if start is not None:
            query += " AND bar_date >= ?"
            params.append(start.isoformat())
        if end is not None:
            query += " AND bar_date <= ?"
            params.append(end.isoformat())
        query += " ORDER BY bar_date"
        with closing(self._connect()) as conn:
            frame = pd.read_sql_query(query, conn, params=params)
        if frame.empty:
            return pd.DataFrame(columns=["open", "high", "low", "close", "volume"], index=pd.Index([], name="date"))
        frame["date"] = [date.fromisoformat(v) for v in frame.pop("bar_date")]
        return frame.set_index("date")

    def last_date(self, symbol: str) -> Optional[date]:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT MAX(bar_date) FROM daily_bars WHERE symbol = ?", (symbol,)
            ).fetchone()
        return date.fromisoformat(row[0]) if row and row[0] else None

    def first_date(self, symbol: str) -> Optional[date]:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT MIN(bar_date) FROM daily_bars WHERE symbol = ?", (symbol,)
            ).fetchone()
        return date.fromisoformat(row[0]) if row and row[0] else None
