"""Records every call made to an exchange: what was asked, how long it took
and how it ended. Never the credentials, which these wrappers do not see."""
from __future__ import annotations

import time
from datetime import datetime

from ..core.broker import BarSource, Broker
from ..db import utcnow

# Polled on every pass, so they are counted and reported as a periodic summary
# instead of one log row each. Everything else gets its own row.
ROUTINE = frozenset({"get_account", "get_positions", "get_order", "is_market_open", "latest_price"})


def describe_error(e: BaseException) -> str:
    return f"{type(e).__name__}: {str(e)[:200]}"


class CallRecorder:
    def __init__(self) -> None:
        self.events: list[tuple[datetime, str, dict]] = []
        self.routine: dict[str, dict] = {}
        self.last_error = ""
        self.since: datetime | None = None

    def call(self, name: str, fn, detail: dict | None = None, result=None):
        """Run fn, timing it. `result(value)` adds what came back to the log row."""
        started = time.perf_counter()
        try:
            value = fn()
        except Exception as e:
            self._note(name, started, detail, error=describe_error(e))
            raise
        self._note(name, started, {**(detail or {}), **(result(value) if result else {})})
        return value

    def _note(self, name: str, started: float, detail: dict | None, error: str = "") -> None:
        ms = round((time.perf_counter() - started) * 1000, 1)
        if name in ROUTINE:
            tally = self.routine.setdefault(name, {"calls": 0, "failed": 0, "ms": 0.0, "slowest_ms": 0.0})
            tally["calls"] += 1
            tally["failed"] += bool(error)
            tally["ms"] += ms
            tally["slowest_ms"] = max(tally["slowest_ms"], ms)
            self.last_error = error or self.last_error
            return
        row = {**(detail or {}), "ms": ms, "outcome": "error" if error else "ok"}
        if error:
            row["error"] = error
        self.events.append((utcnow(), name, row))

    def take_summary(self) -> dict | None:
        """The routine calls since the last summary, then start counting afresh."""
        if not self.routine:
            return None
        calls = {name: {"calls": t["calls"], "failed": t["failed"], "avg_ms": round(t["ms"] / t["calls"], 1),
                        "slowest_ms": t["slowest_ms"]} for name, t in sorted(self.routine.items())}
        summary = {"total": sum(t["calls"] for t in calls.values()), "failed": sum(t["failed"] for t in calls.values()), "calls": calls}
        if self.last_error:
            summary["last_error"] = self.last_error
        self.routine, self.last_error = {}, ""
        return summary


class LoggedBroker(Broker):
    def __init__(self, inner: Broker, recorder: CallRecorder):
        self.inner, self.rec = inner, recorder

    def get_account(self):
        return self.rec.call("get_account", self.inner.get_account)

    def get_positions(self):
        return self.rec.call("get_positions", self.inner.get_positions)

    def submit_order(self, intent):
        return self.rec.call(
            "submit_order", lambda: self.inner.submit_order(intent),
            {"symbol": intent.symbol, "side": intent.side, "qty": intent.qty, "client_order_id": intent.client_order_id},
            lambda o: {"order_status": o.status, "broker_order_id": o.broker_order_id})

    def get_order(self, client_order_id):
        return self.rec.call("get_order", lambda: self.inner.get_order(client_order_id))

    def cancel_all_orders(self):
        return self.rec.call("cancel_all_orders", self.inner.cancel_all_orders, result=lambda n: {"cancelled": n})

    def is_market_open(self):
        return self.rec.call("is_market_open", self.inner.is_market_open)


class LoggedBars(BarSource):
    def __init__(self, inner: BarSource, recorder: CallRecorder):
        self.inner, self.rec = inner, recorder

    def get_daily_bars(self, symbols, start, end):
        return self.rec.call(
            "get_daily_bars", lambda: self.inner.get_daily_bars(symbols, start, end),
            {"symbols": list(symbols), "start": str(start), "end": str(end)},
            lambda bars: {"bars": sum(len(df) for df in bars.values())})

    def get_bars(self, symbols, start, end, timeframe="1h"):
        return self.rec.call(
            "get_bars", lambda: self.inner.get_bars(symbols, start, end, timeframe),
            {"symbols": list(symbols), "start": str(start), "end": str(end), "timeframe": timeframe},
            lambda bars: {"bars": sum(len(df) for df in bars.values())})

    def latest_price(self, symbol):
        return self.rec.call("latest_price", lambda: self.inner.latest_price(symbol))
