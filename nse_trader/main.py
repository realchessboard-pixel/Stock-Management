"""Command-line entry point.

Examples::

    python -m nse_trader.main --mode scan --top 5
    python -m nse_trader.main --mode paper --cycles 1
    python -m nse_trader.main --mode paper --product intraday --cycles 40 --poll-seconds 300
    python -m nse_trader.main --mode fetch-history
    python -m nse_trader.main --mode replay --replay-source data/replay --start 2024-01-01
    python -m nse_trader.main --report
    python -m nse_trader.main --mode groww-check

No CLI mode places a live order. Live placement exists only as the locked
``LiveBrokerGuard`` API in ``execution.py``, and it needs every guard satisfied.
"""

from __future__ import annotations

import argparse
import dataclasses
import logging
import re
import sys
import time
from datetime import date, datetime, time as dtime
from pathlib import Path
from typing import Optional, Sequence

from .config import (
    IST,
    Instrument,
    Product,
    Settings,
    Timeframe,
    load_dotenv_file,
    load_settings,
)
from .costs import IndianCostModel
from .data_feed import (
    BarCache,
    DataFeedError,
    MarketDataProvider,
    ReplayProvider,
    YFinanceDataProvider,
    replay_csv_name,
    write_replay_csv,
)
from .engine import StepResult, TradingEngine, latest_scan, load_series, run_paper_cycle, run_replay
from .execution import GrowwAuthError, GrowwFreeTierClient, LiveTradingGate, PaperBroker
from .portfolio_ledger import PerformanceReport, PortfolioLedger
from .risk_manager import AccountState, RiskManager
from .scanner import ScanResult, rank_results

logger = logging.getLogger("nse_trader")

MODES = ("scan", "paper", "replay", "fetch-history", "groww-check")


# ----------------------------------------------------------------------------
# Formatting
# ----------------------------------------------------------------------------
def format_report(report: PerformanceReport, capital: float) -> str:
    """Human-readable performance block, net of all Indian charges."""
    pf = "inf" if report.profit_factor == float("inf") else f"{report.profit_factor:.2f}"
    lines = [
        "=" * 64,
        "PERFORMANCE (net of brokerage, STT, exchange, SEBI, stamp, DP and GST)",
        "=" * 64,
        f"Starting capital        : Rs {capital:>12,.2f}",
        f"Ending equity           : Rs {report.ending_equity:>12,.2f}",
        f"Net P&L after charges   : Rs {report.net_pnl:>12,.2f}  ({report.net_return_pct:+.2f}%)",
        f"Gross P&L before charges: Rs {report.gross_pnl:>12,.2f}",
        f"Fees and taxes paid     : Rs {report.total_charges:>12,.2f}",
        f"Closed trades           : {report.closed_trades}  (open: {report.open_positions})",
        f"Win rate                : {report.win_rate_pct:.2f}%  ({report.wins}W / {report.losses}L)",
        f"Average win / loss      : Rs {report.avg_win:,.2f} / Rs {report.avg_loss:,.2f}",
        f"Expectancy per trade    : Rs {report.expectancy_per_trade:,.2f} (net)",
        f"Profit factor           : {pf}",
        f"Max drawdown            : Rs {report.max_drawdown_inr:,.2f}  ({report.max_drawdown_pct:.2f}%)",
        "=" * 64,
    ]
    return "\n".join(lines)


def format_scan(results: Sequence[ScanResult], top: int, capital: float, settings: Settings,
                risk: RiskManager, now: datetime) -> str:
    """Ranked signal table with a sizing preview for each passing setup."""
    ranked = rank_results(results, max_signals=top)
    lines = []
    if not ranked:
        lines.append("No setups passed every filter on the latest bar.")
    else:
        header = (f"{'#':>2} {'SYMBOL':<12} {'DIR':<5} {'SCORE':>6} {'ENTRY':>9} {'STOP':>9} "
                  f"{'TARGET':>9} {'RELVOL':>7} {'RSI':>5} {'ATR%':>5} {'QTY':>5} {'NET R:R':>8}")
        lines.append(header)
        lines.append("-" * len(header))
        empty = AccountState(capital, capital, frozenset(), 0, 0.0, {}, now)
        for i, res in enumerate(ranked, 1):
            sig = res.signal
            assert sig is not None
            dec = risk.evaluate(sig, empty)
            m = sig.metrics
            lines.append(
                f"{i:>2} {sig.symbol:<12} {sig.direction.value:<5} {sig.score:>6.1f} "
                f"{sig.entry_price:>9.2f} {sig.stop_loss:>9.2f} {sig.target_price:>9.2f} "
                f"{m['rel_volume']:>6.2f}x {m['rsi']:>5.1f} {m['atr_pct']:>5.2f} "
                f"{dec.quantity:>5} {dec.net_reward_risk:>8.2f}"
            )
            for reason in sig.reasons:
                lines.append(f"      - {reason}")
            if dec.blocks:
                lines.append(f"      ! would be blocked now: {'; '.join(dec.blocks)}")
    rejected = [r for r in results if not r.passed]
    lines.append("")
    lines.append(f"Scanned {len(results)} symbols; {len(ranked)} passed; {len(rejected)} rejected.")
    counts: dict[str, int] = {}
    for r in rejected:
        for reason in r.rejections:
            key = re.sub(r"[-+]?\d[\d,.]*", "#", reason)  # group reasons regardless of their numbers
            counts[key] = counts.get(key, 0) + 1
    for reason, count in sorted(counts.items(), key=lambda kv: -kv[1])[:6]:
        lines.append(f"  {count:>3} x {reason}")
    return "\n".join(lines)


