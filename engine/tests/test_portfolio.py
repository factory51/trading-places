from datetime import timedelta

import pytest
from sqlalchemy import select

from autotrader.api import deps
from autotrader.api.main import app
from autotrader.core.models import OrderIntent
from autotrader.db import (EquitySnapshot, ExchangeConnectionRow, FillRow, InstanceRunRow, OrderRow, RunRow, SnapshotRow,
                           UserRow)
from autotrader.runner.loop import Runner
from conftest import NOW, admin_client, invite_user, seed
from test_connections import connect, INSTANCE


def test_dashboard_data_matches_the_books(env):
    sf, settings, fx = env
    admin = admin_client()
    a, b = invite_user(admin, "a@example.test"), invite_user(admin, "b@example.test")
    cid = connect(a, key="k1", budget=800).json()["id"]
    wide = {"strategy": "buy_and_hold", "max_position_pct": 0.3}
    one = a.post(f"/api/connections/{cid}/instances", json=wide | {"name": "One", "symbols": ["AAA", "BBB"], "allocation_pct": 0.25}).json()
    two = a.post(f"/api/connections/{cid}/instances", json=wide | {"name": "Two", "symbols": ["AAA", "BBB", "CCC"], "allocation_pct": 0.5}).json()
    runner = Runner(settings, sf, {"fake": fx.spec}, sleep=lambda _: None)
    runner.step(NOW)
    runner.step(NOW + timedelta(seconds=30))  # records the new holdings

    s = a.get(f"/api/connections/{cid}/summary").json()
    assert s["connection"]["budget"] == 800 and s["account"]["equity"] == pytest.approx(1000, rel=0.01)
    assert s["unallocated"] == pytest.approx(200)
    first, second = s["instances"]
    assert (first["name"], first["allocated"], second["allocated"]) == ("One", 200, 400)
    assert {p["symbol"] for p in first["positions"]} == {"AAA", "BBB"}
    assert {p["symbol"] for p in second["positions"]} == {"AAA", "BBB", "CCC"}
    for inst in (first, second):
        assert inst["equity"] == pytest.approx(inst["cash"] + sum(p["market_value"] for p in inst["positions"]))
        assert inst["profit"] == pytest.approx(inst["equity"] - inst["allocated"])
        assert all(p["price"] for p in inst["positions"])
        assert inst["last_run"]["status"] == "done"
        decision = inst["last_decision"]
        assert decision["bar_date"] == "2024-06-12" and set(decision["reasons"]) == set(decision["target_weights"]) == set(inst["symbols"])
        assert all("Always held" in r for r in decision["reasons"].values()) and len(decision["orders"]) == len(inst["symbols"])
    held = fx.brokers["k1"].get_positions()["AAA"].qty
    assert held == pytest.approx(first["positions"][0]["qty"] + second["positions"][0]["qty"])

    e = a.get(f"/api/connections/{cid}/equity?days=0").json()
    assert len(e["account"]) == 2 and len(e["benchmark"]) == 0 or len(e["account"]) == 2
    assert [i["name"] for i in e["instances"]] == ["One", "Two"] and all(len(i["points"]) == 2 for i in e["instances"])
    assert e["instances"][0]["points"][-1][1] == pytest.approx(first["equity"])
    assert e["instances"][0]["points"][-1][2] == pytest.approx(first["profit"], abs=1e-6)

    orders = a.get(f"/api/connections/{cid}/orders").json()
    assert len(orders) == 5 and {o["strategy"] for o in orders} == {"One", "Two"} and all(o["status"] == "filled" for o in orders)

    for other in (b, admin):
        for path in ("summary", "equity", "orders"):
            assert other.get(f"/api/connections/{cid}/{path}").status_code == 404


def test_long_histories_are_thinned(env):
    sf, settings, fx = env
    a = invite_user(admin_client(), "a@example.test")
    cid = connect(a, key="k1").json()["id"]
    with sf() as db:
        for i in range(1000):
            db.add(SnapshotRow(ts=NOW + timedelta(minutes=5 * i), user_id=2, connection_id=cid, instance_id=None, equity=1000 + i, cash=0))
        db.commit()
    points = a.get(f"/api/connections/{cid}/equity?days=0").json()["account"]
    assert len(points) == 400 and points[0][1] == 1000 and points[-1][1] == 1999


