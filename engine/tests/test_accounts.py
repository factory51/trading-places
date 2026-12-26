from datetime import timedelta

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, select, text

from autotrader import audit
from autotrader.api import deps
from autotrader.api.main import app
from autotrader.db import AuditRow, Base, InviteRow, SessionRow, UserRow, utcnow
from autotrader.migrate import upgrade

from conftest import ADMIN, SETUP_KEY as KEY, admin_client, client, invite_user


@pytest.fixture
def env(env):
    sf, settings, _ = env
    return sf, settings


def actions(sf):
    with sf() as s:
        return [r.action for r in s.scalars(select(AuditRow).order_by(AuditRow.id))]


# --- schema -----------------------------------------------------------------
def test_migrations_produce_exactly_the_model_schema(tmp_path):
    url = f"sqlite:///{tmp_path}/m.db"
    upgrade(url)
    with create_engine(url).connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    assert diff == []


def test_migrations_adopt_a_database_created_before_they_existed(tmp_path):
    url = f"sqlite:///{tmp_path}/old.db"
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE control (key VARCHAR(32) PRIMARY KEY, value TEXT NOT NULL)"))
        conn.execute(text("INSERT INTO control VALUES ('paused', '1')"))
    upgrade(url)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT value FROM control WHERE key='paused'")).scalar() == "1"
    assert {"users", "audit_log", "orders"} <= set(inspect(engine).get_table_names())


# --- first run --------------------------------------------------------------
def test_setup_needs_the_key_works_once_and_then_locks(env):
    sf, _ = env
    c = client()
    assert c.get("/api/setup").json() == {"needs_setup": True}
    assert c.post("/api/setup", json={"setup_key": "wrong", **ADMIN}).status_code == 403
    assert c.post("/api/setup", json={"setup_key": "", **ADMIN}).status_code == 403
    assert c.post("/api/setup", json={"setup_key": KEY, "email": "a@b.test", "password": "short"}).status_code == 400
    assert c.get("/api/auth/me").status_code == 401

    r = c.post("/api/setup", json={"setup_key": KEY, **ADMIN})
    assert r.status_code == 200 and r.json()["role"] == "admin"
    assert c.get("/api/auth/me").json()["email"] == ADMIN["email"]  # signed in straight away
    assert c.get("/api/setup").json() == {"needs_setup": False}
    again = client().post("/api/setup", json={"setup_key": KEY, "email": "evil@example.test", "password": "x" * 12})
    assert again.status_code == 409
    with sf() as s:
        assert [u.email for u in s.scalars(select(UserRow))] == [ADMIN["email"]]
    assert actions(sf) == ["setup_failed", "setup_failed", "admin_created"]


def test_setup_is_impossible_without_a_configured_key(env):
    _, settings = env
    settings.setup_key = ""
    assert client().post("/api/setup", json={"setup_key": "", **ADMIN}).status_code == 403


def test_setup_key_guessing_is_throttled(env):
    c = client()
    codes = [c.post("/api/setup", json={"setup_key": f"guess{i}", **ADMIN}).status_code for i in range(22)]
    assert codes[:20] == [403] * 20 and codes[20:] == [429, 429]
    assert c.post("/api/setup", json={"setup_key": KEY, **ADMIN}).status_code == 429


# --- sessions ---------------------------------------------------------------
def test_login_logout_and_cookie_flags(env):
    sf, _ = env
    admin_client()
    c = client()
    assert c.post("/api/auth/login", json={"email": ADMIN["email"], "password": "nope nope nope"}).status_code == 401
    assert c.post("/api/auth/login", json={"email": "ghost@example.test", "password": "nope nope nope"}).status_code == 401
    r = c.post("/api/auth/login", json={"email": "  ADMIN@example.test ", "password": ADMIN["password"]})
    assert r.status_code == 200
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie
    raw = c.cookies.get(deps.COOKIE)
    with sf() as s:  # only a hash of the cookie is stored
        assert raw not in [x.token_hash for x in s.scalars(select(SessionRow))]
    assert c.post("/api/auth/logout").status_code == 200
    assert c.get("/api/auth/me").status_code == 401
    c.cookies.set(deps.COOKIE, raw)
    assert c.get("/api/auth/me").status_code == 401  # the old cookie is dead server-side


def test_login_is_throttled_per_email(env):
    admin_client()
    c = client()
    bad = {"email": ADMIN["email"], "password": "wrong wrong wrong"}
    assert [c.post("/api/auth/login", json=bad).status_code for _ in range(6)] == [401] * 5 + [429]
    assert c.post("/api/auth/login", json=ADMIN).status_code == 429  # even the right password waits


def test_expired_session_is_refused(env):
    sf, _ = env
    c = admin_client()
    with sf() as s:
        for row in s.scalars(select(SessionRow)):
            row.expires_at = utcnow() - timedelta(minutes=1)
        s.commit()
    assert c.get("/api/auth/me").status_code == 401


