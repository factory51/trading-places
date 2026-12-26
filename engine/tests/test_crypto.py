"""The second exchange: an always-open market on the same account as the first."""
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pandas as pd
import pytest
from alpaca.trading.enums import AssetClass, TimeInForce
from sqlalchemy import select

from autotrader import crypto
from autotrader.api import deps
from autotrader.api.main import app
from autotrader.brokers.alpaca_crypto import AlpacaCryptoPaperBroker, pair, utc_days
from autotrader.brokers.alpaca_paper import AlpacaPaperBroker
from autotrader.core.models import BUY, SELL, Order, OrderIntent
from autotrader.data.sources import normalise
from autotrader.db import AuditRow, ExchangeConnectionRow, FillRow, OrderRow, StrategyInstanceRow
from autotrader.exchanges.registry import ExchangeSpec, load_builtin, register
from autotrader.exchanges.schedule import AlwaysOpenSchedule
from autotrader.ledger import apply_order_update, build_slice, instance_fills
from autotrader.runner.loop import Runner
from conftest import FakeExchange, admin_client, invite_user, seed

PAIRS = ("BTC/USD", "ETH/USD")
# Saturday 2024-06-15, 00:20 UTC: stock markets are shut, crypto is not.
SAT = datetime(2024, 6, 15, 0, 20, tzinfo=timezone.utc)


# --- registry and schedule -------------------------------------------------------
def test_both_alpaca_exchanges_are_registered():
    specs = load_builtin()
    stocks, coins = specs["alpaca_paper"], specs["alpaca_crypto_paper"]
    assert coins.paper and isinstance(coins.schedule, AlwaysOpenSchedule) and coins.currency == "USD"
    assert coins.account_group == stocks.account_group == "alpaca_paper"  # one account, two views
    assert coins.fee_tolerance > 0 and stocks.fee_tolerance == 0
    public = coins.public()
    assert public["always_open"] is True and stocks.public()["always_open"] is False
    assert public["default_symbols"] == ["BTC/USD", "ETH/USD"] and "BTC/USD" in public["symbol_hint"]
    assert [f["name"] for f in public["fields"]] == ["key", "secret"]
    with pytest.raises(ValueError):
        register(ExchangeSpec(**{**coins.__dict__, "id": "live_thing", "paper": False}))
    assert "live_thing" not in specs


def test_always_open_schedule_trades_once_per_utc_day_after_the_bar_closes():
    s = AlwaysOpenSchedule("00:15")
    assert s.check(SAT.replace(minute=10), broker=None) == (True, None)  # yesterday's bar may not be published yet
    assert s.check(SAT, broker=None) == (True, date(2024, 6, 15))
    assert s.check(SAT.replace(hour=23, minute=59), broker=None) == (True, date(2024, 6, 15))
    new_york_evening = datetime(2024, 6, 15, 20, 30, tzinfo=timezone(timedelta(hours=-4)))  # already the 16th in UTC
    assert s.check(new_york_evening, broker=None) == (True, date(2024, 6, 16))
    assert s.day_start(SAT) == datetime(2024, 6, 15, tzinfo=timezone.utc)


def test_crypto_bars_keep_their_utc_date():
    idx = pd.to_datetime(["2024-06-14 00:00", "2024-06-15 00:00"], utc=True)
    df = pd.DataFrame({"open": 1.0, "high": 2.0, "low": 0.5, "close": [10.0, 11.0], "volume": 3.0, "vwap": 1.0}, index=idx)
    assert list(utc_days(df).index) == [pd.Timestamp("2024-06-14"), pd.Timestamp("2024-06-15")]
    assert list(normalise(df).index)[0] == pd.Timestamp("2024-06-13")  # the stock rule would file them a day early
    assert pair("BTCUSD") == "BTC/USD" and pair("ETH/USD") == "ETH/USD" and pair("SPY") == "SPY"


