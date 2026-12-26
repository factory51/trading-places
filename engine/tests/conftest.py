from datetime import date, datetime, timedelta, timezone

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from autotrader import crypto
from autotrader.api import deps
from autotrader.api.main import app
from autotrader.auth import create_user
from autotrader.brokers.simulated import SimulatedBroker
from autotrader.config import Settings
from autotrader.data.sources import SyntheticBars
from autotrader.db import ExchangeConnectionRow, StrategyInstanceRow, make_session_factory
from autotrader.exchanges.registry import CredentialField, ExchangeSpec
from autotrader.exchanges.schedule import SessionSchedule

# Wednesday 2024-06-12, 14:30 UTC = 10:30 New York
NOW = datetime(2024, 6, 12, 14, 30, tzinfo=timezone.utc)
SETUP_KEY = "test-setup-key"
ADMIN = {"email": "admin@example.test", "password": "correct horse battery"}
SYMS = ["AAA", "BBB"]


class FakeExchange:
    """An exchange whose accounts are SimulatedBrokers, one per API key."""

    def __init__(self, id="fake", symbols=("AAA", "BBB"), bars=None, **spec):
        self.brokers: dict[str, SimulatedBroker] = {}
        self.bars = bars or SyntheticBars(seed=3)
        self.symbols = tuple(symbols)
        self.spec = ExchangeSpec(**(dict(
            id=id, name="Fake Exchange", currency="USD", asset_class="stocks", schedule=SessionSchedule(),
            credential_fields=(CredentialField("key", "API key ID", secret=False), CredentialField("secret", "API secret")),
            account_field="key", make_broker=self._broker, make_bars=lambda creds, settings: self.bars,
            benchmark=self.symbols[0], default_symbols=self.symbols,
        ) | spec))

    def _broker(self, creds):
        if creds.get("secret") != "good-secret":
            raise PermissionError("forbidden")
        return self.account(creds["key"])

    def account(self, key: str, cash: float = 1000.0) -> SimulatedBroker:
        if key not in self.brokers:
            broker = SimulatedBroker(cash)
            broker.set_prices(self.closes(NOW.date(), self.symbols + (("CCC",) if "AAA" in self.symbols else ())))
            self.brokers[key] = broker
        return self.brokers[key]

    def closes(self, day: date, symbols=("AAA", "BBB", "CCC")) -> dict[str, float]:
        """Last completed close before `day`, i.e. what a rebalance on `day` sizes with."""
        bars = self.bars.get_daily_bars(list(symbols), day - timedelta(days=20), day - timedelta(days=1))
        return {s: float(df["close"].iloc[-1]) for s, df in bars.items()}


@pytest.fixture
def env(tmp_path):
    settings = Settings(_env_file=None, database_url=f"sqlite:///{tmp_path}/t.db", setup_key=SETUP_KEY,
                        secrets_key=Fernet.generate_key().decode(), data_dir=str(tmp_path / "bars"))
    sf = make_session_factory(settings.database_url)
    fx = FakeExchange()

    def get_db():
        with sf() as s:
            yield s

    app.dependency_overrides[deps.get_db] = get_db
    app.dependency_overrides[deps.get_cfg] = lambda: settings
    app.dependency_overrides[deps.get_exchanges] = lambda: {"fake": fx.spec}
    yield sf, settings, fx
    app.dependency_overrides.clear()


def client() -> TestClient:
    return TestClient(app)


def admin_client() -> TestClient:
    c = client()
    assert c.post("/api/setup", json={"setup_key": SETUP_KEY, **ADMIN}).status_code == 200
    return c


def invite_user(admin: TestClient, email="user@example.test", password="another long password") -> TestClient:
    token = admin.post("/api/admin/invites", json={"email": email}).json()["token"]
    c = client()
    assert c.post(f"/api/invites/{token}/accept", json={"password": password}).status_code == 200
    return c


def seed(sf, settings, fx, key="k1", email=None, budget=1000.0, cash=1000.0, instances=()):
    """A user with one connection on the fake exchange and the given strategy
    instances, written straight to the database. Returns (connection id, [instance ids])."""
    broker = fx.account(key, cash)
    with sf() as db:
        user = create_user(db, email or f"{key}@example.test", "a long enough password", "user")
        conn = ExchangeConnectionRow(
            user_id=user.id, exchange="fake", label=key, currency="USD", budget=budget,
            credentials=crypto.encrypt(settings.secrets_key, {"key": key, "secret": "good-secret"}),
            key_hint=key[-4:], key_fingerprint=crypto.fingerprint("fake", key))
        db.add(conn)
        db.flush()
        ids = []
        for spec in instances:
            row = dict(strategy="buy_and_hold", params={}, symbols=list(SYMS), allocation_pct=1.0,
                       max_position_pct=0.5, max_gross_exposure_pct=0.95, max_daily_loss_pct=0.03,
                       max_drawdown_pct=0.15, max_orders_per_day=20, baseline_at=NOW - timedelta(days=30)) | spec
            inst = StrategyInstanceRow(connection_id=conn.id, user_id=user.id, name=row.pop("name", row["strategy"]), **row)
            db.add(inst)
            db.flush()
            ids.append(inst.id)
        db.commit()
        return conn.id, ids
