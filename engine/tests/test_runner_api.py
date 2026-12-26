from datetime import date, datetime, timedelta, timezone

import pytest
import requests
from fastapi.testclient import TestClient
from sqlalchemy import select

from autotrader.alerts import Alerter
from autotrader.brokers.simulated import SimulatedBroker
from autotrader.config import Settings, get_settings
from autotrader.data.sources import SyntheticBars
from autotrader.db import EquitySnapshot, OrderRow, RunRow, get_control, make_session_factory, set_control
from autotrader.risk.guard import RiskGuard, RiskLimits
from autotrader.runner.loop import Runner
from autotrader.strategies.library import BuyAndHold

# Wednesday 2024-06-12, 14:30 UTC = 10:30 New York
NOW = datetime(2024, 6, 12, 14, 30, tzinfo=timezone.utc)
SYMS = ["AAA", "BBB"]


@pytest.fixture
def rig(tmp_path):
    settings = Settings(_env_file=None, symbols=",".join(SYMS), benchmark="AAA",
                        database_url=f"sqlite:///{tmp_path}/t.db", dashboard_token="test-token")
    sf = make_session_factory(settings.database_url)
    broker = SimulatedBroker(1000)
    bars = SyntheticBars(seed=3)
    latest = bars.get_daily_bars(SYMS, date(2024, 1, 1), date(2024, 6, 12))
    broker.set_prices({s: float(df["close"].iloc[-1]) for s, df in latest.items()})
    alerter = Alerter(sf)
    runner = Runner(settings, broker, bars, BuyAndHold(), RiskGuard(RiskLimits.from_settings(settings)),
                    alerter, sf, sleep=lambda _: None)
    return runner, broker, alerter, sf, settings


def alerts(alerter):
    return [m for level, m in alerter.sent if level == "alert"]


def test_rebalance_places_orders_once_within_limits(rig):
    runner, broker, alerter, sf, _ = rig
    assert runner.tick(NOW) == "done"
    with sf() as s:
        rows = s.scalars(select(OrderRow)).all()
        assert {(r.symbol, r.side, r.status) for r in rows} == {("AAA", "buy", "filled"), ("BBB", "buy", "filled")}
        assert s.scalar(select(RunRow)).status == "done"
    acct = broker.get_account()
    for p in broker.get_positions().values():
        assert p.market_value <= 0.30 * acct.equity * 1.02
    assert any("Rebalance" in m for m in alerts(alerter))

    # Same day again, and after a restart: nothing new is sent.
    n = len(broker.orders)
    assert runner.tick(NOW + timedelta(minutes=10)) == "done"
    assert len(broker.orders) == n


def test_waits_for_market_and_time(rig):
    runner, broker, *_ = rig
    assert runner.tick(NOW.replace(hour=13, minute=35)) == "waiting"  # 09:35 NY
    broker.market_open = False
    assert runner.tick(NOW) == "closed"
    assert not broker.orders


def test_kill_switch_cancels_and_blocks(rig):
    runner, broker, alerter, sf, _ = rig
    with sf() as s:
        set_control(s, kill="1", kill_handled="0")
    assert runner.tick(NOW) == "killed"
    assert runner.tick(NOW) == "killed"
    assert broker.cancel_calls == 1 and not broker.orders
    assert sum("KILL SWITCH" in m for m in alerts(alerter)) == 1


def test_daily_loss_pauses_until_resumed(rig):
    runner, broker, alerter, sf, _ = rig
    broker.last_equity = 1040.0  # account is down 3.8% on the day
    assert runner.tick(NOW) == "paused"
    assert not broker.orders
    assert sum("TRADING PAUSED" in m for m in alerts(alerter)) == 1
    with sf() as s:
        assert "daily loss" in get_control(s)["pause_reason"]
    assert runner.tick(NOW + timedelta(minutes=1)) == "paused"  # sticky, and no second alert
    assert sum("TRADING PAUSED" in m for m in alerts(alerter)) == 1

    with sf() as s:  # what the dashboard's Resume does
        set_control(s, paused="0", resumed_at=(NOW + timedelta(minutes=2)).isoformat())
    assert runner.tick(NOW + timedelta(minutes=6)) == "done"
    assert broker.orders


