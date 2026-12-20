"""Trading engine: one step per timestamp, shared by scan, paper and replay.

The per-bar sequence is identical for every mode, which keeps the replay
honest about what the live system would have done:

1. Fill pending entries from the previous bar's signals at this bar's open
   (replay mode), or at the close (live paper mode, ``fill_mode="immediate"``).
   Every fill is re-checked against the risk manager.
2. Check open positions against this bar's range: stop, then target.
3. Flatten intraday positions at the square-off time, or when the kill switch fires.
4. Scan every symbol that has no position, rank passing setups by score and
   route the best ones through the risk manager.
5. Record cursors, a point on the equity curve and all decisions.

Clock: intraday bars are stamped at their start time, which is used directly.
Daily bars are stamped at midnight, so the engine uses the session open as the
decision clock for them. Entries and exits on a daily bar therefore pass the
market-hours gate, and the ledger shows them on the trading day they belong to.

Replay runs this step across the whole history. Live paper runs it over the
bars that appeared since the last cycle, using the ledger's bar cursor, so a
bar is never processed twice.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Literal, Mapping, Optional, Sequence

import pandas as pd

from .config import IST, Instrument, Product, Settings, Timeframe
from .data_feed import DataFeedError, MarketDataProvider
from .execution import ExitEvent, PaperBroker
from .indicators import daily_from_intraday
from .portfolio_ledger import PortfolioLedger
from .risk_manager import AccountState, RiskManager
from .scanner import ScanResult, TradeSignal, compute_feature_frame, evaluate_bar, rank_results

logger = logging.getLogger(__name__)

FillMode = Literal["next_open", "immediate"]


@dataclass(frozen=True)
class SymbolSeries:
    """Pre-computed bars and features for one symbol."""

    instrument: Instrument
    bars: pd.DataFrame
    daily: pd.DataFrame
    features: pd.DataFrame


@dataclass
class StepResult:
    """Summary of one engine step, for logging and tests."""

    timestamp: datetime
    entries: list[int] = field(default_factory=list)
    exits: list[ExitEvent] = field(default_factory=list)
    rejected: int = 0
    equity: float = 0.0
    kill_switch: bool = False


@dataclass
class _Pending:
    """A signal waiting for its fill bar (replay's next-open convention)."""

    signal: TradeSignal


class TradingEngine:
    """Runs the per-bar trading loop against a ledger and paper broker.

    Args:
        settings: Resolved settings.
        ledger: Persistence layer.
        broker: Paper broker.
        risk: Risk manager.
        timeframe: Signal timeframe.
        product: Intraday or delivery.
        allow_short: Whether short setups may be traded (intraday only).
        fill_mode: ``"next_open"`` for replay, ``"immediate"`` for live paper.
        run_id: Identifier stored on every row written during the run.
        persist_scans: Write every per-symbol scan result. Off for long replays.
    """

    def __init__(
        self,
        settings: Settings,
        ledger: PortfolioLedger,
        broker: PaperBroker,
        risk: RiskManager,
        *,
        timeframe: Timeframe,
        product: Product,
        allow_short: bool,
        fill_mode: FillMode,
        run_id: Optional[str] = None,
        persist_scans: bool = False,
    ) -> None:
        self.settings = settings
        self.ledger = ledger
        self.broker = broker
        self.risk = risk
        self.timeframe = timeframe
        self.product = product
        self.allow_short = allow_short
        self.fill_mode: FillMode = fill_mode
        self.run_id = run_id or uuid.uuid4().hex[:12]
        self.persist_scans = persist_scans
        self._pending: dict[str, _Pending] = {}
        self._day_start: dict[date, float] = {}
        self._marks: dict[str, float] = {}

    # ----- clock ---------------------------------------------------------
    def decision_clock(self, ts: datetime) -> datetime:
        """Time used for risk gates and for stamping fills, exits and snapshots."""
        local = ts.astimezone(IST)
        if self.timeframe is Timeframe.DAILY:
            return datetime.combine(local.date(), self.settings.session.open_time, tzinfo=IST)
        return local

    # ----- helpers -------------------------------------------------------
    def _ensure_day_start(self, ts: datetime) -> float:
        day = ts.astimezone(IST).date()
        if day not in self._day_start:
            self._day_start[day] = self.broker.valuation(self._marks).equity
        return self._day_start[day]

    def _account(self, clock: datetime, day_start: float) -> AccountState:
        return self.broker.account_state(clock, day_start, self._marks, self.ledger.last_loss_exit())

    def _try_enter(
        self,
        signal: TradeSignal,
        reference_price: float,
        clock: datetime,
        day_start: float,
        result: StepResult,
    ) -> None:
        """Re-run risk checks at fill time, then fill and record the decision."""
        decision = self.risk.evaluate(signal, self._account(clock, day_start))
        if not decision.approved:
            self.ledger.record_signal(self.run_id, signal, "REJECTED", decision)
            result.rejected += 1
            logger.info("REJECTED %s %s: %s", signal.direction.value, signal.symbol, "; ".join(decision.blocks))
            return
        signal_id = self.ledger.record_signal(self.run_id, signal, "APPROVED", decision)
        position_id = self.broker.open_position(
            signal, decision.quantity, reference_price, clock, signal_id=signal_id
        )
        if position_id is not None:
            result.entries.append(position_id)
        else:
            self.ledger.update_signal_status(signal_id, "GAP_THROUGH_STOP")

    # ----- core step -----------------------------------------------------
    def step(self, ts: datetime, rows: Mapping[str, pd.Series]) -> StepResult:
        """Advance the engine by one bar timestamp.

        Args:
            ts: Bar timestamp (timezone-aware IST). Used as the cursor key.
            rows: Symbol -> feature row for every symbol with a bar at ``ts``.
                Each row must include open, high, low, close and the features.

        Returns:
            StepResult describing entries, exits, rejections and the equity after the step.
        """
        result = StepResult(timestamp=ts)
        clock = self.decision_clock(ts)
        day_start = self._ensure_day_start(ts)
        for symbol, row in rows.items():
            self._marks[symbol] = float(row["close"])
        local_time = ts.astimezone(IST).time()

        # 1. fills from pending signals at this bar's open
        if self.fill_mode == "next_open":
            for symbol in list(self._pending):
                if symbol in rows:
                    pending = self._pending.pop(symbol)
                    self._try_enter(pending.signal, float(rows[symbol]["open"]), clock, day_start, result)

        # 2. stops and targets on open positions
        for pos in self.ledger.open_positions():
            if pos.symbol not in rows:
                continue
            row = rows[pos.symbol]
            event = self.broker.process_bar(
                pos, float(row["open"]), float(row["high"]), float(row["low"]), clock
            )
            if event is not None:
                result.exits.append(event)

        # 3. intraday square-off and daily kill switch
        if self.product is Product.INTRADAY and local_time >= self.settings.session.intraday_squareoff:
            result.exits.extend(self.broker.square_off_intraday(self._marks, clock))
        if self.risk.kill_switch_engaged(self._account(clock, day_start)):
            result.kill_switch = True
            if self.product is Product.INTRADAY:
                result.exits.extend(self.broker.kill_switch_flatten(self._marks, clock))

        # 4. scan, rank and route candidates
        valuation = self.broker.valuation(self._marks)
        results: list[ScanResult] = []
        for symbol, row in rows.items():
            if symbol in valuation.open_symbols or symbol in self._pending:
                continue
            results.append(
                evaluate_bar(
                    symbol, row, self.timeframe, self.settings.strategy, self.settings.risk,
                    self.product, self.allow_short, ts,
                )
            )
        if self.persist_scans:
            self.ledger.record_scans(self.run_id, results, self.timeframe)

        if not result.kill_switch:
            slots = self.settings.risk.max_open_positions - valuation.open_count - len(self._pending)
            for cand in rank_results(results, max_signals=max(slots, 0)):
                signal = cand.signal
                assert signal is not None
                if self.fill_mode == "immediate":
                    self._try_enter(signal, signal.entry_price, clock, day_start, result)
                else:
                    self._pending[signal.symbol] = _Pending(signal)

        # 5. cursors and equity point
        for symbol in rows:
            self.ledger.set_bar_cursor(symbol, ts)
        valuation = self.broker.valuation(self._marks)
        self.ledger.snapshot_equity(
            clock,
            cash_available=round(valuation.equity - valuation.committed_notional, 2),
            unrealized_net=valuation.unrealized_net,
            equity=valuation.equity,
        )
        result.equity = valuation.equity
        return result

    def flush_pending(self) -> int:
        """Discard unfilled signals at the end of a run. Returns how many were dropped."""
        dropped = len(self._pending)
        self._pending.clear()
        return dropped


# ----------------------------------------------------------------------------
# Data loading and workflows
# ----------------------------------------------------------------------------
def daily_context(bars: pd.DataFrame, timeframe: Timeframe, daily: Optional[pd.DataFrame]) -> pd.DataFrame:
    """Daily bars used for the liquidity average, derived from intraday bars when needed."""
    if timeframe is Timeframe.DAILY:
        return bars
    if daily is not None and not daily.empty:
        return daily
    return daily_from_intraday(bars)


def load_series(
    provider: MarketDataProvider,
    instruments: Sequence[Instrument],
    timeframe: Timeframe,
    settings: Settings,
) -> list[SymbolSeries]:
    """Fetch bars for each instrument and compute features once.

    Instruments whose data cannot be fetched or is empty are skipped with a warning.
    """
    series: list[SymbolSeries] = []
    for inst in instruments:
        try:
            bars = provider.fetch(inst, timeframe)
            daily = provider.fetch(inst, Timeframe.DAILY) if timeframe is Timeframe.INTRADAY_5M else bars
        except DataFeedError as exc:
            logger.warning("skipping %s: %s", inst.symbol, exc)
            continue
        if bars.empty:
            logger.info("skipping %s: no bars available", inst.symbol)
            continue
        daily_ctx = daily_context(bars, timeframe, daily)
        features = compute_feature_frame(bars, daily_ctx, timeframe, settings.strategy)
        series.append(SymbolSeries(inst, bars, daily_ctx, features))
    return series


def latest_scan(
    series: Sequence[SymbolSeries], timeframe: Timeframe, product: Product, allow_short: bool, settings: Settings
) -> list[ScanResult]:
    """Evaluate the most recent bar of every series (scan-only mode)."""
    out: list[ScanResult] = []
    for s in series:
        if s.features.empty:
            continue
        ts = s.features.index[-1].to_pydatetime()
        out.append(
            evaluate_bar(
                s.instrument.symbol, s.features.iloc[-1], timeframe, settings.strategy,
                settings.risk, product, allow_short, ts,
            )
        )
    return out


def _rows_by_timestamp(
    series: Sequence[SymbolSeries], start: Optional[datetime], end: Optional[datetime]
) -> dict[datetime, dict[str, pd.Series]]:
    grouped: dict[datetime, dict[str, pd.Series]] = {}
    for s in series:
        for ts, row in s.features.iterrows():
            if start is not None and ts < start:
                continue
            if end is not None and ts > end:
                continue
            grouped.setdefault(ts.to_pydatetime(), {})[s.instrument.symbol] = row
    return grouped


def run_replay(
    engine: TradingEngine,
    series: Sequence[SymbolSeries],
    start: Optional[datetime] = None,
    end: Optional[datetime] = None,
) -> list[StepResult]:
    """Run the engine across the full history of the supplied series in time order.

    Every decision at bar ``t`` uses features computed only from bars up to and
    including ``t``, so the replay cannot see the future.
    """
    grouped = _rows_by_timestamp(series, start, end)
    steps = [engine.step(ts, grouped[ts]) for ts in sorted(grouped)]
    engine.flush_pending()
    return steps


def run_paper_cycle(engine: TradingEngine, series: Sequence[SymbolSeries]) -> list[StepResult]:
    """Process only bars newer than each symbol's ledger cursor.

    On the first run for a symbol there is no cursor yet. Its latest bar is
    recorded as the cursor and nothing is traded on history. Trading starts
    with the next bar, so an old backlog can never create paper trades.
    """
    fresh: dict[datetime, dict[str, pd.Series]] = {}
    for s in series:
        symbol = s.instrument.symbol
        cursor = engine.ledger.bar_cursor(symbol)
        if cursor is None:
            engine.ledger.set_bar_cursor(symbol, s.features.index[-1].to_pydatetime())
            continue
        newer = s.features[s.features.index > cursor]
        for ts, row in newer.iterrows():
            fresh.setdefault(ts.to_pydatetime(), {})[symbol] = row
    return [engine.step(ts, fresh[ts]) for ts in sorted(fresh)]


__all__ = [
    "StepResult",
    "SymbolSeries",
    "TradingEngine",
    "daily_context",
    "latest_scan",
    "load_series",
    "run_paper_cycle",
    "run_replay",
]
