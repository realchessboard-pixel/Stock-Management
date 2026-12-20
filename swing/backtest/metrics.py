"""Performance metrics. Sharpe uses a 0% risk-free rate, and that is stated in reports."""

from __future__ import annotations

import math
from dataclasses import dataclass, asdict
from typing import Optional

import pandas as pd

from .engine import BacktestResult

TRADING_DAYS = 252


@dataclass(frozen=True)
class Metrics:
    start_equity: float
    end_equity: float
    total_return: float
    cagr: float
    max_drawdown: float
    sharpe: float
    trades: int
    win_rate: Optional[float]
    profit_factor: Optional[float]
    avg_win: Optional[float]
    avg_loss: Optional[float]
    total_charges: float
    total_slippage: float
    exposure: float  # fraction of days with at least one open position

    def as_dict(self) -> dict:
        return asdict(self)


def equity_metrics(equity: pd.Series, exposure: float = 0.0) -> dict:
    if len(equity) < 2:
        raise ValueError("need at least two equity points")
    start, end = float(equity.iloc[0]), float(equity.iloc[-1])
    days = (equity.index[-1] - equity.index[0]).days
    total_return = end / start - 1
    years = days / 365.25
    cagr = (end / start) ** (1 / years) - 1 if years > 0 and end > 0 else float("nan")
    running_peak = equity.cummax()
    max_dd = float((equity / running_peak - 1).min())
    rets = equity.pct_change().dropna()
    std = float(rets.std(ddof=1)) if len(rets) > 1 else 0.0
    sharpe = float(rets.mean() / std * math.sqrt(TRADING_DAYS)) if std > 0 else 0.0
    return {
        "start_equity": start,
        "end_equity": end,
        "total_return": total_return,
        "cagr": cagr,
        "max_drawdown": max_dd,
        "sharpe": sharpe,
        "exposure": exposure,
    }


def strategy_metrics(result: BacktestResult) -> Metrics:
    daily = result.daily
    if daily.empty:
        raise ValueError("backtest produced no daily rows")
    exposure = float((daily["positions"] > 0).mean())
    base = equity_metrics(daily["equity"], exposure)
    wins = [t.net_pnl for t in result.trades if t.net_pnl > 0]
    losses = [t.net_pnl for t in result.trades if t.net_pnl <= 0]
    n = len(result.trades)
    gross_win, gross_loss = sum(wins), -sum(losses)
    return Metrics(
        **base,
        trades=n,
        win_rate=(len(wins) / n) if n else None,
        profit_factor=(gross_win / gross_loss) if gross_loss > 0 else None,
        avg_win=(gross_win / len(wins)) if wins else None,
        avg_loss=(-gross_loss / len(losses)) if losses else None,
        total_charges=result.total_charges,
        total_slippage=result.total_slippage,
    )


def buy_and_hold_equity(close: pd.Series, capital: float) -> pd.Series:
    """Price-index buy-and-hold. Excludes dividends, so it understates a total-return benchmark."""
    close = close.dropna()
    return capital * close / close.iloc[0]


def benchmark_metrics(close: pd.Series, capital: float) -> dict:
    return equity_metrics(buy_and_hold_equity(close, capital))
