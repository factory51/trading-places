from datetime import date

import pandas as pd
import pytest

from autotrader.backtest.engine import compute_metrics, run_backtest
from autotrader.brokers.simulated import SimulatedBroker
from autotrader.config import LIVE_ACK, Settings
from autotrader.core.models import BUY, SELL, Account, OrderIntent, Position
from autotrader.core.rebalance import cap_weights, orders_for_targets
from autotrader.data.sources import CachedBars, SyntheticBars
from autotrader.risk.guard import RiskGuard, RiskLimits
from autotrader.strategies.base import Context, Strategy
from autotrader.strategies.library import BuyAndHold, MATrend, MeanReversion


def frame(closes, opens=None):
    idx = pd.bdate_range("2024-01-01", periods=len(closes))
    opens = opens or closes
    return pd.DataFrame({"open": opens, "high": closes, "low": closes, "close": closes, "volume": 1.0}, index=idx).astype(float)


# --- simulated broker -------------------------------------------------------
def test_sim_buy_sell_accounting_with_fees_and_slippage():
    b = SimulatedBroker(1000, fee_bps=10, slippage_bps=100)
    b.set_prices({"A": 100})
    o = b.submit_order(OrderIntent("A", BUY, 5))
    assert o.status == "filled" and o.filled_avg_price == pytest.approx(101)
    assert b.cash == pytest.approx(1000 - 505 - 0.505)
    b.set_prices({"A": 110})
    o = b.submit_order(OrderIntent("A", SELL, 5))
    assert o.filled_avg_price == pytest.approx(108.9)
    assert b.cash == pytest.approx(1000 - 505.505 + 544.5 - 0.5445)
    assert b.get_positions() == {}


def test_sim_never_borrows_or_shorts_and_is_idempotent():
    b = SimulatedBroker(100)
    b.set_prices({"A": 50})
    assert b.submit_order(OrderIntent("A", BUY, 10)).filled_qty == pytest.approx(2)
    assert b.cash == pytest.approx(0)
    assert b.submit_order(OrderIntent("A", SELL, 99)).filled_qty == pytest.approx(2)
    assert b.submit_order(OrderIntent("A", SELL, 1)).status == "rejected"
    first = b.submit_order(OrderIntent("A", BUY, 1, client_order_id="x"))
    again = b.submit_order(OrderIntent("A", BUY, 1, client_order_id="x"))
    assert first is again and b.get_positions()["A"].qty == pytest.approx(1)


# --- rebalancing ------------------------------------------------------------
def test_orders_for_targets_sells_first_and_ignores_unmanaged_symbols():
    positions = {"A": Position("A", 10, 10), "Z": Position("Z", 3, 10)}
    intents = orders_for_targets({"A": 0.0, "B": 0.5}, 1000, positions, {"A": 10, "B": 20, "Z": 10})
    assert [(i.symbol, i.side, i.qty) for i in intents] == [("A", SELL, 10), ("B", BUY, 25)]


def test_rebalance_band_ignores_small_drift_but_not_entries_or_exits():
    held = {"A": Position("A", 49, 10)}  # 49% against a 50% target
    assert orders_for_targets({"A": 0.5}, 1000, held, {"A": 10}, band=0.02) == []
    assert len(orders_for_targets({"A": 0.5}, 1000, held, {"A": 10})) == 1
    assert len(orders_for_targets({"A": 0.0, "B": 0.01}, 1000, held, {"A": 10, "B": 10}, band=0.02)) == 2


def test_rebalance_band_is_dropped_when_it_would_breach_total_exposure():
    held = {s: Position(s, 21, 10) for s in "ABCD"}  # four positions drifted to 21% each
    w = {s: 0.19 for s in "ABCDE"}
    prices = {s: 10 for s in "ABCDE"}
    intents = orders_for_targets(w, 1000, held, prices, band=0.02, max_gross=0.95)
    assert [i.side for i in intents] == [SELL] * 4 + [BUY]
    ok, bad = RiskGuard(LIMITS_5).check_batch(intents, Account(1000, 160), held, prices)
    assert not bad


