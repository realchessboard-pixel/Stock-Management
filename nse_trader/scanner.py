"""Objective setup scanner: features, filters, scoring and trade signals.

Pipeline per symbol::

    bars (canonical frame) ──► compute_feature_frame ──► evaluate_bar ──► ScanResult
                                                                         │
                                                  rank_results ◄─────────┘

Features (all causal):

* relative volume: last 3 bars' mean volume over the prior 20-bar mean
* trend: EMA(9) vs EMA(21) spread and EMA(21) slope
* VWAP alignment: session VWAP for intraday bars; a 20-bar anchored-VWAP
  proxy for daily bars
* momentum: RSI(14) must sit in the tradable zone
* volatility: ATR(14) as a percent of price must sit in a tradable band
* liquidity: 20-session average volume and minimum price

A passing setup gets a 0-100 score built from fixed, documented weights, so
candidates can be ranked by data strength instead of taken in arrival order.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime
from typing import Mapping, Optional, Sequence

import numpy as np
import pandas as pd

from .config import Direction, Product, RiskLimits, StrategyParams, Timeframe
from .indicators import atr, ema, rolling_vwap, rsi

# Score component weights (sum to 100).
SCORE_WEIGHTS: Mapping[str, float] = {
    "relative_volume": 25.0,
    "trend_strength": 25.0,
    "ema_slope": 15.0,
    "vwap_position": 10.0,
    "rsi_centre": 15.0,
    "volatility_fit": 10.0,
}
IDEAL_ATR_PCT_DAILY: float = 2.0  # Volatility the score treats as ideal, daily bars
IDEAL_ATR_PCT_INTRADAY: float = 0.4  # ... and for 5-minute bars
IDEAL_VWAP_DISTANCE_IN_ATR: float = 0.5  # Prefer a modest premium over VWAP
LONG_RSI_CENTRE: float = 57.5  # Middle of the 45-70 long zone


@dataclass(frozen=True)
class TradeSignal:
    """A scanner setup that passed every filter and has stop and target levels.

    Attributes:
        symbol: Clean trading symbol.
        direction: LONG or SHORT.
        product: Product the signal is intended for.
        generated_at: Timestamp of the bar that produced the signal.
        entry_price: Reference entry (the signal bar's close, tick-rounded).
        stop_loss: Protective stop, tick-rounded.
        target_price: Profit target, tick-rounded.
        score: 0-100 data-strength score.
        reasons: Human-readable justification, one line per check.
        metrics: Raw feature values behind the decision.
    """

    symbol: str
    direction: Direction
    product: Product
    generated_at: datetime
    entry_price: float
    stop_loss: float
    target_price: float
    score: float
    reasons: tuple[str, ...]
    metrics: Mapping[str, float] = field(default_factory=dict)

    @property
    def risk_per_share(self) -> float:
        """Absolute distance from entry to stop, in INR per share."""
        return abs(self.entry_price - self.stop_loss)

    @property
    def reward_per_share(self) -> float:
        """Absolute distance from entry to target, in INR per share."""
        return abs(self.target_price - self.entry_price)

    @property
    def gross_reward_risk(self) -> float:
        """Gross reward-to-risk ratio before charges."""
        return self.reward_per_share / self.risk_per_share if self.risk_per_share else 0.0


@dataclass(frozen=True)
class ScanResult:
    """Outcome of evaluating one symbol on one bar, whether it passed or not."""

    symbol: str
    timestamp: datetime
    passed: bool
    score: float
    rejections: tuple[str, ...]
    metrics: Mapping[str, float]
    signal: Optional[TradeSignal] = None


def round_to_tick(price: float, tick: float) -> float:
    """Round a price to the nearest exchange tick."""
    return round(round(price / tick) * tick, 2)


def compute_feature_frame(
    bars: pd.DataFrame,
    daily: pd.DataFrame,
    timeframe: Timeframe,
    params: StrategyParams,
) -> pd.DataFrame:
    """Compute every scanner feature for every bar in one vectorised pass.

    Because each indicator is causal, the row for timestamp ``t`` is identical
    whether computed on the full history or on data truncated at ``t``.

    Args:
        bars: Canonical bars for the signal timeframe.
        daily: Canonical daily bars used for the liquidity average.
        timeframe: Signal timeframe (decides which VWAP reference is used).
        params: Strategy parameters.

    Returns:
        DataFrame aligned to ``bars.index`` with feature columns.
    """
    close = bars["close"]
    feats = pd.DataFrame(index=bars.index)
    feats["close"] = close
    feats["open"] = bars["open"]
    feats["high"] = bars["high"]
    feats["low"] = bars["low"]
    feats["volume"] = bars["volume"]
    feats["day_change_pct"] = bars.get("day_change_pct", pd.Series(np.nan, index=bars.index))

    fast = ema(close, params.ema_fast)
    slow = ema(close, params.ema_slow)
    feats["ema_fast"] = fast
    feats["ema_slow"] = slow
    feats["ema_spread_pct"] = (fast - slow) / slow * 100.0
    feats["ema_slope_pct"] = (slow - slow.shift(4)) / slow.shift(4) * 100.0

    feats["rsi"] = rsi(close, params.rsi_period)
    feats["atr"] = atr(bars["high"], bars["low"], close, params.atr_period)
    feats["atr_pct"] = feats["atr"] / close * 100.0

    if timeframe is Timeframe.INTRADAY_5M and bars["vwap"].notna().any():
        vwap_ref = bars["vwap"]
    else:
        vwap_ref = rolling_vwap(bars, params.vwap_window_bars)
    feats["vwap_ref"] = vwap_ref
    feats["vwap_distance_pct"] = (close - vwap_ref) / vwap_ref * 100.0

    recent = bars["volume"].rolling(params.volume_recent_bars, min_periods=1).mean()
    baseline = (
        bars["volume"]
        .shift(params.volume_recent_bars)
        .rolling(params.volume_baseline_bars, min_periods=params.volume_baseline_bars)
        .mean()
    )
    feats["rel_volume"] = recent / baseline.replace(0.0, np.nan)

    # 20-session average daily volume, shifted one day so today's volume never
    # feeds today's liquidity check.
    avg_daily = daily["volume"].rolling(params.volume_baseline_bars).mean().shift(1)
    avg_by_date = pd.Series(avg_daily.values, index=pd.Index(daily.index.date))
    feats["avg_daily_volume"] = pd.Series(bars.index.date, index=bars.index).map(avg_by_date).astype(float)
    return feats


def atr_band(timeframe: Timeframe, params: StrategyParams) -> tuple[float, float, float]:
    """(min ATR%, max ATR%, ideal ATR%) for the timeframe. Intraday ranges are far smaller."""
    if timeframe is Timeframe.INTRADAY_5M:
        return params.intraday_atr_min_pct, params.intraday_atr_max_pct, IDEAL_ATR_PCT_INTRADAY
    return params.atr_min_pct, params.atr_max_pct, IDEAL_ATR_PCT_DAILY


def _score(row: pd.Series, direction: Direction, params: StrategyParams, ideal_atr_pct: float) -> float:
    """Weighted 0-100 score from already-passing feature values."""
    rsi_view = row["rsi"] if direction is Direction.LONG else 100.0 - row["rsi"]
    rsi_centre = LONG_RSI_CENTRE
    rsi_half_width = (params.rsi_max - params.rsi_min) / 2.0
    dist_atr = abs(row["vwap_distance_pct"]) / row["atr_pct"]

    components = {
        "relative_volume": min(row["rel_volume"] / 3.0, 1.0),
        "trend_strength": min(abs(row["ema_spread_pct"]) / (2.0 * row["atr_pct"]), 1.0),
        "ema_slope": min(abs(row["ema_slope_pct"]) / 1.0, 1.0),
        "vwap_position": 1.0 - min(abs(dist_atr - IDEAL_VWAP_DISTANCE_IN_ATR) / 1.5, 1.0),
        "rsi_centre": 1.0 - min(abs(rsi_view - rsi_centre) / rsi_half_width, 1.0),
        "volatility_fit": 1.0 - min(abs(row["atr_pct"] - ideal_atr_pct) / ideal_atr_pct, 1.0),
    }
    total = sum(SCORE_WEIGHTS[k] * max(0.0, min(1.0, v)) for k, v in components.items())
    return round(total, 2)


def evaluate_bar(
    symbol: str,
    row: pd.Series,
    timeframe: Timeframe,
    params: StrategyParams,
    risk: RiskLimits,
    product: Product,
    allow_short: bool,
    timestamp: datetime,
) -> ScanResult:
    """Apply every filter to one feature row and build a ScanResult.

    Args:
        symbol: Trading symbol.
        row: One row from :func:`compute_feature_frame`.
        timeframe: Signal timeframe (used only for the reason text).
        params: Strategy parameters.
        risk: Risk limits, used for liquidity floors.
        product: Intended product (delivery forces long-only).
        allow_short: True only when intraday shorting is enabled in config.
        timestamp: Bar timestamp, copied onto the result.

    Returns:
        ScanResult. ``passed`` is True only when all filters and the score threshold pass.
    """
    metrics = {k: float(row[k]) for k in row.index if isinstance(row[k], (int, float, np.floating, np.integer))}
    if any(not math.isfinite(metrics.get(k, float("nan"))) for k in ("ema_slow", "rsi", "atr_pct", "vwap_distance_pct", "rel_volume")):
        return ScanResult(symbol, timestamp, False, 0.0, ("insufficient history for indicators",), metrics)

    fast, slow, close = row["ema_fast"], row["ema_slow"], row["close"]
    rejections: list[str] = []

    avg_vol = row["avg_daily_volume"]
    if not (avg_vol >= risk.min_avg_volume):
        rejections.append(f"liquidity: 20-session avg volume {avg_vol:,.0f} < {risk.min_avg_volume:,.0f}")
    if close < risk.min_price:
        rejections.append(f"price {close:.2f} below minimum {risk.min_price:.2f}")

    if fast > slow:
        direction = Direction.LONG
        checks = [
            (close > slow, "close above slow EMA"),
            (row["ema_slope_pct"] > 0, "EMA slope positive"),
            (close >= row["vwap_ref"], "price at or above VWAP reference"),
            (params.rsi_min <= row["rsi"] <= params.rsi_max, f"RSI {row['rsi']:.1f} outside long zone"),
        ]
    elif fast < slow:
        direction = Direction.SHORT
        if product is Product.DELIVERY or not allow_short:
            rejections.append("short setup rejected: shorting requires intraday product with INTRADAY_ENABLED")
        checks = [
            (close < slow, "close below slow EMA"),
            (row["ema_slope_pct"] < 0, "EMA slope negative"),
            (close <= row["vwap_ref"], "price at or below VWAP reference"),
            (100.0 - params.rsi_max <= row["rsi"] <= 100.0 - params.rsi_min,
             f"RSI {row['rsi']:.1f} outside short zone"),
        ]
    else:
        direction = Direction.LONG
        checks = [(False, "no EMA trend (fast equals slow)")]

    for ok, text in checks:
        if not ok:
            rejections.append(text)
    atr_lo, atr_hi, atr_ideal = atr_band(timeframe, params)
    if not (atr_lo <= row["atr_pct"] <= atr_hi):
        rejections.append(f"ATR {row['atr_pct']:.2f}% outside tradable band [{atr_lo}%, {atr_hi}%]")
    if not (row["rel_volume"] >= params.min_rel_volume):
        rejections.append(
            f"relative volume {row['rel_volume']:.2f}x below {params.min_rel_volume:.2f}x"
        )

    score = _score(row, direction, params, atr_ideal) if not rejections else 0.0
    if not rejections and score < params.min_score:
        rejections.append(f"score {score:.1f} below minimum {params.min_score:.1f}")

    if rejections:
        return ScanResult(symbol, timestamp, False, score, tuple(rejections), metrics)

    signal = build_signal(symbol, direction, row, timeframe, params, product, score, timestamp)
    return ScanResult(symbol, timestamp, True, score, (), metrics, signal)


def build_signal(
    symbol: str,
    direction: Direction,
    row: pd.Series,
    timeframe: Timeframe,
    params: StrategyParams,
    product: Product,
    score: float,
    timestamp: datetime,
) -> TradeSignal:
    """Create a TradeSignal with ATR-based stop and fixed reward:risk target.

    Intraday and daily bars use separate stop multiples and reward:risk ratios.
    """
    entry = round_to_tick(float(row["close"]), params.tick_size)
    if timeframe is Timeframe.INTRADAY_5M:
        atr_mult, rr = params.intraday_stop_atr_multiple, params.intraday_reward_risk_ratio
    else:
        atr_mult, rr = params.stop_atr_multiple, params.reward_risk_ratio
    stop_distance = atr_mult * float(row["atr"])
    if direction is Direction.LONG:
        stop = round_to_tick(entry - stop_distance, params.tick_size)
        target = round_to_tick(entry + rr * (entry - stop), params.tick_size)
    else:
        stop = round_to_tick(entry + stop_distance, params.tick_size)
        target = round_to_tick(entry - rr * (stop - entry), params.tick_size)

    sign = "above" if direction is Direction.LONG else "below"
    reasons = (
        f"EMA{params.ema_fast} {'>' if direction is Direction.LONG else '<'} "
        f"EMA{params.ema_slow} trend (spread {row['ema_spread_pct']:+.2f}%)",
        f"relative volume {row['rel_volume']:.2f}x the {params.volume_baseline_bars}-bar baseline",
        f"close {row['vwap_distance_pct']:+.2f}% {sign} VWAP reference {row['vwap_ref']:.2f}",
        f"RSI {row['rsi']:.1f} inside the tradable zone",
        f"ATR {row['atr_pct']:.2f}% of price inside the tradable band",
        f"stop {stop:.2f} = {atr_mult}x ATR from entry; target {target:.2f} = {rr}R",
    )
    metrics = {
        "rel_volume": float(row["rel_volume"]),
        "ema_spread_pct": float(row["ema_spread_pct"]),
        "ema_slope_pct": float(row["ema_slope_pct"]),
        "vwap_distance_pct": float(row["vwap_distance_pct"]),
        "rsi": float(row["rsi"]),
        "atr_pct": float(row["atr_pct"]),
        "avg_daily_volume": float(row["avg_daily_volume"]),
        "day_change_pct": float(row["day_change_pct"]) if pd.notna(row["day_change_pct"]) else 0.0,
    }
    return TradeSignal(
        symbol=symbol,
        direction=direction,
        product=product,
        generated_at=timestamp,
        entry_price=entry,
        stop_loss=stop,
        target_price=target,
        score=score,
        reasons=reasons,
        metrics=metrics,
    )


def scan_latest(
    symbol: str,
    bars: pd.DataFrame,
    daily: pd.DataFrame,
    timeframe: Timeframe,
    params: StrategyParams,
    risk: RiskLimits,
    product: Product,
    allow_short: bool,
) -> ScanResult:
    """Evaluate the most recent bar of a symbol (live scan entry point).

    Raises:
        ValueError: If ``bars`` is empty.
    """
    if bars.empty:
        raise ValueError(f"{symbol}: no bars to scan")
    features = compute_feature_frame(bars, daily, timeframe, params)
    last_ts = features.index[-1].to_pydatetime()
    return evaluate_bar(
        symbol, features.iloc[-1], timeframe, params, risk, product, allow_short, last_ts
    )


def rank_results(results: Sequence[ScanResult], max_signals: int = 10) -> list[ScanResult]:
    """Return passing results ordered by score, highest first, capped at ``max_signals``."""
    passing = [r for r in results if r.passed and r.signal is not None]
    passing.sort(key=lambda r: (-r.score, r.symbol))
    return passing[:max_signals]


