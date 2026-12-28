from __future__ import annotations

from datetime import date, datetime, time, timezone

import pandas as pd
from alpaca.data.historical import CryptoHistoricalDataClient
from alpaca.data.requests import CryptoBarsRequest, CryptoLatestTradeRequest
from alpaca.data.timeframe import TimeFrame
from alpaca.trading.enums import AssetClass, TimeInForce

from ..core.broker import BarSource
from ..data.sources import COLUMNS
from .alpaca_paper import AlpacaPaperBroker, _require

QUOTE = "USD"


def pair(symbol: str) -> str:
    """Alpaca reports a crypto position as BTCUSD but trades and prices it as BTC/USD."""
    if "/" in symbol or not symbol.endswith(QUOTE):
        return symbol
    return f"{symbol[:-len(QUOTE)]}/{QUOTE}"


class AlpacaCryptoPaperBroker(AlpacaPaperBroker):
    """The crypto side of an Alpaca paper account: same keys and cash as the
    stock side, different assets, and a market that never closes."""

    ASSET_CLASSES = frozenset({AssetClass.CRYPTO})
    TIME_IN_FORCE = TimeInForce.GTC  # crypto orders cannot be day orders

    def is_market_open(self) -> bool:
        return True

    @staticmethod
    def _symbol(symbol: str) -> str:
        return pair(symbol)


class AlpacaCryptoBars(BarSource):
    """Daily crypto bars, which run from midnight to midnight UTC."""

    def __init__(self, key: str, secret: str):
        _require(key, secret)
        self.client = CryptoHistoricalDataClient(key, secret)

    def get_daily_bars(self, symbols, start: date, end: date):
        req = CryptoBarsRequest(
            symbol_or_symbols=list(symbols), timeframe=TimeFrame.Day,
            start=datetime.combine(start, time(0), tzinfo=timezone.utc),
            end=min(datetime.combine(end, time(23, 59), tzinfo=timezone.utc), datetime.now(timezone.utc)),
        )
        df = self.client.get_crypto_bars(req).df
        out = {}
        for s in symbols:
            if df.empty or s not in df.index.get_level_values(0):
                raise RuntimeError(f"no bars returned for {s}")
            out[s] = utc_days(df.xs(s, level=0))
        return out

    def get_bars(self, symbols, start, end, timeframe="1h"):
        if timeframe != "1h":
            raise NotImplementedError(f"no {timeframe} bars")
        utc = lambda t: t.replace(tzinfo=timezone.utc) if t.tzinfo is None else t.astimezone(timezone.utc)  # noqa: E731
        req = CryptoBarsRequest(symbol_or_symbols=list(symbols), timeframe=TimeFrame.Hour,
                                start=utc(start), end=min(utc(end), datetime.now(timezone.utc)))
        df = self.client.get_crypto_bars(req).df
        out = {}
        for s in symbols:
            if df.empty or s not in df.index.get_level_values(0):
                raise RuntimeError(f"no bars returned for {s}")
            out[s] = utc_times(df.xs(s, level=0))
        return out

    def latest_price(self, symbol):
        trade = self.client.get_crypto_latest_trade(CryptoLatestTradeRequest(symbol_or_symbols=symbol)).get(symbol)
        return float(trade.price) if trade else None


def utc_days(df: pd.DataFrame) -> pd.DataFrame:
    """Naive, sorted date index where each date is the UTC day the bar covers."""
    df = df.copy()
    idx = pd.to_datetime(df.index)
    if idx.tz is not None:
        idx = idx.tz_convert("UTC").tz_localize(None)
    df.index = idx.normalize()
    df.index.name = "date"
    df = df[~df.index.duplicated(keep="last")].sort_index()
    return df[COLUMNS].astype(float)


def utc_times(df: pd.DataFrame) -> pd.DataFrame:
    """Naive, sorted index of the UTC time each bar starts."""
    df = df.copy()
    idx = pd.to_datetime(df.index)
    if idx.tz is not None:
        idx = idx.tz_convert("UTC").tz_localize(None)
    df.index = idx
    df.index.name = "date"
    df = df[~df.index.duplicated(keep="last")].sort_index()
    return df[COLUMNS].astype(float)
