from datetime import timedelta

import pytest
import requests
from sqlalchemy import select

from autotrader.db import (AuditRow, ExchangeConnectionRow, FillRow, InstanceRunRow, OrderRow, SnapshotRow,
                           StrategyInstanceRow, UserRow, set_control)
from autotrader.ledger import build_slice, instance_fills
from autotrader.runner.loop import Runner
from conftest import NOW, seed

DAY = timedelta(days=1)


@pytest.fixture
def rig(env):
    sf, settings, fx = env
    alerts = []
    runner = Runner(settings, sf, {"fake": fx.spec}, sleep=lambda _: None, notify=alerts.append)
    return runner, sf, settings, fx, alerts


def audit_actions(sf, **where):
    """Everything logged except the exchange-call rows, which test_logging covers."""
    with sf() as db:
        q = select(AuditRow).where(AuditRow.category != "broker").order_by(AuditRow.id)
        for k, v in where.items():
            q = q.where(getattr(AuditRow, k) == v)
        return [(r.category, r.action) for r in db.scalars(q)]


def slice_of(sf, instance_id, allocated):
    with sf() as db:
        return build_slice(allocated, instance_fills(db, instance_id))


def next_day(fx, key, days=1, move=None):
    """Advance to a later session, with the account's prices moved to that day's closes."""
    when = NOW + days * DAY
    prices = fx.closes(when.date())
    fx.brokers[key].set_prices({s: p * (move or {}).get(s, 1.0) for s, p in prices.items()})
    return when


# --- the basics ---------------------------------------------------------------
def test_rebalance_trades_only_the_budget_once_per_day_and_logs_it(rig):
    runner, sf, settings, fx, alerts = rig
    cid, (iid,) = seed(sf, settings, fx, budget=600, instances=[{}])
    broker = fx.brokers["k1"]
    assert runner.step(NOW) == settings.loop_seconds

    sl = slice_of(sf, iid, 600)
    prices = fx.closes(NOW.date())
    assert set(sl.positions) == {"AAA", "BBB"}
    invested = sum(p.qty * prices[s] for s, p in sl.positions.items())
    assert 0.90 * 600 < invested <= 0.95 * 600 * 1.02  # the slice, not the 1000 in the account
    assert broker.cash == pytest.approx(1000 - invested)
    assert {s: p.qty for s, p in broker.get_positions().items()} == pytest.approx({s: p.qty for s, p in sl.positions.items()})
    with sf() as db:
        orders = db.scalars(select(OrderRow)).all()
        assert {(o.symbol, o.side, o.status, o.connection_id, o.instance_id) for o in orders} == {
            ("AAA", "buy", "filled", cid, iid), ("BBB", "buy", "filled", cid, iid)}
        assert all(o.client_order_id == f"at-20240612-i{iid}-{o.symbol}-buy" for o in orders)
        assert db.scalar(select(InstanceRunRow)).status == "done"
        kinds = {(s.instance_id is None) for s in db.scalars(select(SnapshotRow))}
        assert kinds == {True, False}  # one for the account, one for the slice

    logged = audit_actions(sf, connection_id=cid)
    assert logged.count(("decision", "rebalance")) == 1
    assert logged.count(("order", "submitted")) == 2 and logged.count(("order", "filled")) == 2
    with sf() as db:
        decision = db.scalar(select(AuditRow).where(AuditRow.action == "rebalance"))
        assert decision.instance_id == iid and decision.user_id is not None
        assert set(decision.detail) >= {"bar_date", "last_bar", "prices", "target_weights", "orders", "rejected", "slice_equity"}
        assert decision.detail["last_bar"] == "2024-06-11"  # yesterday's close; today's bar is never used
    assert len([a for a in alerts if "order/filled" in a]) == 2

    n = len(broker.orders)
    runner.step(NOW + timedelta(minutes=10))
    Runner(settings, sf, {"fake": fx.spec}, sleep=lambda _: None).step(NOW + timedelta(minutes=20))  # a restart
    assert len(broker.orders) == n


def test_waits_for_the_market_and_polls_slowly_when_it_is_closed(rig):
    runner, sf, settings, fx, _ = rig
    seed(sf, settings, fx, instances=[{}])
    broker = fx.brokers["k1"]
    assert runner.step(NOW.replace(hour=13, minute=35)) == settings.loop_seconds  # 09:35 New York: open, too early
    broker.market_open = False
    assert runner.step(NOW) == settings.closed_loop_seconds
    assert not broker.orders
    broker.market_open = True
    assert runner.step(NOW) == settings.loop_seconds and broker.orders