def test_drawdown_pauses(rig):
    runner, broker, _, sf, _ = rig
    with sf() as s:
        s.add(EquitySnapshot(ts=NOW - timedelta(days=30), equity=1200, cash=1200))
        s.commit()
    assert runner.tick(NOW) == "paused"
    with sf() as s:
        assert "drawdown" in get_control(s)["pause_reason"]


def test_stale_data_stops_the_day_without_orders(rig):
    runner, broker, alerter, sf, _ = rig
    late = NOW + timedelta(days=12)  # synthetic bars are generated up to "today" so fake a gap instead

    class Stale(SyntheticBars):
        def get_daily_bars(self, symbols, start, end):
            return super().get_daily_bars(symbols, start, end - timedelta(days=10))

    runner.bars = Stale(seed=3)
    assert runner.tick(late) == "error"
    assert not broker.orders and any("REBALANCE FAILED" in m for m in alerts(alerter))
    assert runner.tick(late + timedelta(minutes=1)) == "done"  # no retry that day


def test_api_auth_and_controls(rig, monkeypatch):
    runner, broker, _, sf, settings = rig
    runner.tick(NOW)
    from autotrader.api import main as api

    monkeypatch.setattr(api, "_factory", sf)
    monkeypatch.setattr(api, "get_settings", lambda: settings)
    c = TestClient(api.app)
    assert c.get("/api/status").status_code == 401
    assert c.get("/api/status", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert c.post("/api/control/kill").status_code == 401
    h = {"Authorization": "Bearer test-token"}
    st = c.get("/api/status", headers=h).json()
    assert st["state"] == "running" and st["equity"] == pytest.approx(1000, rel=0.01)
    assert len(c.get("/api/orders", headers=h).json()) == 2
    assert len(c.get("/api/positions", headers=h).json()) == 2
    assert c.post("/api/control/kill", headers=h).status_code == 200
    assert c.get("/api/status", headers=h).json()["state"] == "killed"
    assert runner.tick(NOW + timedelta(days=1)) == "killed" and broker.cancel_calls == 1
    c.post("/api/control/clear-kill", headers=h)
    assert c.get("/api/status", headers=h).json()["state"] == "paused"

    # No token configured: locked for everyone.
    empty = Settings(_env_file=None, dashboard_token="")
    monkeypatch.setattr(api, "get_settings", lambda: empty)
    assert c.get("/api/status", headers={"Authorization": "Bearer "}).status_code == 401


def test_network_outage_is_reported_once_then_recovery_once(rig):
    runner, broker, alerter, _, settings = rig
    real = broker.get_account

    def down():
        raise requests.ConnectionError("Failed to resolve paper-api.alpaca.markets")

    broker.get_account = down
    assert [runner.step() for _ in range(5)] == [settings.loop_seconds] * 5
    broker.get_account = real
    broker.market_open = False
    runner.step()
    runner.step()
    messages = [m for _, m in alerter.sent]
    assert sum(m.startswith("Offline") for m in messages) == 1
    assert sum(m.startswith("Back online") for m in messages) == 1
    assert not alerts(alerter)  # an outage is a notice, not an alert


def test_other_errors_still_alert_once_per_distinct_message(rig):
    runner, broker, alerter, *_ = rig

    def broken():
        raise ValueError("bad account payload")

    broker.get_account = broken
    runner.step()
    runner.step()
    assert alerts(alerter) == ["Runner error: ValueError: bad account payload"]


def test_polls_slowly_when_closed_but_kill_switch_cuts_the_wait_short(rig):
    runner, broker, _, sf, settings = rig
    broker.market_open = False
    assert runner.step() == settings.closed_loop_seconds
    broker.market_open = True
    assert runner.step() == settings.loop_seconds

    slept = []
    runner.sleep = slept.append
    runner.wait(settings.closed_loop_seconds)
    assert sum(slept) == settings.closed_loop_seconds and max(slept) == settings.loop_seconds
    slept.clear()
    with sf() as s:
        set_control(s, kill="1", kill_handled="0")
    runner.wait(settings.closed_loop_seconds)
    assert slept == [settings.loop_seconds]
    assert runner.step() == settings.loop_seconds and broker.cancel_calls == 1
