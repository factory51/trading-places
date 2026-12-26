"""Slice accounting: what one strategy instance owns, worked out from its fills."""
from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .core.models import BUY, Order, Position
from .db import FillRow, OrderRow, utcnow


@dataclass
class Slice:
    allocated: float  # the instance's share of the connection's budget
    cash: float
    positions: dict[str, Position] = field(default_factory=dict)
    realised: float = 0.0
    fees: float = 0.0

    def equity(self, prices: dict[str, float]) -> float:
        return self.cash + sum(p.qty * prices.get(s, p.avg_price) for s, p in self.positions.items())

    def priced(self, prices: dict[str, float]) -> dict[str, Position]:
        return {s: Position(s, p.qty, p.avg_price, p.qty * prices.get(s, p.avg_price)) for s, p in self.positions.items()}


def build_slice(allocated: float, fills) -> Slice:
    """Replay fills in order. Slice equity = allocated + realised and unrealised profit."""
    cash, realised, fees = float(allocated), 0.0, 0.0
    qty: dict[str, float] = {}
    avg: dict[str, float] = {}
    for f in fills:
        held = qty.get(f.symbol, 0.0)
        fees += f.fee
        if f.side == BUY:
            cash -= f.qty * f.price + f.fee
            avg[f.symbol] = (held * avg.get(f.symbol, 0.0) + f.qty * f.price) / (held + f.qty)
            qty[f.symbol] = held + f.qty
        else:
            cash += f.qty * f.price - f.fee
            realised += (f.price - avg.get(f.symbol, f.price)) * f.qty - f.fee
            if getattr(f, "kind", "trade") == "fee":
                fees += avg.get(f.symbol, 0.0) * f.qty  # coins the exchange kept, at what they cost
            qty[f.symbol] = held - f.qty
            if qty[f.symbol] <= 1e-9:
                qty.pop(f.symbol)
                avg.pop(f.symbol, None)
    positions = {s: Position(s, q, avg[s]) for s, q in qty.items()}
    return Slice(allocated=float(allocated), cash=cash, positions=positions, realised=realised, fees=fees)


def held_since(fills) -> dict:
    """The day each current holding was opened: its first purchase since it was last at zero."""
    qty: dict[str, float] = {}
    opened: dict = {}
    for f in fills:
        held = qty.get(f.symbol, 0.0)
        if f.side == BUY:
            if held <= 1e-9:
                opened[f.symbol] = f.ts.date()
            qty[f.symbol] = held + f.qty
        else:
            qty[f.symbol] = held - f.qty
            if qty[f.symbol] <= 1e-9:
                qty.pop(f.symbol)
                opened.pop(f.symbol, None)
    return opened


def instance_fills(db: Session, instance_id: int) -> list[FillRow]:
    return list(db.scalars(select(FillRow).where(FillRow.instance_id == instance_id).order_by(FillRow.id)))


def apply_order_update(db: Session, row: OrderRow, order: Order, sell_fee_bps: float = 0.0) -> FillRow | None:
    """Copy the broker's view of an order onto our row, and add a fill for any
    quantity executed since we last looked.

    The fill's fee is whatever part of the order's reported fee has not been
    booked yet, plus, on sells, an estimate for exchanges that take a cut of
    the proceeds without reporting it on the order."""
    new_qty = order.filled_qty or 0.0
    old_qty = row.filled_qty or 0.0
    fill = None
    if new_qty > old_qty + 1e-12 and order.filled_avg_price and row.instance_id is not None:
        delta = new_qty - old_qty
        old_value = old_qty * (row.filled_avg_price or 0.0)
        price = (new_qty * order.filled_avg_price - old_value) / delta
        booked = db.scalar(select(func.coalesce(func.sum(FillRow.fee), 0.0)).where(FillRow.order_id == row.id)) or 0.0
        fee = max(0.0, (order.fee or 0.0) - booked) if order.fee else 0.0
        if row.side != BUY and not order.fee:
            fee = delta * price * sell_fee_bps / 10_000
        fill = FillRow(order_id=row.id, instance_id=row.instance_id, connection_id=row.connection_id,
                       symbol=row.symbol, side=row.side, qty=delta, price=price, fee=fee, ts=utcnow())
        db.add(fill)
    row.broker_order_id = order.broker_order_id
    row.status = order.status
    row.filled_qty = new_qty
    row.filled_avg_price = order.filled_avg_price
    return fill
