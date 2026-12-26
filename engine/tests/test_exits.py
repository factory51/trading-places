"""Profit target, stop-loss, longest holding and the wait before buying again."""
from datetime import date, timedelta

import pandas as pd
import pytest
from sqlalchemy import select

from autotrader.backtest.engine import run_backtest
from autotrader.core.models import Position
from autotrader.db import AuditRow, StrategyInstanceRow
from autotrader.runner.loop import Runner
from autotrader.strategies.exits import ExitRules, apply_exits, clean_exits
from autotrader.strategies.library import BuyAndHold
from conftest import NOW, admin_client, invite_user, seed

DAY = date(2024, 6, 12)


def run(rules, price, cost=100.0, opened=DAY - timedelta(days=3), today=DAY, state=None, weight=0.5):
    positions = {"AAA": Position("AAA", 1.0, cost)}
    return apply_exits(rules, {"AAA": weight, "BBB": 0.5}, {"AAA": "Wanted."}, positions, {"AAA": price, "BBB": 50.0},
                       {"AAA": opened}, today, state or {})


def test_each_rule_sells_and_says_why():
    rules = ExitRules(take_profit_pct=0.03, stop_loss_pct=0.05, max_hold_days=10, rebuy_wait_days=5)
    weights, reasons, state, hit = run(rules, 103.5)
    assert weights == {"AAA": 0.0, "BBB": 0.5}  # only the holding is touched
    assert reasons["AAA"] == "Last close 103.50 is 3.5% above its cost of 100.00, past the profit target of 3%, so it is sold."
    assert state == {"AAA": {"date": "2024-06-12", "why": "profit target of 3%"}}
    assert hit == [{"symbol": "AAA", "why": "profit target of 3%", "gain_pct": 3.5, "days_held": 3}]

    weights, reasons, state, _ = run(rules, 94.0)
    assert weights["AAA"] == 0 and "past the stop-loss of 5%" in reasons["AAA"] and state["AAA"]["why"] == "stop-loss of 5%"

    weights, reasons, _, hit = run(rules, 101.0, opened=DAY - timedelta(days=10))
    assert weights["AAA"] == 0 and reasons["AAA"].startswith("Held for 10 days, the longest allowed is 10") and hit[0]["days_held"] == 10

    weights, reasons, state, hit = run(rules, 101.0)  # nothing reached: the strategy's wish stands, with the distance shown
    assert weights["AAA"] == 0.5 and state == {} and hit == []
    assert reasons["AAA"] == "Wanted. Last close 101.00 is 1.0% above its cost of 100.00 (profit target 3%, stop-loss 5%, day 3 of at most 10)."


def test_a_sold_symbol_is_left_alone_for_the_waiting_time():
    rules = ExitRules(take_profit_pct=0.03, rebuy_wait_days=5)
    state = {"AAA": {"date": "2024-06-12", "why": "profit target of 3%"}}

    def later(days, held=False):
        positions = {"AAA": Position("AAA", 1.0, 100.0)} if held else {}
        return apply_exits(rules, {"AAA": 0.5}, {"AAA": "Wanted."}, positions, {"AAA": 100.0}, {}, DAY + timedelta(days=days), state)

    weights, reasons, kept, _ = later(4)
    assert weights["AAA"] == 0 and kept == state
    assert reasons["AAA"] == "Sold on 2024-06-12 (profit target of 3%). It is not bought again before 2024-06-17."
    weights, reasons, kept, _ = later(5)
    assert weights["AAA"] == 0.5 and kept == {} and reasons["AAA"] == "Wanted."
    weights, reasons, _, _ = later(0, held=True)  # the sale has not gone through yet
    assert weights["AAA"] == 0 and reasons["AAA"] == "Being sold (profit target of 3%)."
    # No rules: nothing changes and old memory is dropped.
    assert apply_exits(ExitRules(), {"AAA": 0.5}, {}, {}, {}, {}, DAY, state)[::2] == ({"AAA": 0.5}, {})


