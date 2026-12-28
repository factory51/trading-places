"""Trading every hour on an exchange that never closes."""
import math
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest
from sqlalchemy import select

from autotrader.api import deps
from autotrader.api.main import app
from autotrader.db import AuditRow, ExchangeConnectionRow, InstanceRunRow, OrderRow
from autotrader.exchanges.schedule import AlwaysOpenSchedule
from autotrader.runner.loop import Bar, Runner
from autotrader.strategies.library import make_strategy
from conftest import FakeExchange, admin_client, invite_user, seed

PAIRS = ("BTC/USD", "ETH/USD")
SAT = datetime(2024, 6, 15, 0, 20, tzinfo=timezone.utc)  # a Saturday


class Bars:
    """Prices that are a fixed function of time, by the hour and by the day."""

    @staticmethod
    def price(symbol, ts):
        h = ts.value / 3.6e12
        base = 100.0 if symbol.startswith("BTC") else 40.0
        return base * (1 + 0.05 * math.sin(h / 17) + 0.03 * math.sin(h / 5 + len(symbol)))

    def _frame(self, symbol, index):
        close = [self.price(symbol, t) for t in index]
        return pd.DataFrame({"open": close, "high": close, "low": close, "close": close, "volume": 1.0}, index=index)

    def get_bars(self, symbols, start, end, timeframe="1h"):
        assert timeframe == "1h"
        naive = lambda t: pd.Timestamp(t).tz_localize(None) if pd.Timestamp(t).tzinfo else pd.Timestamp(t)  # noqa: E731
        return {s: self._frame(s, pd.date_range(naive(start).ceil("h"), naive(end), freq="h")) for s in symbols}

    def get_daily_bars(self, symbols, start, end):
        return {s: self._frame(s, pd.date_range(pd.Timestamp(start), pd.Timestamp(end), freq="D")) for s in symbols}

    def latest_price(self, symbol):
        return None


def coin_exchange():
    return FakeExchange(id="fakecoin", symbols=PAIRS, bars=Bars(), schedule=AlwaysOpenSchedule("00:15"), timeframes=("1d", "1h"),
                        symbol_pattern=r"[A-Z0-9]{2,10}/USD", symbol_hint="Pairs priced in US dollars")


def test_the_hour_becomes_tradable_two_minutes_in():
    s = AlwaysOpenSchedule("00:15")
    assert s.hour_bar(SAT.replace(hour=5, minute=1)) is None  # the last hour's bar may not be out yet
    assert s.hour_bar(SAT.replace(hour=5, minute=2)) == datetime(2024, 6, 15, 5, tzinfo=timezone.utc)
    paris = datetime(2024, 6, 15, 7, 30, tzinfo=timezone(timedelta(hours=2)))
    assert s.hour_bar(paris) == datetime(2024, 6, 15, 5, tzinfo=timezone.utc)
    hourly, daily = Bar(SAT.date(), 6, pd.Timestamp("2024-06-15 05:00"), "1h"), Bar(SAT.date(), 0, pd.Timestamp("2024-06-15"), "1d")
    assert (hourly.key, hourly.label) == ("20240615h05", "2024-06-15 05:00 UTC") and (daily.key, daily.label) == ("20240615", "2024-06-15")


def test_runner_trades_an_hourly_strategy_once_per_hour(env):
    sf, settings, _ = env
    fx = coin_exchange()
    fx.account("kc").set_prices({s: Bars.price(s, pd.Timestamp("2024-06-14 23:00")) for s in PAIRS})
    cid, (hourly, daily) = seed(sf, settings, fx, key="kc", instances=[
        {"name": "fast", "symbols": list(PAIRS), "allocation_pct": 0.4, "timeframe": "1h",
         "strategy": "mean_reversion", "params": {"window": 12, "entry_z": 0.5}},
        {"name": "slow", "symbols": list(PAIRS), "allocation_pct": 0.4}])
    with sf() as db:
        db.get(ExchangeConnectionRow, cid).exchange = "fakecoin"
        db.commit()
    broker = fx.brokers["kc"]
    runner = Runner(settings, sf, {"fakecoin": fx.spec}, sleep=lambda _: None)

    def runs(iid):
        with sf() as db:
            return [(str(r.bar_date), r.slot, r.status) for r in db.scalars(select(InstanceRunRow).where(InstanceRunRow.instance_id == iid).order_by(InstanceRunRow.id))]

    runner.step(SAT)  # 00:20: the hourly one for hour 0, the daily one for the day
    assert runs(hourly) == [("2024-06-15", 1, "done")] and runs(daily) == [("2024-06-15", 0, "done")]
    runner.step(SAT.replace(minute=50))
    runner.step(SAT.replace(hour=1, minute=1))  # too early in the new hour
    assert len(runs(hourly)) == 1
    for h in range(1, 30):  # every hour into Sunday
        now = SAT.replace(minute=3) + timedelta(hours=h)
        broker.set_prices({s: Bars.price(s, pd.Timestamp(now.replace(tzinfo=None))) for s in PAIRS})
        runner.step(now)
        runner.step(now + timedelta(minutes=20))
    hourly_runs = runs(hourly)
    assert len(hourly_runs) == 30 and all(status == "done" for _, _, status in hourly_runs)
    assert hourly_runs[23:25] == [("2024-06-15", 24, "done"), ("2024-06-16", 1, "done")]  # 23:00, then midnight
    assert runs(daily) == [("2024-06-15", 0, "done"), ("2024-06-16", 0, "done")]  # still once a day

    with sf() as db:
        orders = list(db.scalars(select(OrderRow).where(OrderRow.instance_id == hourly).order_by(OrderRow.id)))
        ids = [o.client_order_id for o in orders]
        assert len(ids) == len(set(ids)) >= 2 and {o.side for o in orders} == {"buy", "sell"}  # it bought dips and sold them back
        assert all(i.startswith(("at-20240615h", "at-20240616h")) and f"-i{hourly}-" in i for i in ids)
        assert all("h" not in o.client_order_id.split("-")[1] for o in db.scalars(select(OrderRow).where(OrderRow.instance_id == daily)))
        first = db.scalar(select(AuditRow).where(AuditRow.action == "rebalance", AuditRow.instance_id == hourly).order_by(AuditRow.id)).detail
        assert (first["timeframe"], first["bar"], first["last_bar"]) == ("1h", "2024-06-15 00:00 UTC", "2024-06-14 23:00")
        assert "12-hour average" in first["reasons"]["BTC/USD"]
        slow = db.scalar(select(AuditRow).where(AuditRow.action == "rebalance", AuditRow.instance_id == daily).order_by(AuditRow.id)).detail
        assert slow["timeframe"] == "1d" and slow["last_bar"] == "2024-06-14"
        assert not db.get(ExchangeConnectionRow, cid).paused