def test_nothing_to_do_is_cheap_and_disabled_users_are_skipped(rig):
    runner, sf, settings, fx, _ = rig
    assert runner.step(NOW) == settings.loop_seconds  # no connections yet: stay responsive to new ones
    cid, _ = seed(sf, settings, fx, instances=[{}])
    with sf() as db:
        db.scalar(select(UserRow)).status = "disabled"
        db.commit()
    runner.step(NOW)
    assert not fx.brokers["k1"].orders


# --- several strategies, one account -------------------------------------------
def test_two_strategies_on_one_account_keep_separate_books(rig):
    runner, sf, settings, fx, _ = rig
    wide = {"max_position_pct": 0.95}
    cid, (a, b) = seed(sf, settings, fx, budget=800, instances=[
        {"name": "A", "symbols": ["AAA"], "allocation_pct": 0.25, **wide},
        {"name": "B", "symbols": ["AAA", "BBB"], "allocation_pct": 0.75, **wide},
    ])
    broker = fx.brokers["k1"]
    runner.step(NOW)
    p = fx.closes(NOW.date())
    sa, sb = slice_of(sf, a, 200), slice_of(sf, b, 600)
    assert set(sa.positions) == {"AAA"} and set(sb.positions) == {"AAA", "BBB"}
    assert sa.positions["AAA"].qty * p["AAA"] == pytest.approx(0.95 * 200, rel=0.01)
    assert sb.positions["AAA"].qty * p["AAA"] == pytest.approx(0.475 * 600, rel=0.01)
    # The exchange holds one AAA position; our books split it exactly.
    assert broker.get_positions()["AAA"].qty == pytest.approx(sa.positions["AAA"].qty + sb.positions["AAA"].qty)
    assert sa.cash >= 0 and sb.cash >= 0
    assert 1000 - broker.cash <= 0.95 * 800 * 1.02  # never more than the budget

    # AAA rises 10%: each slice gains in proportion to what it holds, nothing else moves.
    up = {"AAA": p["AAA"] * 1.10, "BBB": p["BBB"]}
    assert sa.equity(up) - sa.equity(p) == pytest.approx(sa.positions["AAA"].qty * p["AAA"] * 0.10)
    assert sb.equity(up) - sb.equity(p) == pytest.approx(sb.positions["AAA"].qty * p["AAA"] * 0.10)

    # A winds down: it sells only its own AAA; B's holding is untouched.
    with sf() as db:
        db.get(StrategyInstanceRow, a).wind_down = True
        db.commit()
    runner.step(next_day(fx, "k1"))
    assert slice_of(sf, a, 200).positions == {}
    left = broker.get_positions()["AAA"].qty
    assert left == pytest.approx(slice_of(sf, b, 600).positions["AAA"].qty, rel=1e-6) and left > 0
    with sf() as db:
        inst = db.get(StrategyInstanceRow, a)
        assert (inst.enabled, inst.wind_down) == (False, False)
    assert ("config", "strategy_wound_down") in audit_actions(sf, instance_id=a)


def test_buys_are_refused_when_the_account_cannot_pay(rig):
    runner, sf, settings, fx, alerts = rig
    cid, (iid,) = seed(sf, settings, fx, budget=1000, cash=1000, instances=[{}])
    fx.brokers["k1"].cash = 300  # the owner spent most of the account elsewhere
    runner.step(NOW)
    with sf() as db:
        detail = db.scalar(select(AuditRow).where(AuditRow.action == "rebalance")).detail
    assert any("exchange account has" in r["reason"] for r in detail["rejected"])
    assert fx.brokers["k1"].cash >= 0
    assert ("risk", "budget_above_account_value") in audit_actions(sf)


# --- independence ---------------------------------------------------------------
def test_reconciliation_mismatch_pauses_only_that_connection(rig):
    runner, sf, settings, fx, alerts = rig
    c1, (i1,) = seed(sf, settings, fx, key="k1", instances=[{}])
    c2, (i2,) = seed(sf, settings, fx, key="k2", instances=[{}])
    runner.step(NOW)
    b1 = fx.brokers["k1"]
    b1._qty["AAA"] *= 0.5  # shares vanish from account 1 behind our back
    later = next_day(fx, "k1")
    next_day(fx, "k2")
    n1, n2 = len(b1.orders), len(fx.brokers["k2"].orders)
    runner.step(later)
    with sf() as db:
        one, two = db.get(ExchangeConnectionRow, c1), db.get(ExchangeConnectionRow, c2)
        assert one.paused and "more held than the exchange" in one.pause_reason
        assert not two.paused
        assert db.scalar(select(InstanceRunRow).where(InstanceRunRow.instance_id == i2, InstanceRunRow.bar_date == later.date()))
        assert not db.scalar(select(InstanceRunRow).where(InstanceRunRow.instance_id == i1, InstanceRunRow.bar_date == later.date()))
    assert len(b1.orders) == n1
    assert audit_actions(sf, connection_id=c1).count(("risk", "reconciliation_failed")) == 1
    runner.step(later + timedelta(minutes=1))
    assert audit_actions(sf, connection_id=c1).count(("risk", "reconciliation_failed")) == 1  # said once