def format_step_summary(steps: Sequence[StepResult]) -> str:
    """One line per engine step that did something, plus totals."""
    out: list[str] = []
    entries = exits = rejected = 0
    for st in steps:
        entries += len(st.entries)
        exits += len(st.exits)
        rejected += st.rejected
        if st.entries or st.exits or st.kill_switch:
            flags = " KILL-SWITCH" if st.kill_switch else ""
            out.append(
                f"  {st.timestamp:%Y-%m-%d %H:%M} entries={len(st.entries)} "
                f"exits={len(st.exits)} rejected={st.rejected} equity={st.equity:,.2f}{flags}"
            )
    out.append(f"Processed {len(steps)} bars: entries={entries} exits={exits} rejected={rejected}")
    return "\n".join(out)


# ----------------------------------------------------------------------------
# Wiring
# ----------------------------------------------------------------------------
def _instruments(settings: Settings, symbols: Optional[str]) -> tuple[Instrument, ...]:
    if not symbols:
        return settings.instruments
    wanted = {s.strip().upper() for s in symbols.split(",") if s.strip()}
    chosen = tuple(i for i in settings.instruments if i.symbol in wanted)
    unknown = wanted - {i.symbol for i in chosen}
    if unknown:
        logger.warning("symbols not in watchlist (ignored): %s", ", ".join(sorted(unknown)))
    return chosen


def _timeframe(product: Product) -> Timeframe:
    return Timeframe.INTRADAY_5M if product is Product.INTRADAY else Timeframe.DAILY


def _build_provider(settings: Settings, source: str, replay_source: Optional[Path]) -> tuple[MarketDataProvider, Optional[BarCache]]:
    if source == "replay":
        return ReplayProvider(replay_source or settings.replay_dir), None
    cache = BarCache(settings.cache_path)
    return YFinanceDataProvider(cache, settings.data), cache


def _build_engine(
    settings: Settings,
    ledger: PortfolioLedger,
    product: Product,
    fill_mode: str,
    persist_scans: bool,
) -> TradingEngine:
    costs = IndianCostModel(settings.costs)
    broker = PaperBroker(ledger, costs, settings.capital)
    risk = RiskManager(settings.risk, costs, settings.session, settings.intraday_enabled)
    return TradingEngine(
        settings,
        ledger,
        broker,
        risk,
        timeframe=_timeframe(product),
        product=product,
        allow_short=settings.intraday_enabled and product is Product.INTRADAY,
        fill_mode=fill_mode,  # type: ignore[arg-type]
        persist_scans=persist_scans,
    )


def _resolve_product(settings: Settings, raw: Optional[str]) -> Product:
    product = Product(raw.upper()) if raw else settings.default_product
    if product is Product.INTRADAY and not settings.intraday_enabled:
        raise SystemExit("intraday trading is disabled: set INTRADAY_ENABLED=true to use --product intraday")
    return product


def _parse_day(value: Optional[str], end_of_day: bool = False) -> Optional[datetime]:
    if not value:
        return None
    day: date = datetime.strptime(value, "%Y-%m-%d").date()
    return datetime.combine(day, dtime(23, 59) if end_of_day else dtime(0, 0), tzinfo=IST)


