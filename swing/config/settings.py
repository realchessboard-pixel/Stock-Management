"""Run-mode and capital settings.

Defaults are the safe ones: PAPER mode, live trading disabled, no broker
credentials read. Live trading needs three things at once (see
``Settings.live_orders_allowed``) and the broker connector is not built yet.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Mapping, Optional

PACKAGE_DIR = Path(__file__).resolve().parent.parent
CONFIG_DIR = PACKAGE_DIR / "config"
DEFAULT_DATA_DIR = PACKAGE_DIR / "data_store"

DEFAULT_CAPITAL_INR = 50_000.0
LIVE_CONFIRMATION_PHRASE = "I_ACCEPT_LIVE_ORDER_RISK"


class Mode(str, Enum):
    BACKTEST = "BACKTEST"
    PAPER = "PAPER"
    LIVE = "LIVE"


@dataclass(frozen=True)
class Settings:
    capital: float = DEFAULT_CAPITAL_INR
    mode: Mode = Mode.PAPER
    live_trading_enabled: bool = False
    live_confirmation: str = ""
    data_dir: Path = DEFAULT_DATA_DIR
    holidays_file: Path = CONFIG_DIR / "nse_holidays.csv"
    universe_file: Path = CONFIG_DIR / "nifty50_universe.csv"

    @property
    def cache_db(self) -> Path:
        return self.data_dir / "market_data.db"

    @property
    def live_orders_allowed(self) -> bool:
        """LIVE requires mode=LIVE, the config flag, and the exact phrase.

        Even when this returns True, every order still needs manual approval
        (enforced in the execution phase, not here).
        """
        return (
            self.mode is Mode.LIVE
            and self.live_trading_enabled
            and self.live_confirmation == LIVE_CONFIRMATION_PHRASE
        )


def load_settings(env: Optional[Mapping[str, str]] = None) -> Settings:
    import os

    env = os.environ if env is None else env

    def _flag(name: str, default: bool) -> bool:
        raw = env.get(name)
        if raw is None or raw.strip() == "":
            return default
        value = raw.strip().lower()
        if value in {"1", "true", "yes", "on"}:
            return True
        if value in {"0", "false", "no", "off"}:
            return False
        raise ValueError(f"{name} must be true/false, got {raw!r}")

    mode_raw = env.get("SWING_MODE", Mode.PAPER.value).strip().upper()
    try:
        mode = Mode(mode_raw)
    except ValueError as exc:
        raise ValueError(f"SWING_MODE must be one of BACKTEST, PAPER, LIVE; got {mode_raw!r}") from exc

    capital_raw = env.get("SWING_CAPITAL", "")
    capital = float(capital_raw) if capital_raw.strip() else DEFAULT_CAPITAL_INR
    if capital <= 0:
        raise ValueError("SWING_CAPITAL must be positive")

    data_dir = Path(env.get("SWING_DATA_DIR", str(DEFAULT_DATA_DIR)))
    return Settings(
        capital=capital,
        mode=mode,
        live_trading_enabled=_flag("LIVE_TRADING_ENABLED", False),
        live_confirmation=env.get("LIVE_CONFIRMATION", ""),
        data_dir=data_dir,
    )
