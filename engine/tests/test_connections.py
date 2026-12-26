from datetime import date

import pytest
from sqlalchemy import select, text

from autotrader import crypto
from autotrader.core.models import BUY
from autotrader.db import AuditRow, ExchangeConnectionRow, FillRow, OrderRow, StrategyInstanceRow, get_control
from conftest import admin_client, client, invite_user

GOOD = {"key": "PKTESTACCOUNT0001", "secret": "good-secret"}
INSTANCE = {"strategy": "ma_trend", "symbols": ["aaa", "BBB"], "allocation_pct": 0.5}


def connect(c, key=GOOD["key"], budget=600, **extra):
    return c.post("/api/connections", json={"exchange": "fake", "credentials": {"key": key, "secret": "good-secret"},
                                            "budget": budget, **extra})


@pytest.fixture
def two_users(env):
    sf, settings, fx = env
    admin = admin_client()
    return sf, settings, fx, admin, invite_user(admin, "a@example.test"), invite_user(admin, "b@example.test")


# --- onboarding and credentials ----------------------------------------------
def test_onboarding_connects_a_verified_account(two_users):
    sf, settings, fx, admin, a, _ = two_users
    assert a.get("/api/auth/me").json()["onboarded"] is False
    spec = a.get("/api/exchanges").json()[0]
    assert spec["id"] == "fake" and [f["name"] for f in spec["fields"]] == ["key", "secret"]

    bad = a.post("/api/connections", json={"exchange": "fake", "credentials": {"key": "PK1", "secret": "wrong"}})
    assert bad.status_code == 400 and "did not accept" in bad.json()["detail"]
    assert a.post("/api/connections", json={"exchange": "fake", "credentials": {"key": "PK1"}}).status_code == 400
    assert a.post("/api/connections", json={"exchange": "nope", "credentials": GOOD}).status_code == 400
    assert a.get("/api/auth/me").json()["onboarded"] is False

    r = connect(a, label="My paper account")
    assert r.status_code == 200
    body = r.json()
    assert body["budget"] == 600 and body["currency"] == "USD" and body["account_equity"] == 1000
    assert body["key_hint"] == "…0001" and body["status"] == "ok"
    assert a.get("/api/auth/me").json()["onboarded"] is True


def test_credentials_are_encrypted_and_never_come_back(two_users):
    sf, settings, fx, admin, a, _ = two_users
    r = connect(a)
    a.post(f"/api/connections/{r.json()['id']}/actions/verify")
    with sf() as db:
        stored = db.execute(text("select credentials from exchange_connections")).scalar()
        assert "good-secret" not in stored and GOOD["key"] not in stored
        assert crypto.decrypt(settings.secrets_key, stored) == GOOD
        log = " ".join(f"{x.subject} {x.detail}" for x in db.scalars(select(AuditRow)))
    everything = r.text + a.get("/api/connections").text + admin.get("/api/audit?everyone=true").text + log
    assert "good-secret" not in everything and GOOD["key"] not in everything


def test_one_exchange_account_cannot_be_connected_twice(two_users):
    *_, a, b = two_users
    assert connect(a).status_code == 200
    assert connect(a).status_code == 409
    assert connect(b).status_code == 409  # not even by somebody else
    assert connect(b, key="PKOTHER").status_code == 200


def test_budget_cannot_exceed_what_the_account_holds(two_users):
    *_, a, _ = two_users
    assert connect(a, budget=1000.01).status_code == 400
    assert connect(a, budget=-1).status_code == 400
    cid = connect(a, budget=1000).json()["id"]
    assert a.patch(f"/api/connections/{cid}", json={"budget": 5000}).status_code == 400
    assert a.patch(f"/api/connections/{cid}", json={"budget": 250.5}).json()["budget"] == 250.5


