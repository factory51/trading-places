import csv
import io
from datetime import timedelta

import pytest
import requests
from sqlalchemy import select

from autotrader import audit
from autotrader.db import AuditRow, ExchangeConnectionRow
from autotrader.runner.loop import Runner
from conftest import NOW, admin_client, invite_user, seed
from test_connections import INSTANCE, connect


def broker_rows(sf, connection_id=None):
    with sf() as db:
        q = select(AuditRow).where(AuditRow.category == "broker").order_by(AuditRow.id)
        if connection_id is not None:
            q = q.where(AuditRow.connection_id == connection_id)
        return [(r.action, r.detail, r.subject, r.user_id) for r in db.scalars(q)]


# --- exchange calls -------------------------------------------------------------
def test_runner_logs_every_exchange_call(env):
    sf, settings, fx = env
    cid, (iid,) = seed(sf, settings, fx, instances=[{}])
    runner = Runner(settings, sf, {"fake": fx.spec}, sleep=lambda _: None)
    runner.step(NOW)
    rows = broker_rows(sf, cid)
    assert [a for a, *_ in rows] == ["get_daily_bars", "submit_order", "submit_order"]
    bars, first, _ = rows
    assert bars[1]["symbols"] == ["AAA", "BBB"] and bars[1]["bars"] > 0 and bars[1]["outcome"] == "ok" and bars[1]["ms"] >= 0
    assert first[1]["side"] == "buy" and first[1]["order_status"] == "filled" and first[1]["client_order_id"].startswith("at-20240612-i")
    assert first[2] in ("AAA", "BBB") and first[3] is not None  # subject and owner

    # Routine polling is counted, then reported as one summary, not a row per call.
    for minute in range(1, 16):
        runner.step(NOW + timedelta(minutes=minute))
    summaries = [d for a, d, *_ in broker_rows(sf, cid) if a == "calls_summary"]
    assert len(summaries) == 1
    s = summaries[0]
    assert s["minutes"] == 15 and s["failed"] == 0 and s["calls"]["get_account"]["calls"] >= 16
    assert s["total"] == sum(c["calls"] for c in s["calls"].values()) and {"get_positions", "is_market_open"} <= set(s["calls"])
    assert len(broker_rows(sf, cid)) == 4  # nothing else was added by fifteen quiet minutes


def test_failed_calls_and_kills_are_logged_without_flooding(env):
    sf, settings, fx = env
    cid, _ = seed(sf, settings, fx, instances=[{}])
    runner = Runner(settings, sf, {"fake": fx.spec}, sleep=lambda _: None)
    broker = fx.brokers["k1"]
    real = broker.get_account

    def down():
        raise requests.ConnectionError("Failed to resolve paper-api.alpaca.markets")

    broker.get_account = down
    for minute in range(0, 31):
        runner.step(NOW + timedelta(minutes=minute))
    rows = broker_rows(sf, cid)
    assert [a for a, *_ in rows] == ["calls_summary", "calls_summary"]  # an outage is two rows per half hour, not sixty
    assert rows[0][1]["failed"] == rows[0][1]["calls"]["get_account"]["failed"] > 0
    assert "ConnectionError" in rows[0][1]["last_error"]

    broker.get_account = real
    with sf() as db:
        conn = db.get(ExchangeConnectionRow, cid)
        conn.killed, conn.kill_handled = True, False
        db.commit()
    runner.step(NOW + timedelta(minutes=32))
    assert broker_rows(sf, cid)[-1][:2] == ("cancel_all_orders", {"cancelled": 0, "ms": pytest.approx(0, abs=1000), "outcome": "ok"})


def test_a_refused_order_is_logged_with_its_error(env):
    sf, settings, fx = env
    cid, _ = seed(sf, settings, fx, instances=[{"symbols": ["AAA"]}])

    def refuse(intent):
        raise ValueError("insufficient buying power")

    fx.brokers["k1"].submit_order = refuse
    Runner(settings, sf, {"fake": fx.spec}, sleep=lambda _: None).step(NOW)
    row = [d for a, d, *_ in broker_rows(sf, cid) if a == "submit_order"][0]
    assert row["outcome"] == "error" and row["error"] == "ValueError: insufficient buying power" and row["symbol"] == "AAA"


def test_key_checks_from_the_dashboard_are_logged(env):
    sf, settings, fx = env
    a = invite_user(admin_client(), "a@example.test")
    a.post("/api/connections", json={"exchange": "fake", "credentials": {"key": "PK1", "secret": "wrong"}})
    cid = connect(a).json()["id"]
    a.patch(f"/api/connections/{cid}", json={"budget": 100, "label": "Renamed"})
    a.patch(f"/api/connections/{cid}", json={"budget": 10**9, "label": "Never saved"})
    a.post(f"/api/connections/{cid}/actions/verify")
    rows = broker_rows(sf)
    assert [(a_, d["outcome"]) for a_, d, *_ in rows] == [("get_account", "error"), ("get_account", "ok"), ("get_account", "ok"),
                                                         ("get_account", "ok"), ("get_account", "ok")]
    assert "keys not accepted" in rows[0][1]["error"] and all(r[3] == 2 for r in rows)
    assert "wrong" not in str(rows) and "good-secret" not in str(rows)
    assert a.get("/api/connections").json()[0]["label"] == "Renamed"  # a refused change saves no part of itself