def test_strategy_wording_follows_the_timeframe():
    assert make_strategy("ma_trend", "1h", window=50).unit == "hour" and make_strategy("ma_trend", window=50).unit == "day"


@pytest.fixture
def api(env):
    _, _, stocks = env
    fx = coin_exchange()
    app.dependency_overrides[deps.get_exchanges] = lambda: {"fake": stocks.spec, "fakecoin": fx.spec}
    a = invite_user(admin_client(), "a@example.test")
    connect = lambda ex, key: a.post("/api/connections", json={"exchange": ex, "credentials": {"key": key, "secret": "good-secret"}, "budget": 500}).json()["id"]  # noqa: E731
    return a, connect("fake", "KS"), connect("fakecoin", "KC")


def test_hourly_is_offered_only_where_the_exchange_never_closes(api):
    a, stocks, coins = api
    by_id = {x["id"]: x for x in a.get("/api/exchanges").json()}
    assert by_id["fakecoin"]["timeframes"] == ["1d", "1h"] and by_id["fake"]["timeframes"] == ["1d"]
    base = {"strategy": "buy_and_hold", "allocation_pct": 0.3}
    refused = a.post(f"/api/connections/{stocks}/instances", json=base | {"symbols": ["AAA"], "timeframe": "1h"})
    assert refused.status_code == 400 and "once a day" in refused.json()["detail"]
    assert a.post(f"/api/connections/{coins}/instances", json=base | {"symbols": ["BTC/USD"], "timeframe": "5m"}).status_code == 400
    daily = a.post(f"/api/connections/{coins}/instances", json=base | {"symbols": ["BTC/USD"]}).json()
    assert daily["timeframe"] == "1d"
    assert a.patch(f"/api/instances/{daily['id']}", json={"max_orders_per_day": 100}).status_code == 400  # the daily ceiling is 20
    hourly = a.post(f"/api/connections/{coins}/instances", json=base | {"symbols": ["BTC/USD"], "timeframe": "1h", "max_orders_per_day": 100})
    assert hourly.status_code == 200 and hourly.json()["timeframe"] == "1h" and hourly.json()["max_orders_per_day"] == 100
    assert a.patch(f"/api/instances/{hourly.json()['id']}", json={"max_orders_per_day": 481}).status_code == 400  # 24 x 20
    switched = a.patch(f"/api/instances/{daily['id']}", json={"timeframe": "1h"}).json()
    assert switched["timeframe"] == "1h"
    assert a.get("/api/strategies").json()["hourly_order_factor"] == 24


def test_hourly_backtest(api):
    a, stocks, coins = api
    body = {"strategy": "mean_reversion", "params": {"window": 12, "entry_z": 0.5}, "symbols": list(PAIRS), "allocation_pct": 0.5,
            "years": 0.25, "timeframe": "1h"}
    r = a.post(f"/api/connections/{coins}/backtest", json=body)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["timeframe"] == "1h" and 2000 < out["days"] < 2300  # about 91 days of hours
    assert out["trades"] > 20 and "T" in out["points"][1][0] and "T" in out["last_trades"][-1]["date"]
    assert out["points"][0][1] == pytest.approx(250, abs=0.01) and len(out["points"]) <= 402
    assert -1 < out["strategy"]["cagr"] < 50  # a yearly figure from a quarter of hourly bars, not 24 times too large
    assert a.post(f"/api/connections/{coins}/backtest", json=body | {"years": 3}).status_code == 400
    assert a.post(f"/api/connections/{stocks}/backtest", json=body | {"symbols": ["AAA"]}).status_code == 400
    daily = a.post(f"/api/connections/{coins}/backtest", json=body | {"timeframe": "1d", "years": 1})
    assert daily.status_code == 200 and daily.json()["timeframe"] == "1d" and "T" not in daily.json()["points"][1][0]