def test_one_connection_failing_does_not_stop_another(rig):
    runner, sf, settings, fx, alerts = rig
    c1, _ = seed(sf, settings, fx, key="k1", instances=[{}])
    c2, _ = seed(sf, settings, fx, key="k2", instances=[{}])

    def broken():
        raise ValueError("bad account payload")

    real = fx.brokers["k1"].get_account
    fx.brokers["k1"].get_account = broken
    runner.step(NOW)
    runner.step(NOW + timedelta(minutes=1))
    assert fx.brokers["k2"].orders and not fx.brokers["k1"].orders
    assert audit_actions(sf, connection_id=c1) == [("system", "error")]  # once per distinct message
    fx.brokers["k1"].get_account = real
    runner.step(NOW + timedelta(minutes=2))
    assert fx.brokers["k1"].orders


def test_outage_is_reported_once_then_recovery_once_per_connection(rig):
    runner, sf, settings, fx, alerts = rig
    c1, _ = seed(sf, settings, fx, key="k1", instances=[{}])
    c2, _ = seed(sf, settings, fx, key="k2", instances=[{}])
    real = fx.brokers["k1"].get_account

    def down():
        raise requests.ConnectionError("Failed to resolve paper-api.alpaca.markets")

    fx.brokers["k1"].get_account = down
    for i in range(5):
        runner.step(NOW + timedelta(minutes=i))
    fx.brokers["k1"].get_account = real
    runner.step(NOW + timedelta(minutes=30))
    runner.step(NOW + timedelta(minutes=31))
    system = [a for a in audit_actions(sf, connection_id=c1) if a[0] == "system"]
    assert system == [("system", "offline"), ("system", "back_online")]
    assert not [a for a in audit_actions(sf, connection_id=c2) if a[0] == "system"]
    assert not [a for a in alerts if "offline" in a]  # an outage is a notice, not an alert
    assert fx.brokers["k1"].orders and fx.brokers["k2"].orders


def test_connection_lost_before_any_order_is_retried_but_other_errors_are_not(rig):
    runner, sf, settings, fx, alerts = rig
    cid, (iid,) = seed(sf, settings, fx, instances=[{}])
    broker = fx.brokers["k1"]
    real_bars = fx.bars.get_daily_bars
    calls = {"n": 0}

    def flaky(*a):
        calls["n"] += 1
        if calls["n"] == 1:
            raise requests.ConnectionError("reset")
        return real_bars(*a)

    fx.bars.get_daily_bars = flaky
    runner.step(NOW)
    assert not broker.orders
    with sf() as db:
        assert db.scalar(select(InstanceRunRow)) is None  # the attempt was forgotten
    runner.step(NOW + timedelta(minutes=1))
    assert broker.orders

    # Stale data is not a network blip: that strategy's day ends, with no retry.
    cid2, (iid2,) = seed(sf, settings, fx, key="k2", instances=[{}])
    fx.bars.get_daily_bars = lambda symbols, start, end: real_bars(symbols, start, end - timedelta(days=10))
    late = NOW + timedelta(days=5, minutes=5)  # the following Monday
    runner.step(late)
    runner.step(late + timedelta(minutes=1))
    assert not fx.brokers["k2"].orders
    assert audit_actions(sf, instance_id=iid2).count(("system", "rebalance_failed")) == 1
    with sf() as db:
        run = db.scalar(select(InstanceRunRow).where(InstanceRunRow.instance_id == iid2))
        assert run.status == "error" and "days old" in run.detail


