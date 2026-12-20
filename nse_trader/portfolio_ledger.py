"""SQLite persistence and performance accounting.

Everything the system does is written to ``trading_system.db``: scans, signals
and their risk decisions, positions (open and closed), fills, bar cursors for
paper trading, and equity snapshots. Performance is computed from these rows,
so the report is reproducible from the database alone. CSV export is provided
for spreadsheet analysis.
"""

from __future__ import annotations

import csv
import json
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Iterable, Optional, Sequence

from .config import Direction, IST, Product, Timeframe
from .costs import ChargeBreakdown
from .risk_manager import RiskDecision
from .scanner import ScanResult, TradeSignal

SCHEMA = """
CREATE TABLE IF NOT EXISTS scans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    scanned_at TEXT NOT NULL,
    symbol TEXT NOT NULL,
    timeframe TEXT NOT NULL,
    passed INTEGER NOT NULL,
    score REAL NOT NULL,
    rejections TEXT NOT NULL,
    features_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    symbol TEXT NOT NULL,
    direction TEXT NOT NULL,
    product TEXT NOT NULL,
    entry_price REAL NOT NULL,
    stop_loss REAL NOT NULL,
    target_price REAL NOT NULL,
    score REAL NOT NULL,
    reasons TEXT NOT NULL,
    status TEXT NOT NULL,
    quantity INTEGER,
    net_reward_risk REAL,
    decision_blocks TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_id INTEGER,
    symbol TEXT NOT NULL,
    direction TEXT NOT NULL,
    product TEXT NOT NULL,
    mode TEXT NOT NULL,
    quantity INTEGER NOT NULL,
    entry_price REAL NOT NULL,
    stop_loss REAL NOT NULL,
    target_price REAL NOT NULL,
    opened_at TEXT NOT NULL,
    entry_charges REAL NOT NULL,
    status TEXT NOT NULL,
    exit_price REAL,
    exit_at TEXT,
    exit_reason TEXT,
    exit_charges REAL,
    gross_pnl REAL,
    net_pnl REAL
);
CREATE TABLE IF NOT EXISTS fills (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    position_id INTEGER NOT NULL,
    ts TEXT NOT NULL,
    side TEXT NOT NULL,
    quantity INTEGER NOT NULL,
    reference_price REAL NOT NULL,
    fill_price REAL NOT NULL,
    slippage REAL NOT NULL,
    charges REAL NOT NULL,
    mode TEXT NOT NULL,
    note TEXT
);
CREATE TABLE IF NOT EXISTS equity_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    trading_date TEXT NOT NULL,
    cash_available REAL NOT NULL,
    unrealized_net REAL NOT NULL,
    equity REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS bar_cursor (
    symbol TEXT PRIMARY KEY,
    last_bar_ts TEXT NOT NULL
);
"""


@dataclass(frozen=True)
class PositionRecord:
    """A row from the positions table."""

    id: int
    signal_id: Optional[int]
    symbol: str
    direction: Direction
    product: Product
    mode: str
    quantity: int
    entry_price: float
    stop_loss: float
    target_price: float
    opened_at: datetime
    entry_charges: float
    status: str
    exit_price: Optional[float]
    exit_at: Optional[datetime]
    exit_reason: Optional[str]
    exit_charges: Optional[float]
    gross_pnl: Optional[float]
    net_pnl: Optional[float]

    @property
    def total_charges(self) -> float:
        """Entry plus exit charges (exit charges are zero while open)."""
        return round(self.entry_charges + (self.exit_charges or 0.0), 2)


@dataclass(frozen=True)
class PerformanceReport:
    """Net-of-charges performance summary.

    All money values are INR. ``net_pnl`` is after brokerage, STT, exchange,
    SEBI, stamp duty, DP charges and GST.
    """

    starting_capital: float
    ending_equity: float
    closed_trades: int
    open_positions: int
    wins: int
    losses: int
    win_rate_pct: float
    gross_pnl: float
    total_charges: float
    net_pnl: float
    net_return_pct: float
    avg_win: float
    avg_loss: float
    expectancy_per_trade: float
    profit_factor: float
    max_drawdown_inr: float
    max_drawdown_pct: float


def _ts(value: datetime) -> str:
    return value.isoformat()


