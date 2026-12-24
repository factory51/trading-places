from __future__ import annotations

from ..core.broker import Broker
from ..core.models import BUY, SELL, Account, Order, OrderIntent, Position


class SimulatedBroker(Broker):
    """In-memory broker. Fills market orders immediately at the current price,
    moved against us by `slippage_bps`, minus `fee_bps` of the traded value.

    Long only, cash only: buys are scaled down to available cash and sells are
    clipped to the quantity held.
    """

    def __init__(self, cash: float, fee_bps: float = 0.0, slippage_bps: float = 0.0):
        self.cash = float(cash)
        self.fee_bps = fee_bps
        self.slippage_bps = slippage_bps
        self.prices: dict[str, float] = {}
        self._qty: dict[str, float] = {}
        self._avg: dict[str, float] = {}
        self.orders: dict[str, Order] = {}
        self.fees_paid = 0.0
        self.market_open = True
        self.last_equity: float | None = None
        self.cancel_calls = 0
        self._seq = 0

    def set_prices(self, prices: dict[str, float]) -> None:
        self.prices.update(prices)

    # --- Broker -------------------------------------------------------------
    def get_account(self) -> Account:
        equity = self.cash + sum(q * self.prices.get(s, self._avg[s]) for s, q in self._qty.items())
        return Account(equity=equity, cash=self.cash, last_equity=self.last_equity)

    def get_positions(self) -> dict[str, Position]:
        return {
            s: Position(s, q, self._avg[s], q * self.prices.get(s, self._avg[s]))
            for s, q in self._qty.items()
            if q > 1e-9
        }

    def submit_order(self, intent: OrderIntent) -> Order:
        self._seq += 1
        cid = intent.client_order_id or f"sim-{self._seq}"
        if cid in self.orders:
            return self.orders[cid]
        order = Order(cid, intent.symbol, intent.side, intent.qty, status="rejected", broker_order_id=cid)
        self.orders[cid] = order
        price = self.prices.get(intent.symbol)
        if not price or intent.qty <= 0:
            return order

        slip = self.slippage_bps / 1e4
        fee_rate = self.fee_bps / 1e4
        held = self._qty.get(intent.symbol, 0.0)
        if intent.side == BUY:
            fill_price = price * (1 + slip)
            qty = min(intent.qty, self.cash / (fill_price * (1 + fee_rate)))
            if qty <= 1e-9:
                return order
            fee = qty * fill_price * fee_rate
            self.cash -= qty * fill_price + fee
            self._avg[intent.symbol] = (held * self._avg.get(intent.symbol, 0.0) + qty * fill_price) / (held + qty)
            self._qty[intent.symbol] = held + qty
        elif intent.side == SELL:
            fill_price = price * (1 - slip)
            qty = min(intent.qty, held)
            if qty <= 1e-9:
                return order
            fee = qty * fill_price * fee_rate
            self.cash += qty * fill_price - fee
            self._qty[intent.symbol] = held - qty
            if self._qty[intent.symbol] <= 1e-9:
                del self._qty[intent.symbol]
                del self._avg[intent.symbol]
        else:
            return order

        self.fees_paid += fee
        order.status = "filled"
        order.filled_qty = qty
        order.filled_avg_price = fill_price
        order.fee = fee
        return order

    def get_order(self, client_order_id: str) -> Order | None:
        return self.orders.get(client_order_id)

    def cancel_all_orders(self) -> int:
        self.cancel_calls += 1
        return 0

    def is_market_open(self) -> bool:
        return self.market_open