# --- the adapter, against a stand-in for Alpaca's client ----------------------------
class FakeAlpaca:
    def __init__(self):
        self.submitted, self.cancelled = [], []
        self.open = [SimpleNamespace(id="o1", asset_class=AssetClass.US_EQUITY), SimpleNamespace(id="o2", asset_class=AssetClass.CRYPTO),
                     SimpleNamespace(id="o3", asset_class=AssetClass.CRYPTO)]

    def get_all_positions(self):
        return [SimpleNamespace(symbol="SPY", asset_class=AssetClass.US_EQUITY, qty="2", avg_entry_price="500", market_value="1010"),
                SimpleNamespace(symbol="BTCUSD", asset_class=AssetClass.CRYPTO, qty="0.01", avg_entry_price="50000", market_value="510")]

    def get_orders(self, request):
        return self.open

    def cancel_order_by_id(self, order_id):
        self.cancelled.append(order_id)

    def get_order_by_client_id(self, client_id):
        from alpaca.common.exceptions import APIError
        raise APIError('{"code": 40410000, "message": "order not found"}', SimpleNamespace(response=SimpleNamespace(status_code=404)))

    def submit_order(self, request):
        self.submitted.append(request)
        return SimpleNamespace(client_order_id=request.client_order_id, symbol=request.symbol, side=request.side, qty=request.qty,
                               status=SimpleNamespace(value="accepted"), filled_qty=0, filled_avg_price=None, id="x", submitted_at=None)


def adapter(cls):
    broker = cls.__new__(cls)  # no network: the real client is never built
    broker.client = FakeAlpaca()
    return broker


def test_each_alpaca_adapter_sees_and_cancels_only_its_own_kind():
    coins, stocks = adapter(AlpacaCryptoPaperBroker), adapter(AlpacaPaperBroker)
    assert {s: p.qty for s, p in coins.get_positions().items()} == {"BTC/USD": 0.01}
    assert {s: p.qty for s, p in stocks.get_positions().items()} == {"SPY": 2.0}
    assert coins.cancel_all_orders() == 2 and coins.client.cancelled == ["o2", "o3"]
    assert stocks.cancel_all_orders() == 1 and stocks.client.cancelled == ["o1"]
    assert coins.is_market_open() is True

    coins.submit_order(OrderIntent("BTC/USD", BUY, 0.002, "at-20240615-i1-BTCUSD-buy"))
    stocks.submit_order(OrderIntent("SPY", SELL, 1.0, "at-20240614-i2-SPY-sell"))
    (c,), (s,) = coins.client.submitted, stocks.client.submitted
    assert (c.symbol, c.qty, c.time_in_force, c.client_order_id) == ("BTC/USD", 0.002, TimeInForce.GTC, "at-20240615-i1-BTCUSD-buy")
    assert s.time_in_force == TimeInForce.DAY


# --- the runner on an always-open exchange ---------------------------------------------
class EveryDayBars:
    """Synthetic bars that also exist at weekends, as crypto's do."""

    def __init__(self):
        from autotrader.data.sources import SyntheticBars
        self.inner = SyntheticBars(seed=5)

    def get_daily_bars(self, symbols, start, end):
        out = {}
        for s, df in self.inner.get_daily_bars(symbols, start - timedelta(days=400), end).items():
            days = pd.date_range(df.index[0], pd.Timestamp(end))
            out[s] = df.reindex(days).ffill().loc[pd.Timestamp(start):]
        return out

    def latest_price(self, symbol):
        return None


@pytest.fixture
def coins(env):
    sf, settings, _ = env
    fx = FakeExchange(id="fakecoin", symbols=PAIRS, bars=EveryDayBars(), schedule=AlwaysOpenSchedule("00:15"),
                      fee_tolerance=0.01, fee_bps=25.0, min_order_value=2.0, symbol_pattern=r"[A-Z0-9]{2,10}/USD",
                      symbol_hint="Pairs priced in US dollars", account_group="g")
    fx.closes = lambda day, symbols=PAIRS: {
        s: float(df["close"].iloc[-1]) for s, df in fx.bars.get_daily_bars(list(symbols), day - timedelta(days=20), day - timedelta(days=1)).items()}
    runner = Runner(settings, sf, {"fakecoin": fx.spec}, sleep=lambda _: None)
    return runner, sf, settings, fx


def seed_coins(sf, settings, fx, **instance):
    fx.account("kc").set_prices(fx.closes(SAT.date()))
    cid, ids = seed(sf, settings, fx, key="kc", instances=[{"symbols": list(PAIRS), **instance}])
    with sf() as db:
        db.get(ExchangeConnectionRow, cid).exchange = "fakecoin"
        db.commit()
    return cid, ids[0]