def _parse_ts(value: Optional[str]) -> Optional[datetime]:
    return datetime.fromisoformat(value) if value else None


class PortfolioLedger:
    """SQLite-backed ledger. Use as a context manager or call :meth:`close`.

    Args:
        path: Database file path (created with parent directories if missing).
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        self._conn.commit()

    def __enter__(self) -> "PortfolioLedger":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        """Commit and close the database connection."""
        self._conn.commit()
        self._conn.close()

    # ----- scans and signals ---------------------------------------------
    def record_scans(self, run_id: str, results: Sequence[ScanResult], timeframe: Timeframe) -> None:
        """Persist every evaluated symbol, passed or rejected, with its features."""
        rows = [
            (
                run_id,
                _ts(datetime.now(IST)),
                r.symbol,
                timeframe.value,
                int(r.passed),
                r.score,
                json.dumps(list(r.rejections)),
                json.dumps({k: _json_num(v) for k, v in r.metrics.items()}),
            )
            for r in results
        ]
        with self._conn:
            self._conn.executemany(
                "INSERT INTO scans (run_id, scanned_at, symbol, timeframe, passed, score, "
                "rejections, features_json) VALUES (?,?,?,?,?,?,?,?)",
                rows,
            )

    def record_signal(
        self,
        run_id: str,
        signal: TradeSignal,
        status: str,
        decision: Optional[RiskDecision] = None,
    ) -> int:
        """Persist a signal together with its risk decision. Returns the signal id."""
        with self._conn:
            cur = self._conn.execute(
                "INSERT INTO signals (run_id, created_at, symbol, direction, product, entry_price, "
                "stop_loss, target_price, score, reasons, status, quantity, net_reward_risk, "
                "decision_blocks) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    run_id,
                    _ts(datetime.now(IST)),
                    signal.symbol,
                    signal.direction.value,
                    signal.product.value,
                    signal.entry_price,
                    signal.stop_loss,
                    signal.target_price,
                    signal.score,
                    json.dumps(list(signal.reasons)),
                    status,
                    decision.quantity if decision else None,
                    decision.net_reward_risk if decision else None,
                    json.dumps(list(decision.blocks) if decision else []),
                ),
            )
        return int(cur.lastrowid)

    def update_signal_status(self, signal_id: int, status: str) -> None:
        """Change the status of an already-recorded signal (e.g. APPROVED to GAP_THROUGH_STOP)."""
        with self._conn:
            self._conn.execute("UPDATE signals SET status = ? WHERE id = ?", (status, signal_id))

    def recent_signals(self, limit: int = 20) -> list[sqlite3.Row]:
        """Most recent signals, newest first."""
        return self._conn.execute(
            "SELECT * FROM signals ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()

    # ----- positions and fills -------------------------------------------
    def open_position(
        self,
        signal: TradeSignal,
        quantity: int,
        fill_price: float,
        stop_loss: float,
        target_price: float,
        opened_at: datetime,
        entry_charges: ChargeBreakdown,
        mode: str,
        signal_id: Optional[int] = None,
    ) -> int:
        """Insert an open position. Returns the position id."""
        with self._conn:
            cur = self._conn.execute(
                "INSERT INTO positions (signal_id, symbol, direction, product, mode, quantity, "
                "entry_price, stop_loss, target_price, opened_at, entry_charges, status) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    signal_id,
                    signal.symbol,
                    signal.direction.value,
                    signal.product.value,
                    mode,
                    quantity,
                    fill_price,
                    stop_loss,
                    target_price,
                    _ts(opened_at),
                    entry_charges.total,
                    "OPEN",
                ),
            )
        return int(cur.lastrowid)

    def close_position(
        self,
        position_id: int,
        exit_price: float,
        exit_at: datetime,
        reason: str,
        exit_charges: ChargeBreakdown,
        gross_pnl: float,
        net_pnl: float,
    ) -> None:
        """Mark a position closed and store its P&L."""
        with self._conn:
            self._conn.execute(
                "UPDATE positions SET status='CLOSED', exit_price=?, exit_at=?, exit_reason=?, "
                "exit_charges=?, gross_pnl=?, net_pnl=? WHERE id=?",
                (
                    exit_price,
                    _ts(exit_at),
                    reason,
                    exit_charges.total,
                    gross_pnl,
                    net_pnl,
                    position_id,
                ),
            )

    def record_fill(
        self,
        position_id: int,
        ts: datetime,
        side: str,
        quantity: int,
        reference_price: float,
        fill_price: float,
        slippage: float,
        charges: ChargeBreakdown,
        mode: str,
        note: str = "",
    ) -> None:
        """Append an execution record (entry or exit) to the fills audit trail."""
        with self._conn:
            self._conn.execute(
                "INSERT INTO fills (position_id, ts, side, quantity, reference_price, fill_price, "
                "slippage, charges, mode, note) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    position_id,
                    _ts(ts),
                    side,
                    quantity,
                    reference_price,
                    fill_price,
                    slippage,
                    charges.total,
                    mode,
                    note,
                ),
            )

    def _positions(self, where: str, params: Iterable[object] = ()) -> list[PositionRecord]:
        rows = self._conn.execute(
            f"SELECT * FROM positions WHERE {where} ORDER BY id", tuple(params)
        ).fetchall()
        return [_row_to_position(r) for r in rows]

    def open_positions(self) -> list[PositionRecord]:
        """All positions currently open."""
        return self._positions("status = 'OPEN'")

    def closed_positions(self) -> list[PositionRecord]:
        """All closed positions, in the order they were opened."""
        return self._positions("status = 'CLOSED'")

    def last_loss_exit(self) -> dict[str, datetime]:
        """Latest exit time per symbol for trades that closed at a net loss."""
        rows = self._conn.execute(
            "SELECT symbol, MAX(exit_at) AS last_exit FROM positions "
            "WHERE status='CLOSED' AND net_pnl < 0 GROUP BY symbol"
        ).fetchall()
        return {r["symbol"]: datetime.fromisoformat(r["last_exit"]) for r in rows}

    # ----- bar cursors (paper trading idempotency) -----------------------
    def bar_cursor(self, symbol: str) -> Optional[datetime]:
        """Timestamp of the last bar already processed for a symbol."""
        row = self._conn.execute(
            "SELECT last_bar_ts FROM bar_cursor WHERE symbol = ?", (symbol,)
        ).fetchone()
        return _parse_ts(row["last_bar_ts"]) if row else None

    def set_bar_cursor(self, symbol: str, ts: datetime) -> None:
        """Record the last processed bar for a symbol."""
        with self._conn:
            self._conn.execute(
                "INSERT INTO bar_cursor (symbol, last_bar_ts) VALUES (?, ?) "
                "ON CONFLICT(symbol) DO UPDATE SET last_bar_ts = excluded.last_bar_ts",
                (symbol, _ts(ts)),
            )

    # ----- equity --------------------------------------------------------
    def snapshot_equity(
        self,
        ts: datetime,
        cash_available: float,
        unrealized_net: float,
        equity: float,
    ) -> None:
        """Store an equity point. The trading date is derived from ``ts`` in IST."""
        with self._conn:
            self._conn.execute(
                "INSERT INTO equity_snapshots (ts, trading_date, cash_available, unrealized_net, equity) "
                "VALUES (?,?,?,?,?)",
                (_ts(ts), ts.astimezone(IST).date().isoformat(), cash_available, unrealized_net, equity),
            )

    def equity_curve(self) -> list[tuple[datetime, float]]:
        """All equity snapshots in time order."""
        rows = self._conn.execute(
            "SELECT ts, equity FROM equity_snapshots ORDER BY ts, id"
        ).fetchall()
        return [(datetime.fromisoformat(r["ts"]), float(r["equity"])) for r in rows]

    def day_start_equity(self, trading_day: date) -> Optional[float]:
        """Equity of the first snapshot recorded on ``trading_day``, if any."""
        row = self._conn.execute(
            "SELECT equity FROM equity_snapshots WHERE trading_date = ? ORDER BY ts, id LIMIT 1",
            (trading_day.isoformat(),),
        ).fetchone()
        return float(row["equity"]) if row else None

    # ----- reporting -----------------------------------------------------
    def performance(self, starting_capital: float) -> PerformanceReport:
        """Compute net-of-charges performance from closed trades and the equity curve."""
        closed = self.closed_positions()
        open_count = len(self.open_positions())
        nets = [p.net_pnl or 0.0 for p in closed]
        grosses = [p.gross_pnl or 0.0 for p in closed]
        wins = [n for n in nets if n > 0]
        losses = [n for n in nets if n <= 0]
        gross_win_sum = sum(wins)
        gross_loss_sum = -sum(losses)

        win_rate = len(wins) / len(nets) if nets else 0.0
        avg_win = gross_win_sum / len(wins) if wins else 0.0
        avg_loss = gross_loss_sum / len(losses) if losses else 0.0
        expectancy = win_rate * avg_win - (1.0 - win_rate) * avg_loss if nets else 0.0
        profit_factor = gross_win_sum / gross_loss_sum if gross_loss_sum > 0 else float("inf") if gross_win_sum > 0 else 0.0

        curve = self.equity_curve()
        if curve:
            values = [v for _, v in curve]
        else:
            running = starting_capital
            values = [running]
            for n in nets:
                running += n
                values.append(running)
        max_dd_inr, max_dd_pct = _max_drawdown(values)

        realized_net = sum(nets)
        ending_equity = curve[-1][1] if curve else starting_capital + realized_net

        return PerformanceReport(
            starting_capital=round(starting_capital, 2),
            ending_equity=round(ending_equity, 2),
            closed_trades=len(nets),
            open_positions=open_count,
            wins=len(wins),
            losses=len(losses),
            win_rate_pct=round(win_rate * 100.0, 2),
            gross_pnl=round(sum(grosses), 2),
            total_charges=round(sum(p.total_charges for p in closed), 2),
            net_pnl=round(realized_net, 2),
            net_return_pct=round(realized_net / starting_capital * 100.0, 2) if starting_capital else 0.0,
            avg_win=round(avg_win, 2),
            avg_loss=round(avg_loss, 2),
            expectancy_per_trade=round(expectancy, 2),
            profit_factor=round(profit_factor, 2) if profit_factor != float("inf") else float("inf"),
            max_drawdown_inr=round(max_dd_inr, 2),
            max_drawdown_pct=round(max_dd_pct, 2),
        )

    def export_csv(self, out_dir: Path) -> list[Path]:
        """Write every table to ``out_dir`` as CSV. Returns the files written."""
        out_dir.mkdir(parents=True, exist_ok=True)
        written: list[Path] = []
        for table in ("scans", "signals", "positions", "fills", "equity_snapshots", "bar_cursor"):
            cursor = self._conn.execute(f"SELECT * FROM {table} ORDER BY rowid")
            columns = [c[0] for c in cursor.description]
            path = out_dir / f"{table}.csv"
            with path.open("w", newline="", encoding="utf-8") as fh:
                writer = csv.writer(fh)
                writer.writerow(columns)
                writer.writerows(tuple(r) for r in cursor.fetchall())
            written.append(path)
        return written


def _row_to_position(row: sqlite3.Row) -> PositionRecord:
    return PositionRecord(
        id=int(row["id"]),
        signal_id=row["signal_id"],
        symbol=row["symbol"],
        direction=Direction(row["direction"]),
        product=Product(row["product"]),
        mode=row["mode"],
        quantity=int(row["quantity"]),
        entry_price=float(row["entry_price"]),
        stop_loss=float(row["stop_loss"]),
        target_price=float(row["target_price"]),
        opened_at=datetime.fromisoformat(row["opened_at"]),
        entry_charges=float(row["entry_charges"]),
        status=row["status"],
        exit_price=row["exit_price"],
        exit_at=_parse_ts(row["exit_at"]),
        exit_reason=row["exit_reason"],
        exit_charges=row["exit_charges"],
        gross_pnl=row["gross_pnl"],
        net_pnl=row["net_pnl"],
    )


def _max_drawdown(values: Sequence[float]) -> tuple[float, float]:
    """Largest peak-to-trough fall in an equity series, as (INR, percent of peak)."""
    peak = values[0] if values else 0.0
    max_dd_inr = 0.0
    max_dd_pct = 0.0
    for v in values:
        peak = max(peak, v)
        dd = peak - v
        if dd > max_dd_inr:
            max_dd_inr = dd
            max_dd_pct = dd / peak * 100.0 if peak > 0 else 0.0
    return max_dd_inr, max_dd_pct


def _json_num(value: float) -> Optional[float]:
    """Make a float JSON-safe: NaN and infinity become null."""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if f == f and f not in (float("inf"), float("-inf")) else None
