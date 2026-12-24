from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

BUY = "buy"
SELL = "sell"

# Headroom on risk limits for price drift between sizing an order and checking it.
LIMIT_TOLERANCE = 1.02


@dataclass(frozen=True)
class Account:
    equity: float
    cash: float
    # Equity at the previous session close, when the broker reports it.
    last_equity: float | None = None


@dataclass(frozen=True)
class Position:
    symbol: str
    qty: float
    avg_price: float
    market_value: float = 0.0


@dataclass(frozen=True)
class OrderIntent:
    """An order we would like to place; becomes an Order once a broker accepts it."""

    symbol: str
    side: str
    qty: float
    client_order_id: str = ""


@dataclass
class Order:
    client_order_id: str
    symbol: str
    side: str
    qty: float
    status: str  # new | filled | partially_filled | canceled | rejected
    filled_qty: float = 0.0
    filled_avg_price: float | None = None
    broker_order_id: str = ""
    fee: float = 0.0
    submitted_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def is_open(self) -> bool:
        return self.status in ("new", "accepted", "pending_new", "partially_filled")
