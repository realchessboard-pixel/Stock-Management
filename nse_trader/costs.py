"""Indian equity transaction-cost model.

Every P&L figure in this system is net of these charges. The model computes
each leg (buy or sell) separately because STT, stamp duty and DP charges are
side-specific, and GST is levied on brokerage, exchange, SEBI and DP charges.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping

from .config import CostSchedule, Direction, Product


@dataclass(frozen=True)
class ChargeBreakdown:
    """Itemised charges for one leg or a whole round trip, in INR."""

    brokerage: float = 0.0
    stt: float = 0.0
    exchange_charges: float = 0.0
    sebi_fees: float = 0.0
    stamp_duty: float = 0.0
    dp_charges: float = 0.0
    gst: float = 0.0

    @property
    def total(self) -> float:
        """Sum of all charges."""
        return round(
            self.brokerage
            + self.stt
            + self.exchange_charges
            + self.sebi_fees
            + self.stamp_duty
            + self.dp_charges
            + self.gst,
            2,
        )

    def __add__(self, other: "ChargeBreakdown") -> "ChargeBreakdown":
        return ChargeBreakdown(
            brokerage=self.brokerage + other.brokerage,
            stt=self.stt + other.stt,
            exchange_charges=self.exchange_charges + other.exchange_charges,
            sebi_fees=self.sebi_fees + other.sebi_fees,
            stamp_duty=self.stamp_duty + other.stamp_duty,
            dp_charges=self.dp_charges + other.dp_charges,
            gst=self.gst + other.gst,
        )

    def as_dict(self) -> dict[str, float]:
        """Return the breakdown as a plain dict for reporting."""
        return {
            "brokerage": round(self.brokerage, 2),
            "stt": round(self.stt, 2),
            "exchange_charges": round(self.exchange_charges, 2),
            "sebi_fees": round(self.sebi_fees, 2),
            "stamp_duty": round(self.stamp_duty, 2),
            "dp_charges": round(self.dp_charges, 2),
            "gst": round(self.gst, 2),
            "total": self.total,
        }


@dataclass(frozen=True)
class IndianCostModel:
    """Computes brokerage, statutory levies and GST for NSE equity trades.

    Args:
        schedules: Cost schedule per product, as produced by
            :func:`config.default_cost_schedules`.
    """

    schedules: Mapping[Product, CostSchedule] = field(default_factory=dict)

    def schedule(self, product: Product) -> CostSchedule:
        """Return the cost schedule for a product."""
        return self.schedules[product]

    def leg_charges(
        self, side: Direction, price: float, quantity: int, product: Product
    ) -> ChargeBreakdown:
        """Charges for a single buy or sell leg.

        Args:
            side: ``Direction.LONG`` means a buy leg; ``Direction.SHORT`` a sell leg.
            price: Execution price per share in INR.
            quantity: Number of shares.
            product: Intraday or delivery.

        Returns:
            Itemised ChargeBreakdown rounded to paise.
        """
        if price <= 0 or quantity <= 0:
            raise ValueError("price and quantity must be positive")
        sch = self.schedule(product)
        is_buy = side is Direction.LONG
        turnover = price * quantity

        brokerage = turnover * sch.brokerage_pct
        if sch.brokerage_cap > 0:
            brokerage = min(brokerage, sch.brokerage_cap)
        stt = turnover * (sch.stt_buy_pct if is_buy else sch.stt_sell_pct)
        exchange = turnover * sch.exchange_txn_pct
        sebi = turnover * sch.sebi_fee_pct
        stamp = turnover * sch.stamp_duty_buy_pct if is_buy else 0.0
        dp = 0.0 if is_buy or product is not Product.DELIVERY else sch.dp_charge_per_sell
        gst = sch.gst_pct * (brokerage + exchange + sebi + dp)

        return ChargeBreakdown(
            brokerage=round(brokerage, 2),
            stt=round(stt, 2),
            exchange_charges=round(exchange, 2),
            sebi_fees=round(sebi, 2),
            stamp_duty=round(stamp, 2),
            dp_charges=round(dp, 2),
            gst=round(gst, 2),
        )

    def trade_charges(
        self,
        direction: Direction,
        entry_price: float,
        exit_price: float,
        quantity: int,
        product: Product,
    ) -> ChargeBreakdown:
        """Total charges for a complete round trip (entry leg plus exit leg).

        A LONG trade buys on entry and sells on exit; a SHORT trade does the reverse.
        """
        entry_side = direction
        exit_side = Direction.SHORT if direction is Direction.LONG else Direction.LONG
        return self.leg_charges(entry_side, entry_price, quantity, product) + self.leg_charges(
            exit_side, exit_price, quantity, product
        )

    def gross_pnl(
        self, direction: Direction, entry_price: float, exit_price: float, quantity: int
    ) -> float:
        """Gross P&L before any charges."""
        move = exit_price - entry_price
        if direction is Direction.SHORT:
            move = -move
        return round(move * quantity, 2)

    def net_pnl(
        self,
        direction: Direction,
        entry_price: float,
        exit_price: float,
        quantity: int,
        product: Product,
    ) -> float:
        """Gross P&L minus all round-trip charges."""
        charges = self.trade_charges(direction, entry_price, exit_price, quantity, product)
        return round(self.gross_pnl(direction, entry_price, exit_price, quantity) - charges.total, 2)