def test_cap_weights():
    assert cap_weights({"A": 1.0}, 0.3, 0.95) == {"A": 0.3}
    capped = cap_weights({s: 0.3 for s in "ABCDE"}, 0.3, 0.9)
    assert sum(capped.values()) == pytest.approx(0.9)


# --- risk guard -------------------------------------------------------------
LIMITS = RiskLimits(0.30, 0.95, 0.03, 0.15, 3, frozenset({"A", "B", "C", "D"}))
LIMITS_5 = RiskLimits(0.30, 0.95, 0.03, 0.15, 20, frozenset("ABCDE"))
PRICES = {"A": 10.0, "B": 10.0, "C": 10.0, "D": 10.0, "X": 10.0}
ACCT = Account(equity=1000, cash=1000)


def reasons(intents, positions=None, **kw):
    ok, bad = RiskGuard(LIMITS).check_batch(intents, ACCT, positions or {}, PRICES, **kw)
    return ok, [r.reason for r in bad]


def test_guard_rejects_every_kind_of_over_limit_order():
    assert "allowlist" in reasons([OrderIntent("X", BUY, 1)])[1][0]
    assert "position would be" in reasons([OrderIntent("A", BUY, 40)])[1][0]
    assert "short selling" in reasons([OrderIntent("A", SELL, 1)])[1][0]
    assert "paused" in reasons([OrderIntent("A", BUY, 1)], paused=True)[1][0]
    assert "daily order limit" in reasons([OrderIntent("A", BUY, 1)], orders_today=3)[1][0]
    assert "positive" in reasons([OrderIntent("A", BUY, 0)])[1][0]
    held = {s: Position(s, 30, 10) for s in "ABC"}  # 90% invested
    assert "total exposure" in reasons([OrderIntent("D", BUY, 20)], held)[1][0]


def test_guard_counts_orders_within_a_batch_and_lets_sells_make_room():
    ok, bad = reasons([OrderIntent(s, BUY, 1) for s in "ABCD"])
    assert len(ok) == 3 and "daily order limit" in bad[0]
    held = {s: Position(s, 30, 10) for s in "ABC"}
    ok, bad = reasons([OrderIntent("A", SELL, 30), OrderIntent("D", BUY, 30)], held)
    assert len(ok) == 2 and not bad


def test_guard_halts():
    g = RiskGuard(LIMITS)
    assert g.halt_reason(1000, 1000, 1000) is None
    assert "daily loss" in g.halt_reason(969, 1000, 1000)
    assert "drawdown" in g.halt_reason(850, 855, 1000)


# --- backtest ---------------------------------------------------------------
def test_buy_and_hold_matches_hand_calculation():
    closes = [100, 102, 101, 105, 110]
    opens = [100, 101, 102, 104, 108]
    r = run_backtest(BuyAndHold(), {"A": frame(closes, opens)}, start_cash=1000, slippage_bps=0)
    # Decided at close of day 0, bought at the open of day 1 (101), marked at 110.
    assert r.equity.iloc[0] == 1000
    assert r.equity.iloc[-1] == pytest.approx(1000 / 101 * 110, rel=1e-4)
    assert len(r.trades) == 1 and r.trades[0]["price"] == 101


def test_backtest_has_no_lookahead():
    """A strategy that tries to buy on the day's close can only get the next open."""

    class Peek(Strategy):
        name, lookback = "peek", 1

        def target_weights(self, ctx: Context):
            df = ctx.history["A"]
            self.seen = len(df)
            return {"A": 1.0 if df["close"].iloc[-1] > 150 else 0.0}

    s = Peek()
    r = run_backtest(s, {"A": frame([100, 100, 200, 200], [100, 100, 100, 190])}, slippage_bps=0)
    assert r.trades == [{"date": "2024-01-04", "symbol": "A", "side": "buy", "qty": 5.0, "price": 190}]  # sized on the 200 close, filled at the 190 open
    assert s.seen == 3  # never shown the final bar before it could trade on it


