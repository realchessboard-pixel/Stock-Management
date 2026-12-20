"""Shared fixtures and deterministic synthetic market data.

Tests never touch the network. Synthetic bars come from seeded random walks,
so every run is reproducible.
"""

from __future__ import annotations

import dataclasses
import sys
from datetime import datetime, time
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from nse_trader.config import IST, Settings, load_settings  # noqa: E402


def synthetic_daily(
    n_days: int = 320,
    start: str = "2024-01-01",
    seed: int = 0,
    base: float = 500.0,
    drift: float = 0.0008,
    vol: float = 0.012,
    volume: float = 2_000_000.0,
) -> pd.DataFrame:
    """Daily OHLCV on business days, stamped at midnight IST (as yfinance does)."""
    rng = np.random.default_rng(seed)
    index = pd.bdate_range(start=start, periods=n_days, tz=IST)
    returns = rng.normal(drift, vol, n_days)
    close = base * np.exp(np.cumsum(returns))
    open_ = np.concatenate([[base], close[:-1]]) * (1 + rng.normal(0, 0.002, n_days))
    high = np.maximum(open_, close) * (1 + np.abs(rng.normal(0, 0.005, n_days)))
    low = np.minimum(open_, close) * (1 - np.abs(rng.normal(0, 0.005, n_days)))
    vols = volume * (1 + np.abs(rng.normal(0, 0.3, n_days)))
    return pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close, "volume": vols},
        index=index,
    )


def synthetic_intraday(
    days: int = 4, start: str = "2024-01-01", seed: int = 1, base: float = 500.0
) -> pd.DataFrame:
    """5-minute bars from 09:15 to 15:25 IST on business days."""
    rng = np.random.default_rng(seed)
    frames = []
    for d in pd.bdate_range(start=start, periods=days):
        stamps = pd.date_range(
            datetime.combine(d.date(), time(9, 15), tzinfo=IST), periods=75, freq="5min"
        )
        close = base * np.exp(np.cumsum(rng.normal(0.00005, 0.0015, 75)))
        open_ = np.concatenate([[base], close[:-1]])
        high = np.maximum(open_, close) * (1 + np.abs(rng.normal(0, 0.0008, 75)))
        low = np.minimum(open_, close) * (1 - np.abs(rng.normal(0, 0.0008, 75)))
        vol = 50_000 * (1 + np.abs(rng.normal(0, 0.4, 75)))
        frames.append(pd.DataFrame(
            {"open": open_, "high": high, "low": low, "close": close, "volume": vol}, index=stamps
        ))
        base = float(close[-1])
    return pd.concat(frames)


def write_replay(directory: Path, symbol: str, frame: pd.DataFrame, timeframe: str) -> None:
    """Write a frame in the ReplayProvider CSV layout."""
    directory.mkdir(parents=True, exist_ok=True)
    out = frame.copy()
    out.index.name = "timestamp"
    out.to_csv(directory / f"{symbol}.{timeframe}.csv")


@pytest.fixture
def base_settings(tmp_path: Path) -> Settings:
    """Settings with a temp data directory and permissive filters that make trades likely."""
    settings = load_settings(
        {
            "DATA_DIR": str(tmp_path / "data"),
            "CAPITAL": "30000",
        }
    )
    strategy = dataclasses.replace(settings.strategy, min_score=0.0, min_rel_volume=0.5)
    risk = dataclasses.replace(settings.risk, min_avg_volume=1_000.0)
    return dataclasses.replace(settings, strategy=strategy, risk=risk)


@pytest.fixture
def intraday_settings(base_settings: Settings) -> Settings:
    """Base settings with intraday trading enabled."""
    return dataclasses.replace(base_settings, intraday_enabled=True)