def test_replacing_keys_verifies_them_first(two_users):
    sf, settings, fx, admin, a, b = two_users
    cid = connect(a).json()["id"]
    connect(b, key="PKOTHER")
    url = f"/api/connections/{cid}/credentials"
    assert a.post(url, json={"credentials": {"key": "PKNEW", "secret": "wrong"}}).status_code == 400
    assert a.post(url, json={"credentials": {"key": "PKOTHER", "secret": "good-secret"}}).status_code == 409
    assert a.post(url, json={"credentials": {"key": "PKNEW9999", "secret": "good-secret"}}).json()["key_hint"] == "…9999"


# --- isolation ----------------------------------------------------------------
def test_users_cannot_see_or_touch_each_others_connections_or_strategies(two_users):
    sf, settings, fx, admin, a, b = two_users
    cid = connect(a).json()["id"]
    iid = a.post(f"/api/connections/{cid}/instances", json=INSTANCE).json()["id"]
    assert b.get("/api/connections").json() == []
    for other in (b, admin):  # being admin does not open other people's accounts either
        assert other.get(f"/api/connections/{cid}/instances").status_code == 404
        assert other.patch(f"/api/connections/{cid}", json={"budget": 1}).status_code == 404
        assert other.post(f"/api/connections/{cid}/credentials", json={"credentials": GOOD}).status_code == 404
        assert other.post(f"/api/connections/{cid}/instances", json=INSTANCE).status_code == 404
        assert other.patch(f"/api/instances/{iid}", json={"allocation_pct": 0.9}).status_code == 404
        for action in ("verify", "pause", "resume", "kill", "clear-kill", "remove"):
            assert other.post(f"/api/connections/{cid}/actions/{action}").status_code == 404
        for action in ("pause", "resume", "enable", "disable", "wind-down", "remove"):
            assert other.post(f"/api/instances/{iid}/actions/{action}").status_code == 404
    with sf() as db:
        conn, inst = db.get(ExchangeConnectionRow, cid), db.get(StrategyInstanceRow, iid)
        assert (conn.budget, conn.paused, conn.killed, conn.removed_at) == (600, False, False, None)
        assert (inst.allocation_pct, inst.paused, inst.enabled, inst.removed_at) == (0.5, False, True, None)
    assert [r["action"] for r in b.get("/api/audit").json()] == ["invite_accepted"]


# --- strategies ---------------------------------------------------------------
def test_strategy_rules(two_users):
    sf, settings, fx, admin, a, _ = two_users
    cid = connect(a).json()["id"]
    url = f"/api/connections/{cid}/instances"
    catalogue = a.get("/api/strategies").json()
    assert {s["id"] for s in catalogue["strategies"]} == {"buy_and_hold", "ma_trend", "mean_reversion", "rsi_pullback"}
    for item in catalogue["strategies"]:  # every strategy and every setting explains itself
        assert len(item["how"]) >= 2 and item["notes"] and all(rule["help"] for rule in item["params"].values())

    first = a.post(url, json=INSTANCE).json()
    assert first["symbols"] == ["AAA", "BBB"] and first["params"] == {"window": 200}
    assert first["max_position_pct"] == settings.max_position_pct  # defaults to the install's ceilings

    def refused(**change):
        return a.post(url, json=INSTANCE | {"allocation_pct": 0.1} | change).status_code

    assert refused(allocation_pct=0.51) == 400  # only 50% of the budget is left
    assert refused(allocation_pct=0) == 400
    assert refused(strategy="martingale") == 400
    assert refused(params={"window": 5000}) == 400
    assert refused(params={"window": "long"}) == 400
    assert refused(params={"leverage": 10}) == 400
    assert refused(symbols=[]) == 400
    assert refused(symbols=["SPY; DROP TABLE"]) == 400
    assert refused(max_position_pct=settings.max_position_pct + 0.01) == 400  # cannot loosen past the ceiling
    assert refused(max_daily_loss_pct=0.9) == 400
    assert refused(max_orders_per_day=10**6) == 400
    second = a.post(url, json=INSTANCE | {"strategy": "buy_and_hold", "max_daily_loss_pct": 0.01})
    assert second.status_code == 200 and second.json()["max_daily_loss_pct"] == 0.01

    iid = first["id"]
    assert a.patch(f"/api/instances/{iid}", json={"allocation_pct": 0.6}).status_code == 400
    assert a.patch(f"/api/instances/{iid}", json={"allocation_pct": 0.3, "params": {"window": 50}}).json()["params"] == {"window": 50}
    assert a.patch(f"/api/instances/{iid}", json={"max_drawdown_pct": 0.99}).status_code == 400
    assert len(a.get(url).json()) == 2