# ----------------------------------------------------------------------------
# Modes
# ----------------------------------------------------------------------------
def mode_scan(settings: Settings, args: argparse.Namespace) -> int:
    product = _resolve_product(settings, args.product)
    timeframe = _timeframe(product)
    provider, cache = _build_provider(settings, args.source, args.replay_source)
    try:
        instruments = _instruments(settings, args.symbols)
        series = load_series(provider, instruments, timeframe, settings)
        if not series:
            logger.error("no market data loaded for any symbol (source=%s); check the network or replay data", args.source)
            return 1
        now = datetime.now(IST)
        with PortfolioLedger(args.ledger) as ledger:
            engine = _build_engine(settings, ledger, product, "immediate", persist_scans=True)
            results = latest_scan(series, timeframe, product, engine.allow_short, settings)
            ledger.record_scans(engine.run_id, results, timeframe)
            for res in rank_results(results, max_signals=args.top):
                assert res.signal is not None
                ledger.record_signal(engine.run_id, res.signal, "SCAN")
            print(f"SCAN  product={product.value} timeframe={timeframe.value} source={args.source} "
                  f"symbols={len(series)}/{len(instruments)} run={engine.run_id}")
            print(format_scan(results, args.top, settings.capital, settings, engine.risk, now))
    finally:
        if cache:
            cache.close()
    return 0


def mode_paper(settings: Settings, args: argparse.Namespace) -> int:
    product = _resolve_product(settings, args.product)
    timeframe = _timeframe(product)
    provider, cache = _build_provider(settings, args.source, args.replay_source)
    instruments = _instruments(settings, args.symbols)
    print("PAPER TRADING: simulated fills only. No order is sent to Groww.")
    try:
        with PortfolioLedger(args.ledger) as ledger:
            engine = _build_engine(settings, ledger, product, "immediate", persist_scans=True)
            for cycle in range(args.cycles):
                series = load_series(provider, instruments, timeframe, settings)
                if not series:
                    logger.error("no market data loaded (source=%s); aborting paper cycle", args.source)
                    return 1
                steps = run_paper_cycle(engine, series)
                now = datetime.now(IST)
                print(f"[{now:%Y-%m-%d %H:%M:%S}] cycle {cycle + 1}/{args.cycles}: "
                      f"{len(series)} symbols, {len(steps)} new bars")
                if steps:
                    print(format_step_summary(steps))
                if cycle + 1 < args.cycles:
                    time.sleep(args.poll_seconds)
            print(format_report(ledger.performance(settings.capital), settings.capital))
            _print_open_positions(ledger)
    except DataFeedError as exc:
        logger.error("data error: %s", exc)
        return 1
    finally:
        if cache:
            cache.close()
    return 0


def mode_replay(settings: Settings, args: argparse.Namespace) -> int:
    product = _resolve_product(settings, args.product)
    timeframe = _timeframe(product)
    source = args.replay_source or settings.replay_dir
    provider = ReplayProvider(source)
    instruments = _instruments(settings, args.symbols)
    ledger_path = args.ledger
    if ledger_path.exists():
        ledger_path.unlink()  # replay writes a fresh backtest ledger every run
    with PortfolioLedger(ledger_path) as ledger:
        engine = _build_engine(settings, ledger, product, "next_open", persist_scans=False)
        series = load_series(provider, instruments, timeframe, settings)
        if not series:
            logger.error("no replay data found under %s", source)
            return 1
        start = _parse_day(args.start)
        end = _parse_day(args.end, end_of_day=True)
        steps = run_replay(engine, series, start, end)
        print(f"REPLAY  source={source} timeframe={timeframe.value} product={product.value} "
              f"symbols={len(series)} run={engine.run_id}")
        print(format_step_summary(steps))
        print(format_report(ledger.performance(settings.capital), settings.capital))
        _print_open_positions(ledger)
        print(f"Replay ledger written to {ledger_path}")
    return 0


def mode_fetch_history(settings: Settings, args: argparse.Namespace) -> int:
    product = _resolve_product(settings, args.product)
    timeframe = _timeframe(product)
    cache = BarCache(settings.cache_path)
    provider = YFinanceDataProvider(cache, settings.data)
    instruments = _instruments(settings, args.symbols)
    saved = 0
    try:
        for inst in instruments:
            try:
                frame = provider.fetch(inst, timeframe)
            except DataFeedError as exc:
                logger.warning("skipping %s: %s", inst.symbol, exc)
                continue
            if frame.empty:
                logger.warning("no bars for %s", inst.symbol)
                continue
            target = settings.replay_dir / replay_csv_name(inst.symbol, timeframe)
            rows = write_replay_csv(frame, target)
            saved += 1
            print(f"saved {rows:>5} bars -> {target}")
    finally:
        cache.close()
    print(f"Saved replay history for {saved}/{len(instruments)} symbols. "
          f"Network calls this run: {provider.network_calls}")
    return 0 if saved else 1