@pytest.fixture
def legacy(env):
    """An install that traded one paper account from .env before accounts existed."""
    sf, settings, fx = env
    app.dependency_overrides[deps.get_exchanges] = lambda: {"alpaca_paper": fx.spec}
    settings.alpaca_paper_key, settings.alpaca_paper_secret = "LEGACYKEY", "good-secret"
    settings.strategy, settings.symbols = "buy_and_hold", "AAA,BBB"
    broker = fx.account("LEGACYKEY", cash=1000)
    price = fx.closes(NOW.date())["AAA"]
    broker.submit_order(OrderIntent("AAA", "buy", 2.0, "at-20240611-buy_and_hold-AAA-buy"))
    with sf() as db:
        db.add(OrderRow(client_order_id="at-20240611-buy_and_hold-AAA-buy", trade_date=(NOW - timedelta(days=1)).date(),
                        strategy="buy_and_hold", mode="paper", symbol="AAA", side="buy", qty=2.0, status="filled",
                        filled_qty=2.0, filled_avg_price=price, created_at=NOW - timedelta(days=1)))
        db.add(OrderRow(client_order_id="at-20240611-buy_and_hold-BBB-buy", trade_date=(NOW - timedelta(days=1)).date(),
                        strategy="buy_and_hold", mode="paper", symbol="BBB", side="buy", qty=1.0, status="canceled", filled_qty=0.0))
        db.add(EquitySnapshot(ts=NOW - timedelta(days=2), equity=1000, cash=1000, benchmark_price=50))
        db.add(EquitySnapshot(ts=NOW - timedelta(days=1), equity=1001, cash=1000 - 2 * price, benchmark_price=51))
        db.add(RunRow(trade_date=NOW.date(), strategy="buy_and_hold", status="done", detail="0 sells, 1 buys, 0 rejected"))
        db.commit()
    return sf, settings, fx, broker, price


def test_import_of_the_existing_paper_account(legacy):
    sf, settings, fx, broker, price = legacy
    admin = admin_client()
    user = invite_user(admin)
    assert user.get("/api/admin/legacy").status_code == 403 and user.post("/api/admin/legacy/import", json={}).status_code == 403
    info = admin.get("/api/admin/legacy").json()
    assert info["available"] and info["orders"] == 2 and info["starting_value"] == 1000 and info["symbols"] == ["AAA", "BBB"]
    assert admin.post("/api/admin/legacy/import", json={"budget": 5000}).status_code == 400  # more than the account holds

    r = admin.post("/api/admin/legacy/import", json={})
    assert r.status_code == 200 and "good-secret" not in r.text and "LEGACYKEY" not in r.text
    body = r.json()
    assert (body["orders"], body["fills"], body["snapshots"], body["runs"]) == (2, 1, 2, 1)
    cid = body["connection"]["id"]
    assert body["connection"]["budget"] == 1000 and admin.get("/api/auth/me").json()["onboarded"] is True
    assert admin.get("/api/admin/legacy").json() == {"available": False, "reason": "already connected"}
    assert admin.post("/api/admin/legacy/import", json={}).status_code == 409

    s = admin.get(f"/api/connections/{cid}/summary").json()
    (inst,) = s["instances"]
    assert inst["strategy"] == "buy_and_hold" and inst["allocation_pct"] == 1.0 and inst["enabled"] and not inst["paused"]
    assert [(p["symbol"], p["qty"]) for p in inst["positions"]] == [("AAA", 2.0)]
    assert inst["cash"] == pytest.approx(1000 - 2 * price)  # the book matches the account
    history = admin.get(f"/api/connections/{cid}/equity?days=0").json()
    assert len(history["account"]) == 2 and [p[2] for p in history["instances"][0]["points"]] == [0, 1]
    assert len(admin.get(f"/api/connections/{cid}/orders").json()) == 2

    # The runner carries on from there: the books agree with the exchange, and
    # today, which the old runner already traded, is not traded again.
    runner = Runner(settings, sf, {"fake": fx.spec}, sleep=lambda _: None)
    before = len(broker.orders)
    runner.step(NOW)
    with sf() as db:
        assert not db.get(ExchangeConnectionRow, cid).paused
    assert len(broker.orders) == before
    broker.set_prices(fx.closes((NOW + timedelta(days=1)).date()))
    runner.step(NOW + timedelta(days=1))
    assert len(broker.orders) > before  # next day it rebalances the imported book as usual
    with sf() as db:
        assert not db.get(ExchangeConnectionRow, cid).paused


def test_nothing_to_import_without_env_keys(env):
    admin = admin_client()
    assert admin.get("/api/admin/legacy").json()["available"] is False
    assert admin.post("/api/admin/legacy/import", json={}).status_code == 409
    assert admin.get("/api/admin/system").json() == {"global_kill": False, "env_kill": False}
    admin.post("/api/admin/kill-all/on")
    assert admin.get("/api/admin/system").json()["global_kill"] is True