def test_backtest_costs_reduce_returns_and_limits_apply():
    bars = SyntheticBars(seed=1).get_daily_bars(["A", "B"], date(2015, 1, 1), date(2020, 1, 1))
    free = run_backtest(MATrend(50), bars, slippage_bps=0)
    costly = run_backtest(MATrend(50), bars, slippage_bps=20, fee_bps=10)
    assert costly.equity.iloc[-1] < free.equity.iloc[-1] and costly.fees > 0
    limits = RiskLimits(0.10, 0.95, 0.03, 0.15, 10**9, frozenset({"A", "B"}))
    r = run_backtest(BuyAndHold(), bars, limits=limits, slippage_bps=0)
    # 2 symbols capped at 10% each: at least ~80% stays in cash.
    assert r.equity.iloc[-1] < run_backtest(BuyAndHold(), bars, slippage_bps=0).equity.iloc[-1]
    assert r.rejections == 0


def test_backtest_halts_like_live():
    limits = RiskLimits(1.0, 1.0, 0.03, 0.15, 10**9, frozenset({"A"}))
    closes = [100, 100, 100, 90, 120, 130]
    r = run_backtest(BuyAndHold(), {"A": frame(closes)}, limits=limits, enforce_halts=True, slippage_bps=0)
    assert r.halted and "daily loss" in r.halted


def test_metrics():
    eq = pd.Series([100, 110, 99, 120], index=pd.bdate_range("2024-01-01", periods=4))
    m = compute_metrics(eq)
    assert m["total_return"] == pytest.approx(0.2)
    assert m["max_drawdown"] == pytest.approx(0.1)


def test_strategies_signal_as_described():
    up, down = frame(list(range(100, 130))), frame(list(range(130, 100, -1)))
    assert MATrend(20).target_weights(Context({"U": up, "D": down}, {})) == {"U": 0.5, "D": 0.0}
    dip = frame([100.0] * 19 + [90.0])
    mr = MeanReversion(20, 1.5)
    assert mr.target_weights(Context({"A": dip}, {})) == {"A": 1.0}
    mild = frame([100.0, 101.0] * 9 + [100.0, 100.2])
    assert mr.target_weights(Context({"A": mild}, {})) == {"A": 0.0}
    assert mr.target_weights(Context({"A": frame([100.0, 101.0] * 10)}, {"A": Position("A", 1, 100)})) == {"A": 0.0}


def test_cache_round_trip(tmp_path):
    class Counting(SyntheticBars):
        calls = 0

        def get_daily_bars(self, *a):
            Counting.calls += 1
            return super().get_daily_bars(*a)

    c = CachedBars(Counting(), tmp_path)
    a = c.get_daily_bars(["A"], date(2020, 1, 1), date(2021, 1, 1))["A"]
    b = c.get_daily_bars(["A"], date(2020, 6, 1), date(2020, 12, 1))["A"]
    assert Counting.calls == 1 and b.index[0] >= pd.Timestamp("2020-06-01")
    pd.testing.assert_frame_equal(a.loc[b.index], b, check_freq=False)
    c.get_daily_bars(["A"], date(2020, 1, 1), date(2021, 1, 2))
    assert Counting.calls == 2


# --- live gate --------------------------------------------------------------
def test_live_mode_is_refused():
    Settings(_env_file=None, mode="paper").check_mode()
    for kw in ({"mode": "live"}, {"mode": "live", "allow_live_trading": LIVE_ACK}, {"mode": "yolo"}):
        with pytest.raises(RuntimeError):
            Settings(_env_file=None, **kw).check_mode()


