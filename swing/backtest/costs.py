"""Indian delivery-trade cost model, loaded from ``config/costs.toml``."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, fields
from pathlib import Path

BUY = "BUY"
SELL = "SELL"


@dataclass(frozen=True)
class CostSchedule:
    brokerage_per_order: float
    stt_buy_rate: float
    stt_sell_rate: float
    exchange_rate: float
    sebi_rate: float
    stamp_buy_rate: float
    dp_charge_per_sell: float
    gst_rate: float
    slippage_rate: float

    @classmethod
    def from_toml(cls, path: Path) -> "CostSchedule":
        with path.open("rb") as fh:
            data = tomllib.load(fh)
        section = data.get("delivery")
        if section is None:
            raise ValueError(f"{path.name}: missing [delivery] section")
        expected = {f.name for f in fields(cls)}
        unknown = set(section) - expected
        missing = expected - set(section)
        if unknown or missing:
            raise ValueError(f"{path.name}: unknown keys {sorted(unknown)}, missing keys {sorted(missing)}")
        values = {k: float(v) for k, v in section.items()}
        if any(v < 0 for v in values.values()):
            raise ValueError(f"{path.name}: cost rates cannot be negative")
        return cls(**values)

    def breakdown(self, side: str, notional: float) -> dict[str, float]:
        """Itemised charges for one leg. ``notional`` is price times quantity."""
        if notional < 0:
            raise ValueError("notional cannot be negative")
        side = side.upper()
        brokerage = self.brokerage_per_order if notional > 0 else 0.0
        exchange = notional * self.exchange_rate
        sebi = notional * self.sebi_rate
        if side == BUY:
            stt = notional * self.stt_buy_rate
            stamp = notional * self.stamp_buy_rate
            dp = 0.0
        elif side == SELL:
            stt = notional * self.stt_sell_rate
            stamp = 0.0
            dp = self.dp_charge_per_sell if notional > 0 else 0.0
        else:
            raise ValueError(f"side must be BUY or SELL, got {side!r}")
        gst = (brokerage + exchange + sebi + dp) * self.gst_rate
        return {
            "brokerage": brokerage,
            "exchange": exchange,
            "sebi": sebi,
            "stt": stt,
            "stamp": stamp,
            "dp": dp,
            "gst": gst,
        }

    def charges(self, side: str, notional: float) -> float:
        return sum(self.breakdown(side, notional).values())

    def slipped_buy(self, price: float) -> float:
        return price * (1.0 + self.slippage_rate)

    def slipped_sell(self, price: float) -> float:
        return price * (1.0 - self.slippage_rate)
