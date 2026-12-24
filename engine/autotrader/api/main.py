from __future__ import annotations

import hmac
from datetime import datetime, timezone

from fastapi import Depends, FastAPI, Header, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import (BacktestRow, EquitySnapshot, EventRow, OrderRow, PositionRow, RunRow,
                  get_control, make_session_factory, set_control)

app = FastAPI(title="autotrader", docs_url=None, redoc_url=None)
_factory = None


def get_session():
    global _factory
    if _factory is None:
        _factory = make_session_factory(get_settings().database_url)
    with _factory() as session:
        yield session


def require_token(authorization: str = Header(default="")) -> None:
    expected = get_settings().dashboard_token
    supplied = authorization.removeprefix("Bearer ").strip()
    # Fails closed: with no token configured nobody gets in.
    if not expected or not hmac.compare_digest(supplied.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="invalid token")


auth = [Depends(require_token)]


@app.get("/api/health")
def health():
    return {"ok": True}


@app.get("/api/status", dependencies=auth)
def status(s: Session = Depends(get_session)):
    cfg = get_settings()
    ctl = get_control(s)
    snap = s.scalar(select(EquitySnapshot).order_by(EquitySnapshot.ts.desc()).limit(1))
    run = s.scalar(select(RunRow).order_by(RunRow.id.desc()).limit(1))
    state = "killed" if (ctl.get("kill") == "1" or cfg.kill_switch) else "paused" if ctl.get("paused") == "1" else "running"
    return {
        "mode": cfg.mode,
        "state": state,
        "pause_reason": ctl.get("pause_reason", "") if state == "paused" else "",
        "strategy": cfg.strategy,
        "symbols": cfg.symbol_list,
        "benchmark": cfg.benchmark,
        "equity": snap.equity if snap else None,
        "cash": snap.cash if snap else None,
        "last_snapshot": snap.ts if snap else None,
        "last_run": {"date": run.trade_date, "status": run.status, "detail": run.detail} if run else None,
        "limits": {
            "max_position_pct": cfg.max_position_pct,
            "max_gross_exposure_pct": cfg.max_gross_exposure_pct,
            "max_daily_loss_pct": cfg.max_daily_loss_pct,
            "max_drawdown_pct": cfg.max_drawdown_pct,
            "max_orders_per_day": cfg.max_orders_per_day,
        },
    }


@app.get("/api/equity", dependencies=auth)
def equity(s: Session = Depends(get_session)):
    rows = s.scalars(select(EquitySnapshot).order_by(EquitySnapshot.ts)).all()
    # Keep the chart light: at most ~1500 points.
    step = max(1, len(rows) // 1500)
    return [{"ts": r.ts, "equity": r.equity, "benchmark_price": r.benchmark_price} for r in rows[::step]]


@app.get("/api/positions", dependencies=auth)
def positions(s: Session = Depends(get_session)):
    rows = s.scalars(select(PositionRow).order_by(PositionRow.symbol)).all()
    return [{"symbol": r.symbol, "qty": r.qty, "avg_price": r.avg_price, "market_value": r.market_value} for r in rows]


@app.get("/api/orders", dependencies=auth)
def orders(limit: int = 100, s: Session = Depends(get_session)):
    rows = s.scalars(select(OrderRow).order_by(OrderRow.id.desc()).limit(min(limit, 500))).all()
    return [
        {"id": r.id, "created_at": r.created_at, "strategy": r.strategy, "symbol": r.symbol, "side": r.side,
         "qty": r.qty, "status": r.status, "filled_qty": r.filled_qty, "filled_avg_price": r.filled_avg_price}
        for r in rows
    ]


@app.get("/api/events", dependencies=auth)
def events(limit: int = 50, s: Session = Depends(get_session)):
    rows = s.scalars(select(EventRow).order_by(EventRow.id.desc()).limit(min(limit, 500))).all()
    return [{"ts": r.ts, "level": r.level, "message": r.message} for r in rows]


@app.get("/api/backtests", dependencies=auth)
def backtests(s: Session = Depends(get_session)):
    rows = s.scalars(select(BacktestRow).order_by(BacktestRow.id.desc()).limit(50)).all()
    return [
        {"id": r.id, "created_at": r.created_at, "strategy": r.strategy, "params": r.params,
         "metrics": r.report.get("metrics", {})}
        for r in rows
    ]


@app.get("/api/backtests/{backtest_id}", dependencies=auth)
def backtest(backtest_id: int, s: Session = Depends(get_session)):
    row = s.get(BacktestRow, backtest_id)
    if row is None:
        raise HTTPException(404, "no such backtest")
    return {"id": row.id, "created_at": row.created_at, "strategy": row.strategy, "params": row.params, "report": row.report}


@app.post("/api/control/{action}", dependencies=auth)
def control(action: str, s: Session = Depends(get_session)):
    """The runner reads these switches on its next tick."""
    if action == "pause":
        set_control(s, paused="1", pause_reason="paused from dashboard")
    elif action == "resume":
        set_control(s, paused="0", pause_reason="", resumed_at=datetime.now(timezone.utc).isoformat())
    elif action == "kill":
        set_control(s, kill="1", kill_handled="0")
    elif action == "clear-kill":
        set_control(s, kill="0", kill_handled="0", paused="1", pause_reason="kill switch cleared; resume when ready")
    else:
        raise HTTPException(404, "unknown action")
    s.add(EventRow(level="alert", message=f"Dashboard: {action}"))
    s.commit()
    return {"ok": True, "action": action}