def mode_groww_check(settings: Settings, args: argparse.Namespace) -> int:
    """Read-only check of Groww free-tier connectivity. Places no orders."""
    gate_ok, gate_reason = LiveTradingGate(settings).check()
    print(f"Live trading gate: {'OPEN' if gate_ok else 'LOCKED'} ({gate_reason})")
    try:
        client = GrowwFreeTierClient.authenticate_from_env()
    except Exception as exc:  # GrowwAuthError or missing SDK
        print(f"Groww authentication not available: {exc}")
        return 1
    instruments = client.get_instruments()
    print(f"Instrument master rows: {len(instruments)}")
    holdings = client.get_holdings()
    positions = client.get_positions()
    print(f"Holdings response keys: {sorted(holdings) if isinstance(holdings, dict) else type(holdings).__name__}")
    print(f"Positions response keys: {sorted(positions) if isinstance(positions, dict) else type(positions).__name__}")
    return 0


def _print_open_positions(ledger: PortfolioLedger) -> None:
    opens = ledger.open_positions()
    if not opens:
        print("Open positions: none")
        return
    print(f"Open positions ({len(opens)}):")
    for p in opens:
        print(f"  {p.direction.value:<5} {p.symbol:<11} qty={p.quantity:<5} entry={p.entry_price:.2f} "
              f"stop={p.stop_loss:.2f} target={p.target_price:.2f} ({p.product.value})")


def mode_report(settings: Settings, args: argparse.Namespace) -> int:
    if not args.ledger.exists():
        print(f"No ledger found at {args.ledger}. Run a scan, paper or replay first.")
        return 1
    with PortfolioLedger(args.ledger) as ledger:
        print(format_report(ledger.performance(settings.capital), settings.capital))
        _print_open_positions(ledger)
        if args.export_csv:
            files = ledger.export_csv(args.export_csv)
            print("Exported: " + ", ".join(str(f) for f in files))
    return 0


# ----------------------------------------------------------------------------
# Argument parsing
# ----------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="nse_trader", description="NSE equity scanner and paper trader (Rs 0 data)")
    p.add_argument("--mode", choices=MODES, help="what to run")
    p.add_argument("--report", action="store_true", help="print net performance from the ledger")
    p.add_argument("--product", choices=["delivery", "intraday"], help="default from DEFAULT_PRODUCT")
    p.add_argument("--symbols", help="comma-separated subset of the watchlist")
    p.add_argument("--source", choices=["yfinance", "replay"], default="yfinance",
                   help="market data source for scan and paper")
    p.add_argument("--replay-source", type=Path, help="replay directory or SQLite file")
    p.add_argument("--start", help="replay start date YYYY-MM-DD")
    p.add_argument("--end", help="replay end date YYYY-MM-DD")
    p.add_argument("--top", type=int, default=5, help="signals to show in scan mode")
    p.add_argument("--cycles", type=int, default=1, help="paper cycles to run")
    p.add_argument("--poll-seconds", type=float, default=300.0, help="sleep between paper cycles")
    p.add_argument("--capital", type=float, help="override CAPITAL")
    p.add_argument("--ledger", type=Path, help="ledger database path (default LEDGER_DB)")
    p.add_argument("--export-csv", type=Path, help="with --report, write every table to this folder")
    p.add_argument("--log-level", default="WARNING", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Program entry point. Returns a process exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(level=args.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    load_dotenv_file(Path(".env"))
    settings = load_settings()
    if args.capital is not None:
        settings = dataclasses.replace(settings, capital=args.capital)
    args.ledger = args.ledger or settings.ledger_path
    if args.mode is None and not args.report:
        parser.print_help()
        return 2

    if args.report and args.mode is None:
        return mode_report(settings, args)

    dispatch = {
        "scan": mode_scan,
        "paper": mode_paper,
        "replay": mode_replay,
        "fetch-history": mode_fetch_history,
        "groww-check": mode_groww_check,
    }
    try:
        code = dispatch[args.mode](settings, args)
    except (DataFeedError, GrowwAuthError, ValueError) as exc:
        logger.error("%s", exc)
        return 1
    # Paper and replay already print their performance summary, so --report only adds
    # the ledger-wide view for the other modes.
    if args.report and code == 0 and args.mode not in ("paper", "replay"):
        code = mode_report(settings, args)
    return code


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