def test_runner_trades_an_always_open_exchange_at_the_weekend(coins):
    runner, sf, settings, fx = coins
    cid, iid = seed_coins(sf, settings, fx)
    broker = fx.brokers["kc"]
    broker.market_open = False  # there is no closing bell to wait for
    runner.step(SAT.replace(minute=5))
    assert not broker.orders  # before the daily bar is in
    runner.step(SAT)
    assert set(broker.get_positions()) == set(PAIRS)
    with sf() as db:
        ids = sorted(o.client_order_id for o in db.scalars(select(OrderRow)))
        assert ids == [f"at-20240615-i{iid}-BTCUSD-buy", f"at-20240615-i{iid}-ETHUSD-buy"]  # no slash sent to the exchange
        decision = db.scalar(select(AuditRow).where(AuditRow.action == "rebalance")).detail
        assert decision["last_bar"] == "2024-06-14" and set(decision["prices"]) == set(PAIRS)
    n = len(broker.orders)
    runner.step(SAT.replace(hour=12))
    runner.step(SAT.replace(hour=23, minute=59))
    assert len(broker.orders) == n  # once per UTC day
    broker.set_prices(fx.closes(date(2024, 6, 16)))
    runner.step(SAT + timedelta(days=1))  # Sunday
    with sf() as db:
        assert db.scalar(select(AuditRow).where(AuditRow.action == "rebalance").order_by(AuditRow.id.desc())).detail["bar_date"] == "2024-06-16"
        assert not db.get(ExchangeConnectionRow, cid).paused


def test_fee_taken_in_coins_is_booked_instead_of_pausing(coins):
    runner, sf, settings, fx = coins
    cid, iid = seed_coins(sf, settings, fx)
    broker = fx.brokers["kc"]
    runner.step(SAT)
    bought = broker._qty["BTC/USD"]
    broker._qty["BTC/USD"] = bought * (1 - 0.0025)  # the exchange keeps 0.25% of the coins as its fee
    runner.step(SAT + timedelta(minutes=1))
    with sf() as db:
        assert not db.get(ExchangeConnectionRow, cid).paused
        fee = db.scalar(select(FillRow).where(FillRow.kind == "fee"))
        assert fee.symbol == "BTC/USD" and fee.order_id is None and fee.qty == pytest.approx(bought * 0.0025)
        sl = build_slice(1000, instance_fills(db, iid))
        logged = db.scalar(select(AuditRow).where(AuditRow.action == "fee_booked"))
        assert logged.category == "order" and logged.instance_id == iid and logged.detail["of_holding"] == "0.250%"
    assert sl.positions["BTC/USD"].qty == pytest.approx(broker._qty["BTC/USD"])  # books match the exchange again
    assert sl.fees == pytest.approx(bought * 0.0025 * sl.positions["BTC/USD"].avg_price) and sl.realised == pytest.approx(-sl.fees)
    runner.step(SAT + timedelta(minutes=2))
    with sf() as db:
        assert len(db.scalars(select(FillRow).where(FillRow.kind == "fee")).all()) == 1  # booked once

    broker._qty["BTC/USD"] *= 0.95  # far more than any fee: that is a real mismatch
    runner.step(SAT + timedelta(minutes=3))
    with sf() as db:
        assert db.get(ExchangeConnectionRow, cid).paused
        assert len(db.scalars(select(FillRow).where(FillRow.kind == "fee")).all()) == 1


