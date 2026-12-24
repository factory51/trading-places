from __future__ import annotations

import logging
import time
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pandas as pd
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError

from ..alerts import Alerter
from ..core.broker import BarSource, Broker
from ..core.models import SELL, Account, Order, OrderIntent, Position
from ..core.rebalance import cap_weights, orders_for_targets
from ..db import EquitySnapshot, OrderRow, PositionRow, RunRow, get_control, set_control
from ..risk.guard import RiskGuard
from ..strategies.base import Context, Strategy

log = logging.getLogger("autotrader.runner")
NY = ZoneInfo("America/New_York")
OPEN_STATUSES = ("new", "accepted", "pending_new", "partially_filled")
SNAPSHOT_EVERY = timedelta(minutes=5)
MAX_BAR_AGE_DAYS = 5


class Runner:
    """One `tick` is one pass of the loop: check the switches, record the
    account, enforce the loss limits and, once per trading day, rebalance."""

    def __init__(self, settings, broker: Broker, bars: BarSource, strategy: Strategy, guard: RiskGuard,
                 alerter: Alerter, session_factory, sleep=time.sleep):
        self.settings = settings
        self.broker = broker
        self.bars = bars
        self.strategy = strategy
        self.guard = guard
        self.alerter = alerter
        self.sf = session_factory
        self.sleep = sleep
        self._last_snapshot: datetime | None = None
        self._bench_price: float | None = None

    # ------------------------------------------------------------------ tick
    def tick(self, now: datetime | None = None) -> str:
        now = now or datetime.now(timezone.utc)
        with self.sf() as s:
            ctl = get_control(s)

        if self.settings.kill_switch or ctl.get("kill") == "1":
            if ctl.get("kill_handled") != "1":
                n = self.broker.cancel_all_orders()
                with self.sf() as s:
                    set_control(s, kill="1", kill_handled="1")
                self.alerter.alert(f"KILL SWITCH: cancelled {n} open orders. No orders will be placed until it is cleared.")
            return "killed"

        account = self.broker.get_account()
        positions = self.broker.get_positions()
        self._snapshot(now, account, positions)
        self._sync_orders()

        paused = ctl.get("paused") == "1"
        if not paused:
            day_start, peak = self._loss_baselines(now, account, ctl.get("resumed_at"))
            reason = self.guard.halt_reason(account.equity, day_start, peak)
            if reason:
                with self.sf() as s:
                    set_control(s, paused="1", pause_reason=reason)
                self.alerter.alert(f"TRADING PAUSED: {reason}. Resume from the dashboard.")
                paused = True
        if paused:
            return "paused"

        if not self.broker.is_market_open():
            return "closed"
        ny = now.astimezone(NY)
        if ny.strftime("%H:%M") < self.settings.run_after_ny:
            return "waiting"
        today = ny.date()
        with self.sf() as s:
            if s.scalar(select(RunRow).where(RunRow.trade_date == today, RunRow.strategy == self.strategy.name)):
                return "done"
        return self._rebalance(today, account, positions)

    # ------------------------------------------------------------- rebalance
    def _rebalance(self, today: date, account: Account, positions: dict[str, Position]) -> str:
        name = self.strategy.name
        with self.sf() as s:
            s.add(RunRow(trade_date=today, strategy=name, status="started"))
            try:
                s.commit()
            except IntegrityError:
                return "done"  # another process got there first
        try:
            detail = self._do_rebalance(today, account, positions)
            status = "done"
            self.alerter.alert(f"Rebalance {today} ({name}): {detail}")
        except Exception as e:  # noqa: BLE001 - anything here must stop the day, not the loop
            log.exception("rebalance failed")
            status, detail = "error", f"{type(e).__name__}: {e}"
            self.alerter.alert(f"REBALANCE FAILED {today} ({name}): {detail}. No retry today.")
        with self.sf() as s:
            run = s.scalar(select(RunRow).where(RunRow.trade_date == today, RunRow.strategy == name))
            run.status, run.detail = status, detail
            s.commit()
        return status

    def _do_rebalance(self, today: date, account: Account, positions: dict[str, Position]) -> str:
        symbols = self.settings.symbol_list
        history = self._history(symbols, today)
        prices = {s: float(df["close"].iloc[-1]) for s, df in history.items()}

        lim = self.guard.limits
        weights = self.strategy.target_weights(Context(history, positions))
        weights = cap_weights(weights, lim.max_position_pct, lim.max_gross_exposure_pct)
        intents = orders_for_targets(weights, account.equity, positions, prices, self.settings.min_trade_value,
                                     self.settings.rebalance_band_pct, lim.max_gross_exposure_pct)
        with self.sf() as s:
            orders_today = s.scalar(select(func.count()).select_from(OrderRow).where(OrderRow.trade_date == today)) or 0
        approved, rejected = self.guard.check_batch(intents, account, positions, prices, orders_today)
        for r in rejected:
            self.alerter.alert(f"Order rejected by risk guard: {r.intent.side} {r.intent.qty} {r.intent.symbol}: {r.reason}")

        def cid(it: OrderIntent) -> str:
            return f"at-{today:%Y%m%d}-{self.strategy.name}-{it.symbol}-{it.side}"

        sells = [replace(it, client_order_id=cid(it)) for it in approved if it.side == SELL]
        buys = [replace(it, client_order_id=cid(it)) for it in approved if it.side != SELL]
        for it in sells:
            self._submit(it, today)
        if sells and buys:
            self._wait_for_fills([it.client_order_id for it in sells])
        for it in buys:
            self._submit(it, today)
        self._sync_orders()
        self._save_positions(self.broker.get_positions(), datetime.now(timezone.utc))
        return f"{len(sells)} sells, {len(buys)} buys, {len(rejected)} rejected"

    def _history(self, symbols: list[str], today: date) -> dict[str, pd.DataFrame]:
        """Completed daily bars only: today's partial bar is dropped."""
        start = today - timedelta(days=int(self.strategy.lookback * 1.6) + 15)
        wanted = sorted(set(symbols) | {self.settings.benchmark})
        bars = self.bars.get_daily_bars(wanted, start, today)
        cutoff = pd.Timestamp(today)
        history = {}
        for sym in symbols:
            df = bars[sym]
            df = df[df.index < cutoff]
            if len(df) < self.strategy.lookback:
                raise RuntimeError(f"{sym}: {len(df)} bars, strategy needs {self.strategy.lookback}")
            age = (cutoff - df.index[-1]).days
            if age > MAX_BAR_AGE_DAYS:
                raise RuntimeError(f"{sym}: latest bar is {age} days old")
            history[sym] = df
        bench = bars[self.settings.benchmark]
        if len(bench):
            self._bench_price = float(bench["close"].iloc[-1])
        return history

    # --------------------------------------------------------------- helpers
    def _submit(self, intent: OrderIntent, today: date) -> Order:
        order = self.broker.submit_order(intent)
        with self.sf() as s:
            row = s.scalar(select(OrderRow).where(OrderRow.client_order_id == intent.client_order_id))
            if row is None:
                row = OrderRow(
                    client_order_id=intent.client_order_id, trade_date=today, strategy=self.strategy.name,
                    mode=self.settings.mode, symbol=intent.symbol, side=intent.side, qty=intent.qty, status="new",
                )
                s.add(row)
            self._copy(order, row)
            s.commit()
        return order

    @staticmethod
    def _copy(order: Order, row: OrderRow) -> None:
        row.broker_order_id = order.broker_order_id
        row.status = order.status
        row.filled_qty = order.filled_qty
        row.filled_avg_price = order.filled_avg_price

    def _wait_for_fills(self, client_ids: list[str], timeout: float = 60.0) -> None:
        waited = 0.0
        while waited < timeout:
            orders = [self.broker.get_order(c) for c in client_ids]
            if all(o is None or not o.is_open for o in orders):
                return
            self.sleep(2.0)
            waited += 2.0
        log.warning("sells still open after %ss; placing buys anyway", timeout)

    def _sync_orders(self) -> None:
        with self.sf() as s:
            for row in s.scalars(select(OrderRow).where(OrderRow.status.in_(OPEN_STATUSES))).all():
                order = self.broker.get_order(row.client_order_id)
                if order is None or order.status == row.status:
                    continue
                self._copy(order, row)
                if order.status == "filled":
                    self.alerter.alert(
                        f"Filled: {row.side} {order.filled_qty:g} {row.symbol} @ {order.filled_avg_price:.2f}"
                    )
            s.commit()

    def _snapshot(self, now: datetime, account: Account, positions: dict[str, Position]) -> None:
        self._save_positions(positions, now)
        with self.sf() as s:
            if self._last_snapshot is None or now - self._last_snapshot >= SNAPSHOT_EVERY:
                s.add(EquitySnapshot(ts=now, equity=account.equity, cash=account.cash, benchmark_price=self._bench_price))
                self._last_snapshot = now
            s.commit()

    def _save_positions(self, positions: dict[str, Position], now: datetime) -> None:
        with self.sf() as s:
            s.execute(delete(PositionRow))
            for p in positions.values():
                s.add(PositionRow(symbol=p.symbol, qty=p.qty, avg_price=p.avg_price, market_value=p.market_value, updated_at=now))
            s.commit()

    def _loss_baselines(self, now: datetime, account: Account, resumed_at: str | None) -> tuple[float | None, float | None]:
        """(equity the daily loss is measured from, peak equity for drawdown).

        After a manual resume both are measured from the resume point, so a
        limit that already tripped does not trip again on the next tick.
        """
        since = datetime.fromisoformat(resumed_at) if resumed_at else None
        with self.sf() as s:
            q = select(func.max(EquitySnapshot.equity))
            first = None
            if since:
                q = q.where(EquitySnapshot.ts >= since)
                first = s.scalar(
                    select(EquitySnapshot.equity).where(EquitySnapshot.ts >= since).order_by(EquitySnapshot.ts).limit(1)
                )
            peak = s.scalar(q)
        day_start = account.last_equity
        if since and since.astimezone(NY).date() == now.astimezone(NY).date():
            day_start = first
        return day_start, peak

    # ------------------------------------------------------------------ loop
    def run_forever(self) -> None:
        last_error = ""
        while True:
            try:
                self.tick()
                last_error = ""
            except Exception as e:  # noqa: BLE001 - the loop must survive broker and network errors
                log.exception("tick failed")
                msg = f"{type(e).__name__}: {e}"
                if msg != last_error:
                    self.alerter.alert(f"Runner error: {msg}")
                    last_error = msg
            self.sleep(self.settings.loop_seconds)