def test_settings_are_validated():
    assert clean_exits({"take_profit_pct": 0.03, "stop_loss_pct": "", "max_hold_days": None, "rebuy_wait_days": 5}) == {
        "take_profit_pct": 0.03, "rebuy_wait_days": 5}
    assert clean_exits({"take_profit_pct": 0, "rebuy_wait_days": 3}) == {}  # a wait alone does nothing
    assert clean_exits(None) == {}
    for bad in ({"take_profit_pct": -0.1}, {"stop_loss_pct": 0.95}, {"max_hold_days": 0.5 - 1}, {"rebuy_wait_days": 400, "stop_loss_pct": 0.1},
                {"take_profit_pct": "lots"}, {"sell_everything": 1}):
        with pytest.raises(ValueError):
            clean_exits(bad)


def test_runner_sells_at_the_target_and_waits(env):
    sf, settings, fx = env
    cid, (iid,) = seed(sf, settings, fx, instances=[{"symbols": ["AAA", "BBB"], "exits": {"take_profit_pct": 0.02, "rebuy_wait_days": 3}}])
    broker = fx.brokers["k1"]
    runner = Runner(settings, sf, {"fake": fx.spec}, sleep=lambda _: None)
    runner.step(NOW)
    assert set(broker.get_positions()) == {"AAA", "BBB"}
    cost = broker.get_positions()["AAA"].avg_price

    history = runner._history

    def risen(*args):  # the latest close: AAA 5% above what it cost, BBB where it was bought
        out = history(*args)
        for sym in out:
            out[sym] = out[sym].copy()
            out[sym].iloc[-1, out[sym].columns.get_loc("close")] = cost * 1.05 if sym == "AAA" else broker.get_positions()["BBB"].avg_price
        return out

    runner._history = risen
    broker.set_prices({"AAA": cost * 1.05, "BBB": broker.get_positions()["BBB"].avg_price})
    runner.step(NOW + timedelta(days=1))
    assert set(broker.get_positions()) == {"BBB"}
    with sf() as db:
        inst = db.get(StrategyInstanceRow, iid)
        assert inst.exit_state == {"AAA": {"date": "2024-06-13", "why": "profit target of 2%"}}
        detail = db.scalar(select(AuditRow).where(AuditRow.action == "rebalance").order_by(AuditRow.id.desc())).detail
        assert detail["exits"][0]["symbol"] == "AAA" and "past the profit target of 2%" in detail["reasons"]["AAA"]
        assert detail["exit_rules"] == {"take_profit_pct": 0.02, "rebuy_wait_days": 3}
    runner.step(NOW + timedelta(days=2))  # buy and hold wants it back, the wait says no
    assert set(broker.get_positions()) == {"BBB"}
    with sf() as db:
        detail = db.scalar(select(AuditRow).where(AuditRow.action == "rebalance").order_by(AuditRow.id.desc())).detail
        assert detail["reasons"]["AAA"] == "Sold on 2024-06-13 (profit target of 2%). It is not bought again before 2024-06-16."
    runner.step(NOW + timedelta(days=5))  # Monday 17th: free again
    assert set(broker.get_positions()) == {"AAA", "BBB"}
    with sf() as db:
        assert db.get(StrategyInstanceRow, iid).exit_state == {}


def test_exit_settings_through_the_api(env):
    a = invite_user(admin_client(), "a@example.test")
    cid = a.post("/api/connections", json={"exchange": "fake", "credentials": {"key": "KA", "secret": "good-secret"}, "budget": 500}).json()["id"]
    base = {"strategy": "buy_and_hold", "symbols": ["AAA"], "allocation_pct": 0.5}
    assert set(a.get("/api/strategies").json()["exit_settings"]) == {"take_profit_pct", "stop_loss_pct", "max_hold_days", "rebuy_wait_days"}
    refused = a.post(f"/api/connections/{cid}/instances", json=base | {"exits": {"stop_loss_pct": 2}})
    assert refused.status_code == 400 and "Stop-loss (%) must be between" in refused.json()["detail"]
    made = a.post(f"/api/connections/{cid}/instances", json=base | {"exits": {"take_profit_pct": 0.03}}).json()
    assert made["exits"] == {"take_profit_pct": 0.03}
    assert a.patch(f"/api/instances/{made['id']}", json={"name": "x"}).json()["exits"] == {"take_profit_pct": 0.03}  # untouched unless sent
    changed = a.patch(f"/api/instances/{made['id']}", json={"exits": {"stop_loss_pct": 0.05, "max_hold_days": 7}}).json()
    assert changed["exits"] == {"stop_loss_pct": 0.05, "max_hold_days": 7}
    log = a.get("/api/audit", params={"category": "config"}).json()
    log = log["rows"] if isinstance(log, dict) else log
    assert any(r["action"] == "strategy_updated" and "exits" in r["detail"] for r in log)
    assert a.patch(f"/api/instances/{made['id']}", json={"exits": {}}).json()["exits"] == {}