def test_fees_are_booked_once_per_fill_and_estimated_on_sells(env):
    sf, settings, fx = env
    cid, (iid,) = seed(sf, settings, fx, instances=[{}])
    with sf() as db:
        def order_row(cid_, side):
            row = OrderRow(client_order_id=cid_, trade_date=date(2024, 6, 12), strategy="x", mode="paper", symbol="AAA", side=side,
                           qty=10, status="new", filled_qty=0.0, connection_id=cid, instance_id=iid)
            db.add(row)
            db.flush()
            return row

        def update(row, filled, fee=0.0, **kw):
            return apply_order_update(db, row, Order(row.client_order_id, "AAA", row.side, 10, "partially_filled", filled, 100.0, "b", fee), **kw)

        reported = order_row("a", BUY)  # an exchange that reports the order's running fee total
        assert update(reported, 4, fee=0.4).fee == pytest.approx(0.4)
        db.flush()
        assert update(reported, 10, fee=1.0).fee == pytest.approx(0.6)  # only the new part, not the total again
        db.flush()
        assert update(reported, 10, fee=1.0) is None

        sold = order_row("b", SELL)  # an exchange that takes a cut of the proceeds without reporting it
        assert update(sold, 4, sell_fee_bps=25).fee == pytest.approx(4 * 100 * 0.0025)
        db.flush()
        assert update(sold, 10, sell_fee_bps=25).fee == pytest.approx(6 * 100 * 0.0025)
        quiet = order_row("c", BUY)
        assert update(quiet, 10, sell_fee_bps=25).fee == 0  # buys there pay in coins, booked by reconciliation
        db.commit()
        assert build_slice(1000, instance_fills(db, iid)).fees == pytest.approx(1.0 + 2.5)


# --- API rules for a second exchange on the same account --------------------------------
@pytest.fixture
def two_exchanges(env, coins):
    sf, settings, stocks = env
    _, _, _, fx = coins
    stocks_spec = ExchangeSpec(**{**stocks.spec.__dict__, "account_group": "g", "symbol_pattern": r"[A-Z]{1,5}", "symbol_hint": "Tickers"})
    shared = FakeExchange()  # one account behind both views

    def broker(creds):
        if creds.get("secret") != "good-secret":
            raise PermissionError("forbidden")
        return shared.account(creds["key"])

    registry = {"fake": ExchangeSpec(**{**stocks_spec.__dict__, "make_broker": broker}),
                "fakecoin": ExchangeSpec(**{**fx.spec.__dict__, "make_broker": broker})}
    app.dependency_overrides[deps.get_exchanges] = lambda: registry
    return invite_user(admin_client(), "a@example.test")


def connect(c, exchange, budget, key="SHARED"):
    return c.post("/api/connections", json={"exchange": exchange, "credentials": {"key": key, "secret": "good-secret"}, "budget": budget})


def test_one_account_can_be_connected_once_per_exchange_within_one_budget(two_exchanges):
    a = two_exchanges
    assert len(a.get("/api/exchanges").json()) == 2
    first = connect(a, "fake", 700)
    assert first.status_code == 200
    assert connect(a, "fake", 100).status_code == 409  # the same view twice is still refused
    over = connect(a, "fakecoin", 400)  # the account holds 1000
    assert over.status_code == 400 and "at most 300.00 is left" in over.json()["detail"]
    second = connect(a, "fakecoin", 300)
    assert second.status_code == 200 and second.json()["exchange"] == "fakecoin"
    assert a.patch(f"/api/connections/{first.json()['id']}", json={"budget": 701}).status_code == 400
    assert a.patch(f"/api/connections/{first.json()['id']}", json={"budget": 500}).status_code == 200
    assert a.patch(f"/api/connections/{second.json()['id']}", json={"budget": 500}).status_code == 200
    assert connect(a, "fakecoin", 900, key="OTHER").status_code == 200  # a different account has its own money


def test_symbols_must_belong_to_the_exchange(two_exchanges):
    a = two_exchanges
    stocks, coin = connect(a, "fake", 100).json()["id"], connect(a, "fakecoin", 100).json()["id"]
    base = {"strategy": "buy_and_hold", "allocation_pct": 0.5}
    wrong = a.post(f"/api/connections/{coin}/instances", json=base | {"symbols": ["AAA"]})
    assert wrong.status_code == 400 and "Pairs priced in US dollars" in wrong.json()["detail"]
    assert a.post(f"/api/connections/{stocks}/instances", json=base | {"symbols": ["BTC/USD"]}).status_code == 400
    ok = a.post(f"/api/connections/{coin}/instances", json=base | {"symbols": ["btc/usd", "ETH/USD"]})
    assert ok.status_code == 200 and ok.json()["symbols"] == ["BTC/USD", "ETH/USD"]
    iid = ok.json()["id"]
    assert a.patch(f"/api/instances/{iid}", json={"symbols": ["BTC/USD", "SPY"]}).status_code == 400
    assert a.patch(f"/api/instances/{iid}", json={"symbols": ["BTC/USD", "SOL/USD"]}).json()["symbols"] == ["BTC/USD", "SOL/USD"]
