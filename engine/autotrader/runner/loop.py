from __future__ import annotations

import logging
import time
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone

import httpx
import pandas as pd
import requests
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import audit, crypto
from ..brokers.logged import CallRecorder, LoggedBars, LoggedBroker
from ..core.broker import BarSource, Broker
from ..core.models import BUY, SELL, Account, Order, OrderIntent
from ..core.rebalance import cap_weights, orders_for_targets
from ..data.sources import CachedBars
from ..db import (ExchangeConnectionRow, FillRow, InstanceRunRow, OrderRow, SnapshotRow, StrategyInstanceRow, UserRow,
                  aware, get_control)
from ..exchanges.registry import ExchangeSpec
from ..ledger import Slice, apply_order_update, build_slice, instance_fills, held_since
from ..strategies.exits import ExitRules, apply_exits
from ..risk.guard import Rejection, RiskGuard, RiskLimits
from ..strategies.base import Context
from ..strategies.library import make_strategy

log = logging.getLogger("autotrader.runner")
OPEN_STATUSES = ("new", "accepted", "pending_new", "partially_filled")
SNAPSHOT_EVERY = timedelta(minutes=5)
CALL_SUMMARY_EVERY = timedelta(minutes=15)
MAX_BAR_AGE_DAYS = 5


@dataclass(frozen=True)
class Bar:
    """The bar a rebalance belongs to: a day, or one hour of a day."""

    date: date
    slot: int  # 0 for the day's single run, hour + 1 for an hourly one
    cutoff: pd.Timestamp  # bars starting at or after this are not complete yet
    timeframe: str

    @property
    def key(self) -> str:  # goes into order ids, so the same bar can never be traded twice
        return f"{self.date:%Y%m%d}" + (f"h{self.slot - 1:02d}" if self.slot else "")

    @property
    def label(self) -> str:
        return f"{self.date} {self.slot - 1:02d}:00 UTC" if self.slot else str(self.date)

    def stamp(self, ts) -> str:
        return f"{ts:%Y-%m-%d %H:%M}" if self.slot else str(ts.date())
# Failures that mean "no network right now" rather than "something is wrong".
NETWORK_ERRORS = (requests.ConnectionError, requests.Timeout, httpx.TransportError, ConnectionError, TimeoutError)
IDLE = ("closed", "killed")