def test_backtest_applies_exit_rules():
    days = pd.bdate_range("2024-01-01", periods=40)
    closes = [100 + i for i in range(40)]  # rises 1 a day
    bars = {"AAA": pd.DataFrame({"open": closes, "high": closes, "low": closes, "close": closes, "volume": 1.0}, index=days)}
    plain = run_backtest(BuyAndHold(), bars, slippage_bps=0)
    capped = run_backtest(BuyAndHold(), bars, slippage_bps=0, exits=ExitRules(take_profit_pct=0.05, rebuy_wait_days=7))
    assert "exits" not in plain.metrics and [t["side"] for t in plain.trades] == ["buy"]
    assert capped.metrics["exits"] >= 2 and [t["side"] for t in capped.trades][:3] == ["buy", "sell", "buy"]
    first_buy, first_sell = capped.trades[0], capped.trades[1]
    assert first_sell["price"] / first_buy["price"] >= 1.05  # never sold below the target
    assert capped.equity.iloc[-1] < plain.equity.iloc[-1]  # in a steady rise, taking profit early costs money


def test_any_user_can_backtest_on_their_own_connection(env):
    admin = admin_client()
    a, b = invite_user(admin, "a@example.test"), invite_user(admin, "b@example.test")
    cid = a.post("/api/connections", json={"exchange": "fake", "credentials": {"key": "KA", "secret": "good-secret"}, "budget": 500}).json()["id"]
    body = {"strategy": "mean_reversion", "params": {"window": 10, "entry_z": 1.0}, "symbols": ["AAA", "BBB"], "allocation_pct": 0.5,
            "years": 2, "exits": {"take_profit_pct": 0.02, "rebuy_wait_days": 2}}
    r = a.post(f"/api/connections/{cid}/backtest", json=body)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["start_cash"] == 250 and out["currency"] == "USD" and out["days"] > 300
    assert out["points"][0][1] == pytest.approx(250, abs=1) and len(out["points"]) <= 402 and out["points"][-1][0] == out["to"]
    assert out["trades"] > 0 and out["exit_sales"] > 0 and 0 < out["days_invested_pct"] <= 1
    assert out["strategy"]["end_value"] == out["points"][-1][1] and out["hold"]["end_value"] == out["points"][-1][2]
    assert set(out["strategy"]) >= {"total_return", "cagr", "max_drawdown"} and out["hold"]["total_return"] != out["strategy"]["total_return"]
    again = a.post(f"/api/connections/{cid}/backtest", json=body).json()
    assert again["strategy"] == out["strategy"]  # the same question gives the same answer

    assert b.post(f"/api/connections/{cid}/backtest", json=body).status_code == 404  # not someone else's connection
    assert a.post(f"/api/connections/{cid}/backtest", json=body | {"years": 50}).status_code == 400
    assert a.post(f"/api/connections/{cid}/backtest", json=body | {"params": {"window": 9999}}).status_code == 400
    assert a.post(f"/api/connections/{cid}/backtest", json=body | {"exits": {"stop_loss_pct": 7}}).status_code == 400
    short = a.post(f"/api/connections/{cid}/backtest", json=body | {"strategy": "ma_trend", "params": {"window": 300}, "years": 0.5})
    assert short.status_code == 200 or "price history" in short.json()["detail"]
    assert a.get(f"/api/connections/{cid}/instances").json() == []  # a test adds nothing
    log = a.get("/api/audit", params={"category": "decision"}).json()
    log = log["rows"] if isinstance(log, dict) else log
    assert [r["action"] for r in log].count("backtest_run") >= 2