# --- viewer and export ------------------------------------------------------------
@pytest.fixture
def logs(env):
    sf, settings, fx = env
    admin = admin_client()
    a, b = invite_user(admin, "a@example.test"), invite_user(admin, "b@example.test")
    cid = connect(a, key="ka").json()["id"]
    iid = a.post(f"/api/connections/{cid}/instances", json=INSTANCE | {"name": "Trend"}).json()["id"]
    connect(b, key="kb")
    a.post(f"/api/instances/{iid}/actions/pause")
    return sf, admin, a, b, cid, iid


def test_log_filters(logs):
    sf, admin, a, b, cid, iid = logs
    mine = a.get("/api/audit").json()
    assert {r["user"] for r in mine} == {"a@example.test"}
    by_strategy = a.get(f"/api/audit?instance_id={iid}").json()
    assert [r["action"] for r in by_strategy] == ["strategy_pause", "strategy_added"]
    assert by_strategy[0]["strategy"] == "Trend" and by_strategy[0]["connection"] == "Fake Exchange"
    assert [r["action"] for r in a.get("/api/audit?q=strategy pause").json()] == ["strategy_pause"]
    assert [r["action"] for r in a.get("/api/audit?q=TREND").json()] == ["strategy_pause", "strategy_added"]
    assert {r["category"] for r in a.get("/api/audit?category=broker").json()} == {"broker"}
    today = f"{audit.utcnow():%Y-%m-%d}"
    assert len(a.get(f"/api/audit?since={today}&until={today}").json()) == len(mine)
    assert a.get("/api/audit?until=2020-01-01").json() == [] and a.get("/api/audit?since=2999-01-01").json() == []
    assert a.get("/api/audit?since=yesterday").status_code == 400
    assert len(a.get("/api/audit?limit=2").json()) == 2
    older = a.get(f"/api/audit?before={mine[1]['id']}").json()
    assert older[0]["id"] == mine[2]["id"]
    # Filters never widen whose rows are shown.
    assert b.get(f"/api/audit?connection_id={cid}").json() == [] and b.get(f"/api/audit?instance_id={iid}").json() == []
    assert b.get("/api/audit?user_id=2").status_code == 403 and b.get("/api/audit.csv?everyone=true").status_code == 403
    assert {r["user"] for r in admin.get("/api/audit?everyone=true&limit=500").json()} >= {"a@example.test", "b@example.test"}
    assert {r["user"] for r in admin.get("/api/audit?user_id=3").json()} == {"b@example.test"}


def test_csv_export(logs):
    sf, admin, a, b, cid, iid = logs
    with sf() as db:
        audit.record(db, "system", "note", user_id=2, subject="=HYPERLINK(\"http://evil\")", detail={"password": "hunter2", "n": 1})
    r = a.get("/api/audit.csv")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    assert "attachment" in r.headers["content-disposition"] and ".csv" in r.headers["content-disposition"]
    rows = list(csv.DictReader(io.StringIO(r.text)))
    assert len(rows) == len(a.get("/api/audit?limit=500").json())
    assert list(rows[0]) == ["id", "time_utc", "category", "action", "subject", "user", "done_by", "connection", "strategy", "ip", "detail"]
    note = rows[0]
    assert note["subject"].startswith("'=") and "hunter2" not in r.text and '"n": 1' in note["detail"]
    assert {row["user"] for row in rows} == {"a@example.test"}
    paused = [row for row in rows if row["action"] == "strategy_pause"][0]
    assert paused["strategy"] == "Trend" and paused["done_by"] == "a@example.test" and paused["time_utc"].endswith("+00:00")
    only = list(csv.DictReader(io.StringIO(a.get("/api/audit.csv?category=risk").text)))
    assert {row["category"] for row in only} == {"risk"}
    everyone = list(csv.DictReader(io.StringIO(admin.get("/api/audit.csv?everyone=true").text)))
    assert {row["user"] for row in everyone} >= {"a@example.test", "b@example.test", "admin@example.test"}


def test_the_log_cannot_be_changed_through_the_api(logs):
    *_, a, _, _, _ = logs
    for method in ("post", "put", "patch", "delete"):
        assert getattr(a, method)("/api/audit").status_code == 405
        assert getattr(a, method)("/api/audit/1").status_code in (404, 405)


# --- admin overview -----------------------------------------------------------------
def test_admin_overview(logs, env):
    sf, admin, a, b, cid, iid = logs
    _, settings, fx = env
    Runner(settings, sf, {"fake": fx.spec}, sleep=lambda _: None).step(NOW)
    assert a.get("/api/admin/overview").status_code == 403
    r = admin.get("/api/admin/overview")
    o = r.json()
    assert "credentials" not in r.text and "good-secret" not in r.text and "key_fingerprint" not in r.text
    assert o["system"]["global_kill"] is False and o["system"]["runner_last_seen"] and o["system"]["mode"] == "paper"
    emails = [u["email"] for u in o["users"]]
    assert emails == ["admin@example.test", "a@example.test", "b@example.test"] and o["users"][0]["connections"] == []
    (conn,) = o["users"][1]["connections"]
    assert conn["label"] == "Fake Exchange" and conn["budget"] == 600 and conn["account_value"] == pytest.approx(1000)
    assert conn["last_seen"] and conn["problems_24h"] == 0
    (strategy,) = conn["strategies"]
    assert strategy["name"] == "Trend" and strategy["paused"] is True and strategy["allocation_pct"] == 0.5
    assert o["users"][2]["connections"][0]["strategies"] == []
