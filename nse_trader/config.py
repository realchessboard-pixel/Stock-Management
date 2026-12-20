"""Central configuration for the NSE equity trading system.

Every tunable value lives here. Defaults are conservative and match the
brief: 30,000 INR capital, paper trading on, live trading off. Values can be
overridden with environment variables (see ``.env.example``) through
:func:`load_settings`.

The cost schedules are *reference* rates for NSE equity as published for
FY 2025-26. Exchange, regulator and broker rates change from time to time, so
verify them against your contract note before relying on P&L figures.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import date, datetime, time
from enum import Enum
from pathlib import Path
from typing import Mapping, Optional
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

# --- Mode flags (spec defaults) ---------------------------------------------
DEFAULT_CAPITAL: float = 30_000.0
PAPER_MODE: bool = True
LIVE_TRADING_ENABLED: bool = False
# Extra guard: live orders additionally need this exact phrase in the env.
LIVE_CONFIRMATION_PHRASE: str = "I_ACCEPT_LIVE_ORDER_RISK"

DEFAULT_DATA_DIR: Path = Path("data")


class Direction(str, Enum):
    """Trade direction."""

    LONG = "LONG"
    SHORT = "SHORT"


class Product(str, Enum):
    """Indian equity product type, which determines the cost schedule."""

    INTRADAY = "INTRADAY"  # Groww/NSE MIS: square off same day, shorting allowed
    DELIVERY = "DELIVERY"  # Groww/NSE CNC: held overnight, long only


class Timeframe(str, Enum):
    """Bar size used by data providers and the scanner."""

    DAILY = "1d"
    INTRADAY_5M = "5m"


@dataclass(frozen=True)
class Instrument:
    """A tradable equity with both data-provider and broker identifiers."""

    symbol: str  # Clean NSE/Groww trading symbol, e.g. "RELIANCE"
    yahoo_ticker: str  # yfinance ticker, e.g. "RELIANCE.NS"


# Reference universe of liquid large caps, drawn from the Nifty 50. It contains
# 52 names and is not guaranteed to match NSE's current index file, because
# membership changes. Refresh it from NSE, or set NSE_WATCHLIST in .env. Yahoo
# tickers follow "<SYMBOL>.NS"; exceptions go in NIFTY50_OVERRIDES.
NIFTY50_SYMBOLS: tuple[str, ...] = (
    "ADANIENT", "ADANIPORTS", "APOLLOHOSP", "ASIANPAINT", "AXISBANK",
    "BAJAJ-AUTO", "BAJFINANCE", "BAJAJFINSV", "BEL", "BHARTIARTL",
    "BPCL", "BRITANNIA", "CIPLA", "COALINDIA", "DRREDDY",
    "EICHERMOT", "ETERNAL", "GRASIM", "HCLTECH", "HDFCBANK",
    "HDFCLIFE", "HEROMOTOCO", "HINDALCO", "HINDUNILVR", "ICICIBANK",
    "INDUSINDBK", "INFY", "ITC", "JIOFIN", "JSWSTEEL",
    "KOTAKBANK", "LT", "M&M", "MARUTI", "NESTLEIND",
    "NTPC", "ONGC", "POWERGRID", "RELIANCE", "SBILIFE",
    "SBIN", "SHRIRAMFIN", "SUNPHARMA", "TATACONSUM", "TATAMOTORS",
    "TATASTEEL", "TCS", "TECHM", "TITAN", "TRENT",
    "ULTRACEMCO", "WIPRO",
)

# Symbols whose Yahoo ticker does not follow the plain "<SYMBOL>.NS" rule.
NIFTY50_OVERRIDES: Mapping[str, str] = {
    "M&M": "M&M.NS",  # verify on first fetch; yfinance accepts the raw ticker string
}


def build_instruments(symbols: tuple[str, ...]) -> tuple[Instrument, ...]:
    """Map clean trading symbols to Instrument objects with Yahoo tickers."""
    return tuple(
        Instrument(symbol=s, yahoo_ticker=NIFTY50_OVERRIDES.get(s, f"{s}.NS"))
        for s in symbols
    )


@dataclass(frozen=True)
class CostSchedule:
    """Per-product transaction charges. All percentages are fractions (0.001 = 0.1%)."""

    product: Product
    brokerage_pct: float  # Brokerage as a fraction of turnover
    brokerage_cap: float  # Per-order cap in INR (0 = no cap)
    stt_buy_pct: float  # Securities Transaction Tax on buy side
    stt_sell_pct: float  # Securities Transaction Tax on sell side
    exchange_txn_pct: float  # NSE transaction charge on turnover
    sebi_fee_pct: float  # SEBI turnover fee (Rs 10 per crore)
    stamp_duty_buy_pct: float  # Stamp duty, buy side only
    dp_charge_per_sell: float  # Depository charge per scrip per sell day (pre-GST)
    gst_pct: float  # GST on brokerage, exchange, SEBI and DP charges
    slippage_pct: float  # Assumed adverse fill slippage for paper trading


def default_cost_schedules() -> dict[Product, CostSchedule]:
    """Reference Indian equity cost schedules for intraday and delivery trades."""
    intraday = CostSchedule(
        product=Product.INTRADAY,
        brokerage_pct=0.001,  # 0.1% or Rs 20 per order, whichever is lower
        brokerage_cap=20.0,
        stt_buy_pct=0.0,
        stt_sell_pct=0.00025,  # 0.025% sell side
        exchange_txn_pct=0.0000297,
        sebi_fee_pct=0.000001,  # Rs 10 per crore
        stamp_duty_buy_pct=0.00003,  # 0.003% buy side
        dp_charge_per_sell=0.0,  # No DP charge on intraday
        gst_pct=0.18,
        slippage_pct=0.0005,
    )
    delivery = CostSchedule(
        product=Product.DELIVERY,
        brokerage_pct=0.0,  # Zero brokerage on delivery (verify with your broker)
        brokerage_cap=0.0,
        stt_buy_pct=0.001,  # 0.1% buy side
        stt_sell_pct=0.001,  # 0.1% sell side
        exchange_txn_pct=0.0000297,
        sebi_fee_pct=0.000001,
        stamp_duty_buy_pct=0.00015,  # 0.015% buy side
        dp_charge_per_sell=13.5,  # Pre-GST depository charge per scrip per sell day
        gst_pct=0.18,
        slippage_pct=0.0005,
    )
    return {Product.INTRADAY: intraday, Product.DELIVERY: delivery}


@dataclass(frozen=True)
class RiskLimits:
    """Hard guardrails enforced by :class:`risk_manager.RiskManager`."""

    max_risk_per_trade_pct: float = 1.0  # Percent of current equity risked per trade
    max_open_positions: int = 3
    max_daily_loss_pct: float = 3.0  # Daily kill switch, percent of day-start equity
    max_position_notional_pct: float = 30.0  # Cap on position value as percent of equity
    min_avg_volume: float = 1_000_000.0  # 20-session average daily volume (shares)
    min_price: float = 50.0  # INR
    min_net_reward_risk: float = 1.5  # Required net (after charges) reward:risk ratio
    reentry_cooldown_minutes: int = 480  # Block re-entry on a symbol after a losing exit


@dataclass(frozen=True)
class StrategyParams:
    """Indicator and signal parameters used by the scanner."""

    ema_fast: int = 9
    ema_slow: int = 21
    rsi_period: int = 14
    rsi_min: float = 45.0  # Long zone lower bound
    rsi_max: float = 70.0  # Long zone upper bound (above this is overbought)
    atr_period: int = 14
    atr_min_pct: float = 0.8  # Daily bars: below this the stock is too dead to trade
    atr_max_pct: float = 4.5  # Daily bars: above this the stock is too erratic
    intraday_atr_min_pct: float = 0.15  # 5-minute bars have much smaller ranges
    intraday_atr_max_pct: float = 1.0
    volume_recent_bars: int = 3
    volume_baseline_bars: int = 20
    min_rel_volume: float = 1.2  # Recent volume must exceed baseline by this factor
    vwap_window_bars: int = 20  # Anchored-VWAP proxy window for daily bars
    stop_atr_multiple: float = 1.5  # Daily bars
    reward_risk_ratio: float = 2.0  # Daily bars
    # Intraday brokerage (0.1% per leg) plus STT, slippage and GST is about 0.3% of
    # notional per round trip. With a 2 ATR stop (about 0.4% of price), a 3.5R target
    # is the smallest that clears the 1.5 net reward:risk gate.
    intraday_stop_atr_multiple: float = 2.0
    intraday_reward_risk_ratio: float = 3.5
    min_score: float = 55.0  # Signal threshold on the 0-100 score
    tick_size: float = 0.05  # NSE equity tick


@dataclass(frozen=True)
class SessionRules:
    """NSE cash-market session times (IST) and holidays."""

    open_time: time = time(9, 15)
    close_time: time = time(15, 30)
    intraday_squareoff: time = time(15, 15)
    intraday_entry_cutoff: time = time(14, 45)
    delivery_entry_cutoff: time = time(15, 0)
    holidays: frozenset[date] = field(default_factory=frozenset)


@dataclass(frozen=True)
class DataSettings:
    """Free market-data polling and caching behaviour."""

    cache_ttl_daily_seconds: int = 6 * 3600
    cache_ttl_intraday_seconds: int = 240
    min_request_interval_seconds: float = 1.5  # Polite throttle between Yahoo calls
    max_retries: int = 2
    history_period_daily: str = "2y"
    history_period_intraday: str = "59d"


@dataclass(frozen=True)
class Settings:
    """Fully resolved runtime configuration."""

    capital: float
    paper_mode: bool
    live_trading_enabled: bool
    live_confirmation: str
    intraday_enabled: bool
    default_product: Product
    data_dir: Path
    ledger_path: Path
    cache_path: Path
    replay_dir: Path
    instruments: tuple[Instrument, ...]
    costs: Mapping[Product, CostSchedule]
    risk: RiskLimits
    strategy: StrategyParams
    session: SessionRules
    data: DataSettings

    @property
    def live_orders_allowed(self) -> bool:
        """True only when every live-trading guard is explicitly satisfied."""
        return (
            self.live_trading_enabled
            and not self.paper_mode
            and self.live_confirmation == LIVE_CONFIRMATION_PHRASE
        )


def _get(env: Mapping[str, str], name: str, default: str) -> str:
    raw = env.get(name)
    return default if raw is None or raw.strip() == "" else raw.strip()


def _as_bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    return _get(env, name, str(default)).lower() in {"1", "true", "yes", "on"}


def _as_float(env: Mapping[str, str], name: str, default: float) -> float:
    try:
        return float(_get(env, name, str(default)))
    except ValueError as exc:
        raise ValueError(f"{name} must be a number, got {env.get(name)!r}") from exc


def _as_int(env: Mapping[str, str], name: str, default: int) -> int:
    try:
        return int(_get(env, name, str(default)))
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer, got {env.get(name)!r}") from exc


def _parse_holidays(raw: str) -> frozenset[date]:
    days: set[date] = set()
    for item in raw.split(","):
        item = item.strip()
        if item:
            days.add(datetime.strptime(item, "%Y-%m-%d").date())
    return frozenset(days)


def load_dotenv_file(path: Path) -> None:
    """Load KEY=VALUE pairs from a .env file into os.environ without overriding.

    This is a deliberately small parser so the project has no python-dotenv
    dependency. Lines starting with '#' and blank lines are ignored.
    """
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def load_settings(env: Optional[Mapping[str, str]] = None) -> Settings:
    """Resolve Settings from environment variables, falling back to module defaults.

    Args:
        env: Mapping to read from. Defaults to ``os.environ``.

    Returns:
        A fully populated, immutable Settings object.
    """
    env = os.environ if env is None else env
    data_dir = Path(_get(env, "DATA_DIR", str(DEFAULT_DATA_DIR)))
    symbols_raw = _get(env, "NSE_WATCHLIST", "")
    symbols = (
        tuple(s.strip().upper() for s in symbols_raw.split(",") if s.strip())
        if symbols_raw
        else NIFTY50_SYMBOLS
    )
    default_product = Product(_get(env, "DEFAULT_PRODUCT", Product.DELIVERY.value).upper())
    return Settings(
        capital=_as_float(env, "CAPITAL", DEFAULT_CAPITAL),
        paper_mode=_as_bool(env, "PAPER_MODE", PAPER_MODE),
        live_trading_enabled=_as_bool(env, "LIVE_TRADING_ENABLED", LIVE_TRADING_ENABLED),
        live_confirmation=_get(env, "LIVE_CONFIRMATION", ""),
        intraday_enabled=_as_bool(env, "INTRADAY_ENABLED", False),
        default_product=default_product,
        data_dir=data_dir,
        ledger_path=Path(_get(env, "LEDGER_DB", str(data_dir / "trading_system.db"))),
        cache_path=Path(_get(env, "CACHE_DB", str(data_dir / "market_cache.db"))),
        replay_dir=Path(_get(env, "REPLAY_DIR", str(data_dir / "replay"))),
        instruments=build_instruments(symbols),
        costs=default_cost_schedules(),
        risk=RiskLimits(
            max_risk_per_trade_pct=_as_float(env, "MAX_RISK_PER_TRADE_PCT", 1.0),
            max_open_positions=_as_int(env, "MAX_OPEN_POSITIONS", 3),
            max_daily_loss_pct=_as_float(env, "MAX_DAILY_LOSS_PCT", 3.0),
            max_position_notional_pct=_as_float(env, "MAX_POSITION_NOTIONAL_PCT", 30.0),
            min_avg_volume=_as_float(env, "MIN_AVG_VOLUME", 1_000_000.0),
            min_price=_as_float(env, "MIN_PRICE", 50.0),
            min_net_reward_risk=_as_float(env, "MIN_NET_REWARD_RISK", 1.5),
            reentry_cooldown_minutes=_as_int(env, "REENTRY_COOLDOWN_MINUTES", 480),
        ),
        strategy=StrategyParams(
            min_score=_as_float(env, "MIN_SIGNAL_SCORE", 55.0),
            min_rel_volume=_as_float(env, "MIN_REL_VOLUME", 1.2),
            intraday_reward_risk_ratio=_as_float(env, "INTRADAY_REWARD_RISK", 3.5),
        ),
        session=SessionRules(holidays=_parse_holidays(_get(env, "NSE_HOLIDAYS", ""))),
        data=DataSettings(),
    )
