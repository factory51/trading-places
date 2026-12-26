from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone

from alpaca.common.exceptions import APIError
from alpaca.data.enums import Adjustment, DataFeed
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockBarsRequest, StockLatestTradeRequest
from alpaca.data.timeframe import TimeFrame
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import AssetClass, OrderSide, QueryOrderStatus, TimeInForce
from alpaca.trading.requests import GetOrdersRequest, MarketOrderRequest

from ..core.broker import BarSource, Broker
from ..core.models import BUY, Account, Order, OrderIntent, Position
from ..data.sources import normalise


def _require(key: str, secret: str) -> None:
    if not key or not secret:
        raise RuntimeError("ALPACA_PAPER_KEY and ALPACA_PAPER_SECRET are not set in .env")


class AlpacaPaperBroker(Broker):
    """Alpaca paper-trading account. `paper=True` is hard-coded: this class
    cannot reach a live account whatever keys it is given."""

    # One Alpaca account holds stocks and crypto side by side; each adapter
    # sees and cancels only its own kind, so the two can be separate connections.
    ASSET_CLASSES = frozenset({AssetClass.US_EQUITY})
    TIME_IN_FORCE = TimeInForce.DAY

    def __init__(self, key: str, secret: str):
        _require(key, secret)
        self.client = TradingClient(key, secret, paper=True)

    @staticmethod
    def _symbol(symbol: str) -> str:
        return symbol

    def get_account(self) -> Account:
        a = self.client.get_account()
        return Account(float(a.equity), float(a.cash), float(a.last_equity) if a.last_equity else None)

    def get_positions(self) -> dict[str, Position]:
        return {
            self._symbol(p.symbol): Position(self._symbol(p.symbol), float(p.qty), float(p.avg_entry_price), float(p.market_value or 0))
            for p in self.client.get_all_positions() if p.asset_class in self.ASSET_CLASSES
        }

    def submit_order(self, intent: OrderIntent) -> Order:
        existing = self.get_order(intent.client_order_id) if intent.client_order_id else None
        if existing:
            return existing
        req = MarketOrderRequest(
            symbol=intent.symbol,
            qty=intent.qty,
            side=OrderSide.BUY if intent.side == BUY else OrderSide.SELL,
            time_in_force=self.TIME_IN_FORCE,
            client_order_id=intent.client_order_id or None,
        )
        return self._to_order(self.client.submit_order(req))

    def get_order(self, client_order_id: str) -> Order | None:
        try:
            return self._to_order(self.client.get_order_by_client_id(client_order_id))
        except APIError as e:
            if e.status_code == 404:
                return None
            raise

    def cancel_all_orders(self) -> int:
        mine = [o for o in self.client.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN, limit=500))
                if o.asset_class in self.ASSET_CLASSES]
        for o in mine:
            self.client.cancel_order_by_id(o.id)
        return len(mine)

    def is_market_open(self) -> bool:
        return bool(self.client.get_clock().is_open)

    @staticmethod
    def _to_order(o) -> Order:
        return Order(
            client_order_id=o.client_order_id,
            symbol=o.symbol,
            side=o.side.value,
            qty=float(o.qty or 0),
            status=o.status.value,
            filled_qty=float(o.filled_qty or 0),
            filled_avg_price=float(o.filled_avg_price) if o.filled_avg_price else None,
            broker_order_id=str(o.id),
            submitted_at=o.submitted_at or datetime.now(timezone.utc),
        )


class AlpacaBars(BarSource):
    """Split- and dividend-adjusted daily bars from Alpaca market data."""

    def __init__(self, key: str, secret: str, feed: str = "iex"):
        _require(key, secret)
        self.client = StockHistoricalDataClient(key, secret)
        self.feed = DataFeed(feed)

    def get_daily_bars(self, symbols, start: date, end: date):
        end_dt = datetime.combine(end, time(23, 59), tzinfo=timezone.utc)
        # The free plan may only read consolidated (SIP) data older than 15 minutes.
        end_dt = min(end_dt, datetime.now(timezone.utc) - timedelta(minutes=16))
        req = StockBarsRequest(
            symbol_or_symbols=list(symbols),
            timeframe=TimeFrame.Day,
            start=datetime.combine(start, time(0), tzinfo=timezone.utc),
            end=end_dt,
            adjustment=Adjustment.ALL,
            feed=self.feed,
        )
        df = self.client.get_stock_bars(req).df
        out = {}
        for s in symbols:
            if df.empty or s not in df.index.get_level_values(0):
                raise RuntimeError(f"no bars returned for {s}")
            out[s] = normalise(df.xs(s, level=0))
        return out

    def latest_price(self, symbol):
        trades = self.client.get_stock_latest_trade(StockLatestTradeRequest(symbol_or_symbols=symbol, feed=self.feed))
        trade = trades.get(symbol)
        return float(trade.price) if trade else None
