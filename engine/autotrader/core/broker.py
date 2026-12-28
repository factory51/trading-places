from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import date

import pandas as pd

from .models import Account, Order, OrderIntent, Position


class Broker(ABC):
    """Everything the engine needs from a broker. Strategies never see this."""

    @abstractmethod
    def get_account(self) -> Account: ...

    @abstractmethod
    def get_positions(self) -> dict[str, Position]: ...

    @abstractmethod
    def submit_order(self, intent: OrderIntent) -> Order:
        """Market day order. Must be idempotent on intent.client_order_id."""

    @abstractmethod
    def get_order(self, client_order_id: str) -> Order | None: ...

    @abstractmethod
    def cancel_all_orders(self) -> int: ...

    @abstractmethod
    def is_market_open(self) -> bool: ...


class BarSource(ABC):
    """Daily bars as {symbol: DataFrame[open, high, low, close, volume]} indexed by naive date."""

    @abstractmethod
    def get_daily_bars(self, symbols: list[str], start: date, end: date) -> dict[str, pd.DataFrame]: ...

    def get_bars(self, symbols: list[str], start, end, timeframe: str = "1h") -> dict[str, pd.DataFrame]:
        """Bars shorter than a day, indexed by the naive UTC time each bar starts.
        Only sources for exchanges that list the timeframe need this."""
        raise NotImplementedError(f"{type(self).__name__} has no {timeframe} bars")

    def latest_price(self, symbol: str) -> float | None:
        """Most recent traded price, where the source can give one."""
        return None