def test_password_change_signs_out_other_browsers(env):
    first = admin_client()
    second = client()
    second.post("/api/auth/login", json=ADMIN)
    assert first.post("/api/auth/password", json={"current": "wrong", "new": "brand new password"}).status_code == 403
    assert first.post("/api/auth/password", json={"current": ADMIN["password"], "new": "short"}).status_code == 400
    assert first.post("/api/auth/password", json={"current": ADMIN["password"], "new": "brand new password"}).status_code == 200
    assert first.get("/api/auth/me").status_code == 200
    assert second.get("/api/auth/me").status_code == 401
    assert client().post("/api/auth/login", json=ADMIN).status_code == 401
    assert client().post("/api/auth/login", json={"email": ADMIN["email"], "password": "brand new password"}).status_code == 200


def test_cross_site_posts_are_refused(env):
    c = admin_client()
    assert c.post("/api/auth/logout", headers={"Origin": "https://evil.example"}).status_code == 403
    assert c.get("/api/auth/me").status_code == 200
    assert c.post("/api/auth/logout", headers={"Origin": "http://testserver"}).status_code == 200


# --- invites and users ------------------------------------------------------
def test_invite_flow(env):
    sf, _ = env
    admin = admin_client()
    assert admin.post("/api/admin/invites", json={"email": "not-an-email"}).status_code == 400
    assert admin.post("/api/admin/invites", json={"email": ADMIN["email"]}).status_code == 409
    inv = admin.post("/api/admin/invites", json={"email": "New.User@Example.test"}).json()
    token = inv["token"]
    with sf() as s:
        assert token not in [i.token_hash for i in s.scalars(select(InviteRow))]

    c = client()
    assert c.get("/api/invites/not-a-token").status_code == 404
    assert c.get(f"/api/invites/{token}").json() == {"email": "new.user@example.test"}
    assert c.post(f"/api/invites/{token}/accept", json={"password": "short"}).status_code == 400
    r = c.post(f"/api/invites/{token}/accept", json={"password": "a perfectly long password"})
    assert r.status_code == 200 and r.json()["role"] == "user"
    assert c.get("/api/auth/me").json()["email"] == "new.user@example.test"
    assert client().post(f"/api/invites/{token}/accept", json={"password": "a perfectly long password"}).status_code == 404
    assert [i["state"] for i in admin.get("/api/admin/invites").json()] == ["used"]


def test_revoked_and_expired_invites_do_not_work(env):
    sf, _ = env
    admin = admin_client()
    a = admin.post("/api/admin/invites", json={"email": "a@example.test"}).json()
    b = admin.post("/api/admin/invites", json={"email": "b@example.test"}).json()
    assert admin.post(f"/api/admin/invites/{a['id']}/revoke").json()["state"] == "revoked"
    with sf() as s:
        s.get(InviteRow, b["id"]).expires_at = utcnow() - timedelta(days=1)
        s.commit()
    for inv in (a, b):
        assert client().post(f"/api/invites/{inv['token']}/accept", json={"password": "a perfectly long password"}).status_code == 404
    assert {i["email"]: i["state"] for i in admin.get("/api/admin/invites").json()} == {
        "a@example.test": "revoked", "b@example.test": "expired"}


# (method, route template, a concrete path to call)
ADMIN_ONLY = [
    ("get", "/api/admin/users", None), ("get", "/api/admin/invites", None), ("post", "/api/admin/invites", None),
    ("post", "/api/admin/invites/{invite_id}/revoke", "/api/admin/invites/1/revoke"),
    ("post", "/api/admin/users/{user_id}/{action}", "/api/admin/users/1/disable"),
    ("post", "/api/admin/kill-all/{state}", "/api/admin/kill-all/on"),
    ("get", "/api/admin/overview", None), ("get", "/api/admin/system", None), ("get", "/api/admin/legacy", None), ("post", "/api/admin/legacy/import", None),
    ("get", "/api/status", None), ("get", "/api/equity", None), ("get", "/api/positions", None),
    ("get", "/api/orders", None), ("get", "/api/events", None), ("get", "/api/backtests", None),
    ("get", "/api/backtests/{backtest_id}", "/api/backtests/1"),
]
SIGNED_IN_ONLY = [
    ("get", "/api/auth/me", None), ("post", "/api/auth/logout", None), ("post", "/api/auth/password", None),
    ("get", "/api/audit", None), ("get", "/api/audit.csv", None), ("get", "/api/exchanges", None), ("get", "/api/strategies", None),
    ("get", "/api/connections", None), ("post", "/api/connections", None),
    ("patch", "/api/connections/{connection_id}", "/api/connections/1"),
    ("post", "/api/connections/{connection_id}/credentials", "/api/connections/1/credentials"),
    ("post", "/api/connections/{connection_id}/actions/{action}", "/api/connections/1/actions/kill"),
    ("get", "/api/connections/{connection_id}/instances", "/api/connections/1/instances"),
    ("post", "/api/connections/{connection_id}/instances", "/api/connections/1/instances"),
    ("get", "/api/connections/{connection_id}/summary", "/api/connections/1/summary"),
    ("get", "/api/connections/{connection_id}/equity", "/api/connections/1/equity"),
    ("get", "/api/connections/{connection_id}/orders", "/api/connections/1/orders"),
    ("post", "/api/connections/{connection_id}/backtest", "/api/connections/1/backtest"),
    ("patch", "/api/instances/{instance_id}", "/api/instances/1"),
    ("post", "/api/instances/{instance_id}/actions/{action}", "/api/instances/1/actions/pause"),
]
PUBLIC = {("get", "/api/health"), ("get", "/api/setup"), ("post", "/api/setup"), ("post", "/api/auth/login"),
          ("get", "/api/invites/{token}"), ("post", "/api/invites/{token}/accept")}