# --- switches and limits ----------------------------------------------------------
def test_kill_switch_per_connection_and_for_everyone(rig):
    runner, sf, settings, fx, alerts = rig
    c1, _ = seed(sf, settings, fx, key="k1", instances=[{}])
    c2, _ = seed(sf, settings, fx, key="k2", instances=[{}])
    with sf() as db:
        conn = db.get(ExchangeConnectionRow, c1)
        conn.killed, conn.kill_handled = True, False
        db.commit()
    runner.step(NOW)
    runner.step(NOW + timedelta(minutes=1))
    assert fx.brokers["k1"].cancel_calls == 1 and not fx.brokers["k1"].orders
    assert fx.brokers["k2"].orders  # the other user carries on
    assert audit_actions(sf, connection_id=c1) == [("risk", "kill_executed")]

    with sf() as db:  # what the admin's "kill all" does
        for conn in db.scalars(select(ExchangeConnectionRow)):
            conn.kill_handled = False
        db.commit()
        set_control(db, global_kill="1")
    n2 = len(fx.brokers["k2"].orders)
    later = next_day(fx, "k2")
    assert runner.step(later) == settings.closed_loop_seconds
    runner.step(later + timedelta(minutes=1))
    assert fx.brokers["k1"].cancel_calls == 2 and fx.brokers["k2"].cancel_calls == 1
    assert len(fx.brokers["k2"].orders) == n2


def test_a_long_wait_is_cut_short_by_a_kill(rig):
    runner, sf, settings, fx, _ = rig
    cid, _ = seed(sf, settings, fx, instances=[{}])
    slept = []
    runner.sleep = slept.append
    runner.wait(settings.closed_loop_seconds)
    assert sum(slept) == settings.closed_loop_seconds and max(slept) == settings.loop_seconds
    slept.clear()
    with sf() as db:
        conn = db.get(ExchangeConnectionRow, cid)
        conn.killed, conn.kill_handled = True, False
        db.commit()
    runner.wait(settings.closed_loop_seconds)
    assert slept == [settings.loop_seconds]


def test_daily_loss_pauses_one_strategy_until_resumed(rig):
    runner, sf, settings, fx, alerts = rig
    wide = {"max_position_pct": 0.95}
    cid, (a, b) = seed(sf, settings, fx, instances=[
        {"name": "A", "symbols": ["AAA"], "allocation_pct": 0.5, **wide},
        {"name": "B", "symbols": ["BBB"], "allocation_pct": 0.5, **wide},
    ])
    runner.step(NOW)
    crash = next_day(fx, "k1", move={"AAA": 0.90})  # AAA opens 10% down; BBB is normal
    n = len(fx.brokers["k1"].orders)
    runner.step(crash)
    with sf() as db:
        ia, ib = db.get(StrategyInstanceRow, a), db.get(StrategyInstanceRow, b)
        assert ia.paused and "daily loss" in ia.pause_reason
        assert not ib.paused
    assert audit_actions(sf, instance_id=a).count(("risk", "strategy_paused")) == 1
    runner.step(crash + timedelta(minutes=6))
    assert audit_actions(sf, instance_id=a).count(("risk", "strategy_paused")) == 1  # sticky, said once
    assert not [o for o in list(fx.brokers["k1"].orders)[n:] if f"-i{a}-" in o]

    with sf() as db:  # what Resume does
        ia = db.get(StrategyInstanceRow, a)
        ia.paused, ia.pause_reason, ia.baseline_at = False, "", crash + timedelta(minutes=7)
        db.commit()
    runner.step(crash + timedelta(minutes=12))
    with sf() as db:
        assert not db.get(StrategyInstanceRow, a).paused  # measured afresh from the resume point


def test_drawdown_pauses_a_strategy(rig):
    runner, sf, settings, fx, _ = rig
    cid, (iid,) = seed(sf, settings, fx, instances=[{"max_daily_loss_pct": 0.5}])
    with sf() as db:
        db.add(SnapshotRow(ts=NOW - timedelta(days=10), user_id=1, connection_id=cid, instance_id=iid, equity=1250, cash=1250))
        db.commit()
    runner.step(NOW)
    with sf() as db:
        inst = db.get(StrategyInstanceRow, iid)
        assert inst.paused and "drawdown" in inst.pause_reason
    assert not fx.brokers["k1"].orders


def test_changing_a_slice_size_is_not_mistaken_for_a_loss(rig, env):
    runner, sf, settings, fx, _ = rig
    cid, (iid,) = seed(sf, settings, fx, instances=[{}])
    runner.step(NOW)
    later = next_day(fx, "k1")
    with sf() as db:  # the API does exactly this when budget or allocation changes
        db.get(ExchangeConnectionRow, cid).budget = 500
        db.get(StrategyInstanceRow, iid).baseline_at = later - timedelta(minutes=1)
        db.commit()
    runner.step(later)
    with sf() as db:
        assert not db.get(StrategyInstanceRow, iid).paused
    # ...and it sold down to fit the smaller budget.
    prices = fx.closes(later.date())
    held = sum(p.qty * prices[s] for s, p in slice_of(sf, iid, 500).positions.items())
    assert held <= 0.95 * 500 * 1.03
    with sf() as db:
        assert db.scalar(select(FillRow).where(FillRow.side == "sell")) is not None
