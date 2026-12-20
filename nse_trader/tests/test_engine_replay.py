"""End-to-end engine behaviour: replay fills, position limits, square-off, paper cursors."""

from __future__ import annotations

import dataclasses
from datetime import time
from pathlib import Path

import pandas as pd
import pytest

from nse_trader.config import IST, Instrument, Product, Timeframe
from nse_trader.data_feed import ReplayProvider, canonicalize
from nse_trader.engine import SymbolSeries, load_series, run_paper_cycle, run_replay
from nse_trader.indicators import daily_from_intraday
from nse_trader.main import _build_engine
from nse_trader.portfolio_ledger import PortfolioLedger
from nse_trader.scanner import compute_feature_frame
from nse_trader.config import Settings

from .conftest import synthetic_daily, synthetic_intraday, write_replay

SYMBOLS = ["ALPHA", "BETA", "GAMMA", "DELTA", "EPSILON", "ZETA"]


def _instruments() -> list[Instrument]:
    return [Instrument(s, f"{s}.NS") for s in SYMBOLS]


def _series(settings: Settings, frames: dict[str, pd.DataFrame], timeframe: Timeframe) -> list[SymbolSeries]:
    out = []
    for inst in _instruments():
        bars = canonicalize(frames[inst.symbol], timeframe)
        daily = bars if timeframe is Timeframe.DAILY else daily_from_intraday(bars)
        features = compute_feature_frame(bars, daily, timeframe, settings.strategy)
        out.append(SymbolSeries(inst, bars, daily, features))
    return out


def _daily_frames(seed: int = 11) -> dict[str, pd.DataFrame]:
    return {s: synthetic_daily(300, seed=seed + i, base=400 + 50 * i) for i, s in enumerate(SYMBOLS)}


def test_replay_fills_at_next_bar_open_and_respects_position_limit(base_settings: Settings, tmp_path: Path) -> None:
    frames = _daily_frames()
    settings = base_settings
    with PortfolioLedger(tmp_path / "replay.db") as ledger:
        engine = _build_engine(settings, ledger, Product.DELIVERY, "next_open", persist_scans=False)
        steps = run_replay(engine, _series(settings, frames, Timeframe.DAILY))
        positions = ledger.closed_positions() + ledger.open_positions()
        assert steps, "replay produced no steps"
        assert positions, "permissive settings should produce at least one trade"

        # Fills happen at the open of the bar after the signal, plus adverse slippage.
        slip = settings.costs[Product.DELIVERY].slippage_pct
        for pos in positions:
            bars = frames[pos.symbol]
            fill_day = pos.opened_at.astimezone(IST).date()
            row = bars[bars.index.date == fill_day].iloc[0]
            open_price = float(row["open"])
            expected = open_price * (1 + slip) if pos.direction.value == "LONG" else open_price * (1 - slip)
            assert pos.entry_price == pytest.approx(expected, abs=0.06), pos.symbol

        # Never more concurrent positions than the configured maximum.
        events = sorted(
            [(p.opened_at, 1) for p in positions] + [(p.exit_at or p.opened_at, -1) for p in positions],
            key=lambda e: (e[0], e[1]),
        )
        running = peak = 0
        for _, delta in events:
            running += delta
            peak = max(peak, running)
        assert peak <= settings.risk.max_open_positions

        # One equity point per processed bar.
        assert len(ledger.equity_curve()) == len(steps)


def test_replay_is_deterministic(base_settings: Settings, tmp_path: Path) -> None:
    frames = _daily_frames(seed=23)
    results = []
    for run in range(2):
        with PortfolioLedger(tmp_path / f"run{run}.db") as ledger:
            engine = _build_engine(base_settings, ledger, Product.DELIVERY, "next_open", persist_scans=False)
            run_replay(engine, _series(base_settings, frames, Timeframe.DAILY))
            results.append(ledger.performance(base_settings.capital))
    assert results[0] == results[1]


def test_intraday_positions_never_survive_square_off(intraday_settings: Settings, tmp_path: Path) -> None:
    frames = {s: synthetic_intraday(days=6, seed=40 + i, base=300 + 20 * i) for i, s in enumerate(SYMBOLS)}
    with PortfolioLedger(tmp_path / "intra.db") as ledger:
        engine = _build_engine(intraday_settings, ledger, Product.INTRADAY, "next_open", persist_scans=False)
        run_replay(engine, _series(intraday_settings, frames, Timeframe.INTRADAY_5M))
        assert ledger.open_positions() == []  # nothing is left open after the final square-off
        squareoff = intraday_settings.session.intraday_squareoff
        for pos in ledger.closed_positions():
            assert pos.exit_at is not None
            assert pos.exit_at.astimezone(IST).date() == pos.opened_at.astimezone(IST).date(), "overnight intraday hold"
            if pos.exit_reason == "EOD_SQUAREOFF":
                assert pos.exit_at.astimezone(IST).time() >= squareoff
            assert pos.opened_at.astimezone(IST).time() < time(15, 15)


def test_paper_cycle_starts_from_cursor_and_is_idempotent(base_settings: Settings, tmp_path: Path) -> None:
    full = _daily_frames(seed=31)
    partial = {s: f.iloc[:250] for s, f in full.items()}
    with PortfolioLedger(tmp_path / "paper.db") as ledger:
        engine = _build_engine(base_settings, ledger, Product.DELIVERY, "immediate", persist_scans=False)

        first = run_paper_cycle(engine, _series(base_settings, partial, Timeframe.DAILY))
        assert first == []  # first run only records cursors, never trades history
        assert ledger.closed_positions() == [] and ledger.open_positions() == []

        second = run_paper_cycle(engine, _series(base_settings, full, Timeframe.DAILY))
        assert len(second) == 50  # exactly the 50 new bars
        assert run_paper_cycle(engine, _series(base_settings, full, Timeframe.DAILY)) == []  # nothing new


def test_load_series_skips_empty_symbols(base_settings: Settings, tmp_path: Path) -> None:
    settings = dataclasses.replace(base_settings, replay_dir=tmp_path / "replay")
    write_replay(settings.replay_dir, "ALPHA", synthetic_daily(120, seed=1), "1d")
    provider = ReplayProvider(settings.replay_dir)
    series = load_series(provider, _instruments(), Timeframe.DAILY, settings)
    assert [s.instrument.symbol for s in series] == ["ALPHA"]