def call(c, method, template, path):
    return getattr(c, method)(path or template, **({} if method == "get" else {"json": {}}))


def test_every_route_is_classified():
    """A new route must be added to one of the lists, so its access rule gets tested."""
    known = PUBLIC | {(m, t) for m, t, _ in ADMIN_ONLY + SIGNED_IN_ONLY}
    actual = {(method, path) for path, ops in app.openapi()["paths"].items() for method in ops}
    assert len(actual) > 20
    assert actual - known == set()
    assert known - actual == set()


def test_access_rules_for_anonymous_user_and_admin(env):
    admin = admin_client()
    user = invite_user(admin)
    anon = client()
    for route in ADMIN_ONLY + SIGNED_IN_ONLY:
        assert call(anon, *route).status_code == 401, route
    for route in ADMIN_ONLY:
        assert call(user, *route).status_code == 403, route
    assert admin.get("/api/status").status_code == 200
    assert admin.get("/api/admin/users").status_code == 200


def test_disabled_user_is_signed_out_and_cannot_sign_in(env):
    admin = admin_client()
    user = invite_user(admin)
    uid = user.get("/api/auth/me").json()["id"]
    assert admin.post(f"/api/admin/users/{admin.get('/api/auth/me').json()['id']}/disable").status_code == 400
    assert admin.post(f"/api/admin/users/{uid}/disable").json()["status"] == "disabled"
    assert user.get("/api/auth/me").status_code == 401
    creds = {"email": "user@example.test", "password": "another long password"}
    assert client().post("/api/auth/login", json=creds).status_code == 401
    admin.post(f"/api/admin/users/{uid}/enable")
    assert client().post("/api/auth/login", json=creds).status_code == 200


# --- audit ------------------------------------------------------------------
def test_everything_is_logged_and_users_see_only_their_own(env):
    sf, _ = env
    admin = admin_client()
    user = invite_user(admin)
    admin.post("/api/admin/kill-all/on")
    assert actions(sf) == ["admin_created", "invite_created", "invite_accepted", "global_kill_on"]

    mine = user.get("/api/audit").json()
    assert [r["action"] for r in mine] == ["invite_accepted"]
    uid = mine[0]["user_id"]
    assert user.get("/api/audit?everyone=true").status_code == 403
    assert user.get("/api/audit?user_id=1").status_code == 403
    assert len(admin.get("/api/audit?everyone=true").json()) == 4
    assert [r["action"] for r in admin.get(f"/api/audit?user_id={uid}").json()] == ["invite_accepted"]
    assert [r["action"] for r in admin.get("/api/audit?everyone=true&category=risk").json()] == ["global_kill_on"]
    assert admin.get("/api/audit?category=nope").status_code == 400


def test_audit_never_stores_secrets(env):
    sf, _ = env
    with sf() as s:
        audit.record(s, "config", "connection_added", detail={
            "label": "main", "api_key": "PK123", "nested": {"secret": "s3", "password": "p", "list": [{"token": "t"}]}})
        row = s.scalar(select(AuditRow))
        assert row.detail == {"label": "main", "api_key": "[redacted]",
                              "nested": {"secret": "[redacted]", "password": "[redacted]", "list": [{"token": "[redacted]"}]}}
        with pytest.raises(ValueError):
            audit.record(s, "gossip", "x")
    admin = admin_client()
    admin.post("/api/auth/login", json={"email": ADMIN["email"], "password": "a wrong password"})
    with sf() as s:
        dump = " ".join(f"{r.subject} {r.detail}" for r in s.scalars(select(AuditRow)))
    assert ADMIN["password"] not in dump and "a wrong password" not in dump and KEY not in dump