def test_switches_and_removal(two_users):
    sf, settings, fx, admin, a, _ = two_users
    cid = connect(a).json()["id"]
    iid = a.post(f"/api/connections/{cid}/instances", json=INSTANCE).json()["id"]

    def act(kind, id_, action):
        return a.post(f"/api/{kind}/{id_}/actions/{action}")

    assert act("instances", iid, "pause").json()["paused"] is True
    assert act("instances", iid, "resume").json()["paused"] is False
    assert act("instances", iid, "wind-down").json()["wind_down"] is True
    assert act("instances", iid, "disable").json()["enabled"] is False
    assert act("instances", iid, "explode").status_code == 404
    assert act("connections", cid, "kill").json()["killed"] is True
    after = act("connections", cid, "clear-kill").json()
    assert after["killed"] is False and after["paused"] is True  # comes back paused, on purpose
    assert act("connections", cid, "resume").json()["paused"] is False

    with sf() as db:  # the strategy now owns shares
        order = OrderRow(client_order_id="x", trade_date=date(2024, 6, 12), strategy="ma_trend",
                         mode="paper", symbol="AAA", side=BUY, qty=1, status="filled", filled_qty=1, connection_id=cid, instance_id=iid)
        db.add(order)
        db.flush()
        db.add(FillRow(order_id=order.id, instance_id=iid, connection_id=cid, symbol="AAA", side=BUY, qty=1, price=100))
        db.commit()
    assert act("instances", iid, "remove").status_code == 409
    assert act("connections", cid, "remove").status_code == 409
    with sf() as db:
        db.execute(text("delete from fills"))
        db.commit()
    assert act("connections", cid, "remove").status_code == 200
    assert a.get("/api/connections").json() == [] and a.get("/api/auth/me").json()["onboarded"] is False
    assert connect(a).status_code == 200  # the account can be connected again afterwards


def test_admin_kill_all(two_users):
    sf, settings, fx, admin, a, _ = two_users
    connect(a)
    assert a.post("/api/admin/kill-all/on").status_code == 403
    assert admin.post("/api/admin/kill-all/on").json() == {"global_kill": True}
    with sf() as db:
        assert get_control(db)["global_kill"] == "1"
    assert admin.post("/api/admin/kill-all/off").json() == {"global_kill": False}
    assert admin.post("/api/admin/kill-all/maybe").status_code == 404


def test_every_change_is_logged(two_users):
    sf, settings, fx, admin, a, _ = two_users
    cid = connect(a).json()["id"]
    iid = a.post(f"/api/connections/{cid}/instances", json=INSTANCE).json()["id"]
    a.patch(f"/api/connections/{cid}", json={"budget": 500})
    a.patch(f"/api/instances/{iid}", json={"allocation_pct": 0.25})
    a.patch(f"/api/instances/{iid}", json={"allocation_pct": 0.25})  # no change, no entry
    a.post(f"/api/instances/{iid}/actions/pause")
    a.post(f"/api/connections/{cid}/actions/kill")
    rows = [r for r in a.get("/api/audit").json()[::-1] if r["category"] != "broker"]
    assert [r["action"] for r in rows][1:] == ["connection_added", "strategy_added", "connection_updated",
                                              "strategy_updated", "strategy_pause", "connection_kill"]
    assert rows[3]["detail"] == {"budget": [600.0, 500.0]}
    assert rows[4]["detail"] == {"allocation_pct": [0.5, 0.25]}
    assert {r["category"] for r in rows[1:]} == {"config", "risk"}
    assert all(r["connection_id"] == cid for r in rows[1:])