class Runner:
    """Trades every active exchange connection of every active user.

    One `step` visits each connection once. Connections are independent: an
    outage, an error or a pause on one never stops the others.
    """

    def __init__(self, settings, session_factory, exchanges: dict[str, ExchangeSpec], sleep=time.sleep, notify=None):
        self.cfg = settings
        self.sf = session_factory
        self.exchanges = exchanges
        self.sleep = sleep
        self.notify = notify or (lambda message: None)
        self._clients: dict[int, tuple[str, Broker, BarSource]] = {}
        self._owner: dict[int, int] = {}
        self._offline: dict[int, datetime] = {}
        self._last_error: dict[int, str] = {}
        self._last_snapshot: dict[int, datetime] = {}
        self._warned_budget: set[int] = set()
        self._calls: dict[int, CallRecorder] = {}

    # ------------------------------------------------------------------ loop
    def step(self, now: datetime | None = None) -> float:
        """Visit every connection once. Returns the seconds to wait before the next pass."""
        now = now or datetime.now(timezone.utc)
        with self.sf() as db:
            global_kill = self.cfg.kill_switch or get_control(db).get("global_kill") == "1"
            rows = db.execute(
                select(ExchangeConnectionRow.id, ExchangeConnectionRow.user_id)
                .join(UserRow, UserRow.id == ExchangeConnectionRow.user_id)
                .where(ExchangeConnectionRow.removed_at.is_(None), UserRow.status == "active")
                .order_by(ExchangeConnectionRow.id)
            ).all()
        self._owner = {cid: uid for cid, uid in rows}
        statuses = [self.tick_connection(cid, now, global_kill) for cid, _ in rows]
        # Poll slowly only when there is something to watch and all of it is shut.
        if statuses and all(s in IDLE for s in statuses):
            return self.cfg.closed_loop_seconds
        return self.cfg.loop_seconds

    def tick_connection(self, connection_id: int, now: datetime, global_kill: bool = False) -> str:
        """One connection's pass, with its failures contained."""
        try:
            return self._guarded_tick(connection_id, now, global_kill)
        finally:
            self._flush_calls(connection_id, now)

    def _flush_calls(self, connection_id: int, now: datetime) -> None:
        """Write this pass's exchange calls to the log: one row for each order,
        cancel and data download, and a summary of the routine polling every
        CALL_SUMMARY_EVERY."""
        rec = self._calls.get(connection_id)
        if rec is None:
            return
        try:
            who = dict(user_id=self._owner.get(connection_id), connection_id=connection_id)
            with self.sf() as db:
                events, rec.events = rec.events, []
                for ts, name, detail in events:
                    audit.record(db, "broker", name, ts=ts, detail=detail, commit=False,
                                 subject=detail.get("symbol", ""), **who)
                rec.since = rec.since or now
                if now - rec.since >= CALL_SUMMARY_EVERY:
                    summary = rec.take_summary()
                    if summary:
                        summary["minutes"] = round((now - rec.since).total_seconds() / 60)
                        audit.record(db, "broker", "calls_summary", detail=summary, commit=False, **who)
                    rec.since = now
                db.commit()
        except Exception:  # noqa: BLE001 - logging must never stop trading
            log.exception("could not write the exchange call log for connection %s", connection_id)

    def _guarded_tick(self, connection_id: int, now: datetime, global_kill: bool) -> str:
        try:
            with self.sf() as db:
                status = self._tick(db, db.get(ExchangeConnectionRow, connection_id), now, global_kill)
        except NETWORK_ERRORS as e:
            # Expected whenever the machine sleeps or drops off the network:
            # say so once, then retry quietly until the exchange answers again.
            if connection_id not in self._offline:
                self._offline[connection_id] = now
                self._log(connection_id, "system", "offline", detail={"error": type(e).__name__})
            return "offline"
        except Exception as e:  # noqa: BLE001 - one connection's failure must not stop the others
            log.exception("connection %s failed", connection_id)
            message = f"{type(e).__name__}: {e}"
            if self._last_error.get(connection_id) != message:
                self._last_error[connection_id] = message
                self._log(connection_id, "system", "error", detail={"error": message}, notify=True)
            return "error"
        self._last_error.pop(connection_id, None)
        since = self._offline.pop(connection_id, None)
        if since is not None:
            self._log(connection_id, "system", "back_online", detail={"minutes_offline": round((now - since).total_seconds() / 60)})
        return status

    def _kill_pending(self) -> bool:
        with self.sf() as db:
            if self.cfg.kill_switch or get_control(db).get("global_kill") == "1":
                q = select(func.count()).select_from(ExchangeConnectionRow).where(
                    ExchangeConnectionRow.removed_at.is_(None), ExchangeConnectionRow.kill_handled.is_(False))
            else:
                q = select(func.count()).select_from(ExchangeConnectionRow).where(
                    ExchangeConnectionRow.removed_at.is_(None), ExchangeConnectionRow.killed.is_(True),
                    ExchangeConnectionRow.kill_handled.is_(False))
            return bool(db.scalar(q))

    def wait(self, seconds: float) -> None:
        """Sleep in short steps so a kill switch pressed during a long
        market-closed wait is still acted on within one normal interval."""
        short = self.cfg.loop_seconds
        waited = 0.0
        while waited < seconds:
            self.sleep(min(short, seconds - waited))
            waited += short
            if waited < seconds and self._kill_pending():
                return

    def run_forever(self) -> None:
        with self.sf() as db:
            audit.record(db, "system", "runner_started", detail={"mode": self.cfg.mode, "exchanges": sorted(self.exchanges)})
        while True:
            try:
                seconds = self.step()
            except Exception:  # noqa: BLE001 - e.g. the database is restarting
                log.exception("step failed")
                seconds = self.cfg.loop_seconds
            self.wait(seconds)

    # ------------------------------------------------------- one connection
    def _tick(self, db: Session, conn: ExchangeConnectionRow, now: datetime, global_kill: bool) -> str:
        spec = self.exchanges[conn.exchange]
        broker, bars = self._client(conn, spec)

        if global_kill or conn.killed:
            if not conn.kill_handled:
                cancelled = broker.cancel_all_orders()
                conn.kill_handled = True
                db.commit()
                self._log(conn.id, "risk", "kill_executed", notify=True,
                          detail={"orders_cancelled": cancelled, "scope": "all connections" if global_kill else "this connection"})
            return "killed"

        account = broker.get_account()
        broker_positions = broker.get_positions()
        self._sync_orders(db, conn, broker)

        instances = list(db.scalars(select(StrategyInstanceRow).where(
            StrategyInstanceRow.connection_id == conn.id, StrategyInstanceRow.removed_at.is_(None)
        ).order_by(StrategyInstanceRow.id)))
        slices = {i.id: build_slice(conn.budget * i.allocation_pct, instance_fills(db, i.id)) for i in instances}
        prices = {s: p.market_value / p.qty for s, p in broker_positions.items() if p.qty and p.market_value}

        if conn.budget > account.equity + 0.005:
            if conn.id not in self._warned_budget:
                self._warned_budget.add(conn.id)
                self._log(conn.id, "risk", "budget_above_account_value", notify=True,
                          detail={"budget": conn.budget, "account_equity": account.equity})
        else:
            self._warned_budget.discard(conn.id)

        if not conn.paused:
            mismatch, adjusted = self._reconcile(db, conn, spec, slices, broker_positions)
            if adjusted:
                slices = {i.id: build_slice(conn.budget * i.allocation_pct, instance_fills(db, i.id)) for i in instances}
            if mismatch:
                conn.paused, conn.pause_reason = True, "our records show more held than the exchange account does"
                db.commit()
                self._log(conn.id, "risk", "reconciliation_failed", notify=True, detail={"symbols": mismatch})

        self._snapshot(db, conn, spec, bars, instances, slices, prices, account, now)

        for inst in instances:
            if inst.enabled and not inst.paused:
                equity = slices[inst.id].equity(prices)
                day_start, peak = self._loss_baselines(db, inst, spec, now)
                reason = RiskGuard(self._limits(inst, slices[inst.id])).halt_reason(equity, day_start, peak)
                if reason:
                    inst.paused, inst.pause_reason = True, reason
                    db.commit()
                    self._log(conn.id, "risk", "strategy_paused", instance=inst, notify=True,
                              detail={"reason": reason, "slice_equity": round(equity, 2)})

        if conn.paused:
            return "paused"
        is_open, bar_date = spec.schedule.check(now, broker)
        hour = spec.schedule.hour_bar(now) if "1h" in spec.timeframes else None

        for inst in instances:
            if not inst.enabled or inst.paused:
                continue
            if inst.timeframe == "1h" and "1h" in spec.timeframes:
                if hour is None:
                    continue
                bar = Bar(hour.date(), hour.hour + 1, pd.Timestamp(hour.replace(tzinfo=None)), "1h")
            elif bar_date is None:
                continue
            else:
                bar = Bar(bar_date, 0, pd.Timestamp(bar_date), "1d")
            if db.scalar(select(InstanceRunRow.id).where(InstanceRunRow.instance_id == inst.id,
                                                         InstanceRunRow.bar_date == bar.date, InstanceRunRow.slot == bar.slot)):
                continue
            self._rebalance(db, conn, inst, spec, broker, bars, bar)
            self._last_snapshot.pop(conn.id, None)  # record the new holdings on the next pass
        if bar_date is None and hour is None:
            return "waiting" if is_open else "closed"
        return "open"

    def _client(self, conn: ExchangeConnectionRow, spec: ExchangeSpec) -> tuple[Broker, BarSource]:
        cached = self._clients.get(conn.id)
        if cached is None or cached[0] != conn.credentials:  # rebuilt when the keys are replaced
            creds = crypto.decrypt(self.cfg.secrets_key, conn.credentials)
            rec = self._calls.setdefault(conn.id, CallRecorder())
            bars = CachedBars(LoggedBars(spec.make_bars(creds, self.cfg), rec), f"{self.cfg.data_dir}/{spec.id}")
            cached = (conn.credentials, LoggedBroker(spec.make_broker(creds), rec), bars)
            self._clients[conn.id] = cached
        return cached[1], cached[2]

    def _limits(self, inst: StrategyInstanceRow, sl: Slice) -> RiskLimits:
        # Whatever the slice holds may always be sold, even after its symbol list changes.
        return RiskLimits(inst.max_position_pct, inst.max_gross_exposure_pct, inst.max_daily_loss_pct,
                          inst.max_drawdown_pct, inst.max_orders_per_day, frozenset(inst.symbols) | frozenset(sl.positions))

    def _reconcile(self, db: Session, conn, spec: ExchangeSpec, slices: dict[int, Slice], broker_positions) -> tuple[dict, bool]:
        """(symbols where the strategies together think they own more than the
        exchange account holds, whether a fee was booked).

        Extra holdings at the exchange are not ours and are fine. A small
        shortfall on an exchange that takes its fee out of the coins bought is
        that fee: it is booked against the strategies holding the symbol, so
        the books match the exchange again. Anything else pauses the connection."""
        open_orders = db.scalar(select(func.count()).select_from(OrderRow).where(
            OrderRow.connection_id == conn.id, OrderRow.status.in_(OPEN_STATUSES)))
        if open_orders:
            return {}, False  # fills are still arriving; check on a later pass
        ours: dict[str, float] = defaultdict(float)
        for sl in slices.values():
            for symbol, p in sl.positions.items():
                ours[symbol] += p.qty
        bad, fees = {}, {}
        for symbol, qty in ours.items():
            held = broker_positions[symbol].qty if symbol in broker_positions else 0.0
            short = qty - held
            if short <= max(1e-9, 1e-4 * qty):
                continue
            if spec.fee_tolerance and short <= spec.fee_tolerance * qty:
                fees[symbol] = short
            else:
                bad[symbol] = {"our_records": round(qty, 9), "exchange": round(held, 9)}
        if bad or not fees:
            return bad, False
        for symbol, short in fees.items():
            for instance_id, sl in slices.items():
                if symbol in sl.positions:
                    share = short * sl.positions[symbol].qty / ours[symbol]
                    db.add(FillRow(order_id=None, kind="fee", instance_id=instance_id, connection_id=conn.id, symbol=symbol,
                                   side=SELL, qty=share, price=0.0, fee=0.0))
                    self._log(conn.id, "order", "fee_booked", instance_id=instance_id, subject=symbol, db=db,
                              detail={"qty": round(share, 9), "of_holding": f"{short / ours[symbol]:.3%}",
                                      "why": "the exchange holds this much less than was bought; taken as its fee"})
        db.commit()
        return {}, True

    def _snapshot(self, db, conn, spec, bars, instances, slices, prices, account: Account, now: datetime) -> None:
        last = self._last_snapshot.get(conn.id)
        if last is not None and now - last < SNAPSHOT_EVERY:
            return
        self._last_snapshot[conn.id] = now
        conn.last_prices = {s: round(p, 6) for s, p in prices.items()}
        try:
            benchmark = bars.latest_price(spec.benchmark)
        except Exception:  # noqa: BLE001 - the comparison line is a nicety, never a reason to stop
            benchmark = None
        db.add(SnapshotRow(ts=now, user_id=conn.user_id, connection_id=conn.id, instance_id=None,
                           equity=account.equity, cash=account.cash, benchmark_price=benchmark))
        for inst in instances:
            sl = slices[inst.id]
            db.add(SnapshotRow(ts=now, user_id=conn.user_id, connection_id=conn.id, instance_id=inst.id,
                               equity=sl.equity(prices), cash=sl.cash, benchmark_price=benchmark, allocated=sl.allocated))
        db.commit()

    def _loss_baselines(self, db, inst, spec, now: datetime) -> tuple[float | None, float | None]:
        """(slice value the daily loss is measured from, peak value for drawdown).

        Both start again at `baseline_at`, which is set on resume and whenever
        the slice changes size, so neither reads as a loss.
        """
        since = aware(inst.baseline_at)
        day = spec.schedule.day_start(now)
        base = select(SnapshotRow.equity).where(SnapshotRow.instance_id == inst.id)
        if since:
            base = base.where(SnapshotRow.ts >= since)
        peak = db.scalar(select(func.max(SnapshotRow.equity)).where(
            SnapshotRow.instance_id == inst.id, *([SnapshotRow.ts >= since] if since else [])))
        if since and since >= day:
            day_start = db.scalar(base.order_by(SnapshotRow.ts).limit(1))
        else:
            day_start = db.scalar(base.where(SnapshotRow.ts < day).order_by(SnapshotRow.ts.desc()).limit(1))
        return day_start, peak

    # ------------------------------------------------------------- rebalance
    def _rebalance(self, db, conn, inst, spec, broker, bars, bar: Bar) -> None:
        bar_date = bar.date
        db.add(InstanceRunRow(instance_id=inst.id, bar_date=bar_date, slot=bar.slot, status="started"))
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            return  # another process got there first
        run = db.scalar(select(InstanceRunRow).where(InstanceRunRow.instance_id == inst.id, InstanceRunRow.bar_date == bar_date,
                                                     InstanceRunRow.slot == bar.slot))
        placed: list[str] = []
        try:
            detail = self._do_rebalance(db, conn, inst, spec, broker, bars, bar, placed)
            run.status, run.detail = "done", detail
        except NETWORK_ERRORS:
            if not placed:  # nothing was sent: forget the attempt so the next pass retries it
                db.rollback()
                db.delete(run)
                db.commit()
            else:
                run.status, run.detail = "error", "connection lost after orders were placed"
                db.commit()
            raise
        except Exception as e:  # noqa: BLE001 - anything here stops this strategy's day, not the loop
            log.exception("rebalance failed for instance %s", inst.id)
            db.rollback()
            run.status, run.detail = "error", f"{type(e).__name__}: {e}"
            db.commit()  # before logging: the log entry is written on its own connection
            self._log(conn.id, "system", "rebalance_failed", instance=inst, notify=True,
                      detail={"bar_date": str(bar_date), "bar": bar.label, "error": run.detail, "retry": "not until the next bar"})
        db.commit()

    def _do_rebalance(self, db, conn, inst, spec, broker, bars, bar: Bar, placed: list[str]) -> str:
        bar_date = bar.date
        strategy = make_strategy(inst.strategy, bar.timeframe, **inst.params)
        history = self._history(bars, list(inst.symbols), strategy.lookback, bar)
        prices = {s: float(df["close"].iloc[-1]) for s, df in history.items()}

        account = broker.get_account()
        broker_positions = broker.get_positions()
        fills = instance_fills(db, inst.id)
        sl = build_slice(conn.budget * inst.allocation_pct, fills)
        for symbol, p in sl.positions.items():  # something held that is no longer on the symbol list
            if symbol not in prices:
                bp = broker_positions.get(symbol)
                prices[symbol] = bp.market_value / bp.qty if bp and bp.qty else p.avg_price
        equity = sl.equity(prices)
        positions = sl.priced(prices)

        reasons: dict[str, str] = {}
        exits: list[dict] = []
        state = inst.exit_state or {}
        if inst.wind_down:
            weights = {s: 0.0 for s in set(inst.symbols) | set(positions)}
            reasons = {s: "The strategy is winding down, so everything it holds is sold." for s in weights}
        else:
            weights = strategy.target_weights(Context(history, positions))
            reasons = strategy.explain(Context(history, positions))
            for symbol in positions:
                weights.setdefault(symbol, 0.0)
            weights, reasons, state, exits = apply_exits(ExitRules.from_dict(inst.exits), weights, reasons, positions, prices,
                                                         held_since(fills), bar_date, inst.exit_state or {})
        limits = self._limits(inst, sl)
        weights = cap_weights(weights, limits.max_position_pct, limits.max_gross_exposure_pct)
        intents = orders_for_targets(weights, equity, positions, prices, max(self.cfg.min_trade_value, spec.min_order_value),
                                     self.cfg.rebalance_band_pct, limits.max_gross_exposure_pct)
        orders_today = db.scalar(select(func.count()).select_from(OrderRow).where(
            OrderRow.instance_id == inst.id, OrderRow.trade_date == bar_date)) or 0
        approved, rejected = RiskGuard(limits).check_batch(
            intents, Account(equity=equity, cash=sl.cash), positions, prices, orders_today)
        approved, short = self._fit_cash(approved, prices, sl.cash, account.cash)
        rejected += short

        self._log(conn.id, "decision", "rebalance", instance=inst, subject=inst.name, detail={
            "bar_date": str(bar_date), "bar": bar.label, "timeframe": bar.timeframe,
            "last_bar": bar.stamp(max(df.index[-1] for df in history.values())),
            "strategy": inst.strategy, "params": inst.params, "winding_down": inst.wind_down,
            "slice_equity": round(equity, 2), "slice_cash": round(sl.cash, 2),
            "prices": {s: round(p, 4) for s, p in prices.items()},
            "target_weights": {s: round(w, 4) for s, w in weights.items()},
            "reasons": reasons, "exits": exits, "exit_rules": inst.exits or {},
            "orders": [{"symbol": i.symbol, "side": i.side, "qty": i.qty} for i in approved],
            "rejected": [{"symbol": r.intent.symbol, "side": r.intent.side, "qty": r.intent.qty, "reason": r.reason} for r in rejected],
        })
        if state != (inst.exit_state or {}):  # after the log entry, which is written on its own connection
            inst.exit_state = state

        def with_id(it: OrderIntent) -> OrderIntent:
            return replace(it, client_order_id=f"at-{bar.key}-i{inst.id}-{it.symbol.replace('/', '')}-{it.side}")

        sells = [with_id(it) for it in approved if it.side == SELL]
        buys = [with_id(it) for it in approved if it.side != SELL]
        for it in sells:
            self._submit(db, conn, inst, it, bar_date, broker, placed)
        if sells and buys:
            self._wait_for_fills(broker, [it.client_order_id for it in sells])
        for it in buys:
            self._submit(db, conn, inst, it, bar_date, broker, placed)
        self._sync_orders(db, conn, broker)

        if inst.wind_down and not build_slice(0, instance_fills(db, inst.id)).positions:
            open_left = db.scalar(select(func.count()).select_from(OrderRow).where(
                OrderRow.instance_id == inst.id, OrderRow.status.in_(OPEN_STATUSES)))
            if not open_left:
                inst.enabled, inst.wind_down = False, False
                db.commit()
                self._log(conn.id, "config", "strategy_wound_down", instance=inst, subject=inst.name, notify=True)
        return f"{len(sells)} sells, {len(buys)} buys, {len(rejected)} rejected"

    @staticmethod
    def _fit_cash(intents: list[OrderIntent], prices, slice_cash: float, account_cash: float):
        """Refuse buys that the slice, or the exchange account itself, cannot pay for
        once this batch's sells are counted."""
        proceeds = sum(i.qty * prices[i.symbol] for i in intents if i.side == SELL)
        slice_left, account_left = slice_cash + proceeds, account_cash + proceeds
        kept, refused = [], []
        for it in intents:
            if it.side != BUY:
                kept.append(it)
                continue
            cost = it.qty * prices[it.symbol]
            if cost > slice_left * 1.02 + 0.01:
                refused.append(Rejection(it, f"costs {cost:,.2f} but the strategy's slice has {max(slice_left, 0):,.2f} in cash"))
            elif cost > account_left + 0.01:
                refused.append(Rejection(it, f"costs {cost:,.2f} but the exchange account has {max(account_left, 0):,.2f} in cash"))
            else:
                kept.append(it)
                slice_left -= cost
                account_left -= cost
        return kept, refused

    def _history(self, bars: BarSource, symbols: list[str], lookback: int, bar: Bar) -> dict[str, pd.DataFrame]:
        """Completed bars only: the bar that is still forming is dropped."""
        cutoff = bar.cutoff
        if bar.timeframe == "1h":
            start = cutoff.to_pydatetime() - timedelta(hours=int(lookback * 1.5) + 72)
            fetched = bars.get_bars(sorted(symbols), start, cutoff.to_pydatetime(), "1h")
        else:
            start = bar.date - timedelta(days=int(lookback * 1.6) + 15)
            fetched = bars.get_daily_bars(sorted(symbols), start, bar.date)
        history = {}
        for symbol in symbols:
            df = fetched[symbol]
            df = df[df.index < cutoff]
            if len(df) < lookback:
                raise RuntimeError(f"{symbol}: {len(df)} bars, strategy needs {lookback}")
            age = (cutoff - df.index[-1]).days
            if age > MAX_BAR_AGE_DAYS:
                raise RuntimeError(f"{symbol}: latest bar is {age} days old")
            history[symbol] = df
        return history

    # ---------------------------------------------------------------- orders
    def _submit(self, db, conn, inst, intent: OrderIntent, bar_date: date, broker: Broker, placed: list[str]) -> None:
        order = broker.submit_order(intent)
        placed.append(intent.client_order_id)
        row = db.scalar(select(OrderRow).where(OrderRow.client_order_id == intent.client_order_id))
        if row is None:
            row = OrderRow(
                client_order_id=intent.client_order_id, trade_date=bar_date, strategy=inst.strategy, mode=self.cfg.mode,
                symbol=intent.symbol, side=intent.side, qty=intent.qty, status="new", filled_qty=0.0,
                user_id=conn.user_id, connection_id=conn.id, instance_id=inst.id,
            )
            db.add(row)
            db.flush()
            self._log(conn.id, "order", "submitted", instance=inst, subject=intent.symbol, db=db,
                      detail={"order_id": row.id, "side": intent.side, "qty": intent.qty, "client_order_id": intent.client_order_id})
        self._apply(db, conn, row, order)
        db.commit()

    def _apply(self, db, conn, row: OrderRow, order: Order) -> None:
        before = row.status
        fill = apply_order_update(db, row, order, self.exchanges[conn.exchange].fee_bps)
        if fill is not None:
            self._log(conn.id, "order", "filled", instance_id=row.instance_id, subject=row.symbol, db=db, notify=True,
                      detail={"order_id": row.id, "side": row.side, "qty": round(fill.qty, 6), "price": round(fill.price, 4),
                              "order_status": order.status})
        elif order.status != before:
            self._log(conn.id, "order", "status_changed", instance_id=row.instance_id, subject=row.symbol, db=db,
                      notify=order.status in ("rejected", "canceled", "expired"),
                      detail={"order_id": row.id, "from": before, "to": order.status})

    def _sync_orders(self, db, conn, broker: Broker) -> None:
        rows = db.scalars(select(OrderRow).where(OrderRow.connection_id == conn.id, OrderRow.status.in_(OPEN_STATUSES))).all()
        for row in rows:
            order = broker.get_order(row.client_order_id)
            if order is not None and (order.status != row.status or (order.filled_qty or 0) != (row.filled_qty or 0)):
                self._apply(db, conn, row, order)
        db.commit()

    def _wait_for_fills(self, broker: Broker, client_ids: list[str], timeout: float = 60.0) -> None:
        waited = 0.0
        while waited < timeout:
            orders = [broker.get_order(c) for c in client_ids]
            if all(o is None or not o.is_open for o in orders):
                return
            self.sleep(2.0)
            waited += 2.0
        log.warning("sells still open after %ss; placing buys anyway", timeout)

    # --------------------------------------------------------------- logging
    def _log(self, connection_id: int, category: str, action: str, *, instance: StrategyInstanceRow | None = None,
             instance_id: int | None = None, subject: str = "", detail: dict | None = None, notify: bool = False,
             db: Session | None = None) -> None:
        """Everything the runner does or decides goes to the owner's audit log;
        `notify` also sends it to the install's alert channel."""
        instance_id = instance.id if instance is not None else instance_id
        kwargs = dict(user_id=self._owner.get(connection_id), connection_id=connection_id, instance_id=instance_id,
                      subject=subject or (instance.name if instance is not None else ""), detail=detail)
        if db is not None:
            audit.record(db, category, action, commit=False, **kwargs)
        else:
            with self.sf() as own:
                audit.record(own, category, action, **kwargs)
        if notify:
            try:
                self.notify(f"[connection {connection_id}] {category}/{action} {subject} {detail or ''}".strip())
            except Exception:  # noqa: BLE001 - a failed alert must never stop trading logic
                log.exception("alert failed")