def test_strategies_explain_each_decision_in_words():
    import pandas as pd

    from autotrader.core.models import Position
    from autotrader.strategies.base import Context
    from autotrader.strategies.library import BuyAndHold, MATrend, MeanReversion

    def frame(closes):
        idx = pd.bdate_range("2024-01-01", periods=len(closes))
        return pd.DataFrame({"open": closes, "high": closes, "low": closes, "close": closes, "volume": 1.0}, index=idx)

    rising, falling = frame([100.0] * 9 + [110.0]), frame([100.0] * 9 + [90.0])
    ctx = Context({"UP": rising, "DOWN": falling}, {})
    trend = MATrend(window=10)
    why = trend.explain(ctx)
    assert why["UP"] == "Last close 110.00 is 8.9% above its 10-day average of 101.00, so it is held."
    assert why["DOWN"] == "Last close 90.00 is 9.1% below its 10-day average of 99.00, so it is not held."
    # The words always agree with what the strategy actually does.
    assert {s: w > 0 for s, w in trend.target_weights(ctx).items()} == {s: text.endswith("so it is held.") for s, text in why.items()}

    dip = MeanReversion(window=10, entry_z=1.5)
    why = dip.explain(ctx)
    assert "past the entry distance of 1.5, so it is bought." in why["DOWN"] and "so it is not held." in why["UP"]
    assert dip.target_weights(ctx)["DOWN"] > 0 and dip.target_weights(ctx)["UP"] == 0
    held = Context(ctx.history, {"DOWN": Position("DOWN", 1.0, 95.0)})
    assert "Already held: kept until the price is back at the average." in dip.explain(held)["DOWN"]
    flat = Context({"FLAT": frame([100.0] * 10)}, {})
    assert "Not enough price movement" in dip.explain(flat)["FLAT"]
    assert set(BuyAndHold().explain(ctx)) == {"UP", "DOWN"}


def test_rsi_pullback_buys_a_dip_in_an_uptrend_and_sells_the_bounce():
    import pandas as pd

    from autotrader.core.models import Position
    from autotrader.strategies.base import Context
    from autotrader.strategies.library import RSIPullback, clean_params, make_strategy, rsi

    def frame(closes):
        idx = pd.bdate_range("2023-01-02", periods=len(closes))
        return pd.DataFrame({"open": closes, "high": closes, "low": closes, "close": closes, "volume": 1.0}, index=idx)

    assert rsi(pd.Series([1.0, 2, 3, 4]), 2) == 100 and rsi(pd.Series([4.0, 3, 2, 1]), 2) == 0
    assert 0 < rsi(pd.Series([10.0, 11, 10.5, 11.5, 11.2]), 2) < 100

    rise = [100 + i * 0.5 for i in range(60)]  # a steady uptrend to 129.5
    dipped = frame(rise + [127.0, 125.0])  # two sharp down days, still above the long average
    calm = frame(rise + [130.0, 130.5])
    falling = frame([130 - i * 0.5 for i in range(60)] + [98.0, 96.0])  # a dip, but in a downtrend
    s = RSIPullback(rsi_length=2, entry_rsi=10, trend_window=50, exit_window=5)
    ctx = Context({"DIP": dipped, "CALM": calm, "DOWN": falling}, {})
    weights, why = s.target_weights(ctx), s.explain(ctx)
    assert weights["DIP"] > 0 and weights["CALM"] == 0 and weights["DOWN"] == 0
    assert "a sharp dip, so it is bought." in why["DIP"] and "under 10" in why["DIP"]
    assert "It is bought only on a sharp dip" in why["CALM"] and "not in an uptrend, so dips are not bought." in why["DOWN"]

    held = {"DIP": Position("DIP", 1.0, 125.0)}
    still_low = Context({"DIP": dipped}, held)
    assert s.target_weights(still_low)["DIP"] > 0 and "so it is kept until it closes above it." in s.explain(still_low)["DIP"]
    bounced = Context({"DIP": frame(rise + [127.0, 125.0, 131.0])}, held)
    assert s.target_weights(bounced)["DIP"] == 0 and "the bounce has come, so it is sold." in s.explain(bounced)["DIP"]
    short = Context({"DIP": frame(rise[:20])}, {})
    assert s.target_weights(short)["DIP"] == 0 and "Not enough price history" in s.explain(short)["DIP"]

    assert clean_params("rsi_pullback", {}) == {"rsi_length": 2, "entry_rsi": 10.0, "trend_window": 200, "exit_window": 5}
    assert make_strategy("rsi_pullback", **clean_params("rsi_pullback", {"entry_rsi": 25})).entry_rsi == 25
