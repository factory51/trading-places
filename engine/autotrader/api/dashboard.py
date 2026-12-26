"""Read-only history of the single paper account this install traded before
user accounts existed. Admin only; live trading data is per connection."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import Settings
from ..db import BacktestRow, EquitySnapshot, EventRow, OrderRow, PositionRow, RunRow
from .deps import get_cfg, get_db, require_admin

router = APIRouter()
auth = [Depends(require_admin)]


@router.get("/api/status", dependencies=auth)
def status(s: Session = Depends(get_db), cfg: Settings = Depends(get_cfg)):
    snap = s.scalar(select(EquitySnapshot).order_by(EquitySnapshot.ts.desc()).limit(1))
    run = s.scalar(select(RunRow).order_by(RunRow.id.desc()).limit(1))
    return {
        "mode": cfg.mode,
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


@router.get("/api/equity", dependencies=auth)
def equity(s: Session = Depends(get_db)):
    rows = s.scalars(select(EquitySnapshot).order_by(EquitySnapshot.ts)).all()
    # Keep the chart light: at most ~1500 points.
    step = max(1, len(rows) // 1500)
    return [{"ts": r.ts, "equity": r.equity, "benchmark_price": r.benchmark_price} for r in rows[::step]]


@router.get("/api/positions", dependencies=auth)
def positions(s: Session = Depends(get_db)):
    rows = s.scalars(select(PositionRow).order_by(PositionRow.symbol)).all()
    return [{"symbol": r.symbol, "qty": r.qty, "avg_price": r.avg_price, "market_value": r.market_value} for r in rows]


@router.get("/api/orders", dependencies=auth)
def orders(limit: int = 100, s: Session = Depends(get_db)):
    rows = s.scalars(select(OrderRow).order_by(OrderRow.id.desc()).limit(min(limit, 500))).all()
    return [
        {"id": r.id, "created_at": r.created_at, "strategy": r.strategy, "symbol": r.symbol, "side": r.side,
         "qty": r.qty, "status": r.status, "filled_qty": r.filled_qty, "filled_avg_price": r.filled_avg_price}
        for r in rows
    ]


@router.get("/api/events", dependencies=auth)
def events(limit: int = 50, s: Session = Depends(get_db)):
    rows = s.scalars(select(EventRow).order_by(EventRow.id.desc()).limit(min(limit, 500))).all()
    return [{"ts": r.ts, "level": r.level, "message": r.message} for r in rows]


@router.get("/api/backtests", dependencies=auth)
def backtests(s: Session = Depends(get_db)):
    rows = s.scalars(select(BacktestRow).order_by(BacktestRow.id.desc()).limit(50)).all()
    return [
        {"id": r.id, "created_at": r.created_at, "strategy": r.strategy, "params": r.params,
         "metrics": r.report.get("metrics", {})}
        for r in rows
    ]


@router.get("/api/backtests/{backtest_id}", dependencies=auth)
def backtest(backtest_id: int, s: Session = Depends(get_db)):
    row = s.get(BacktestRow, backtest_id)
    if row is None:
        raise HTTPException(404, "no such backtest")
    return {"id": row.id, "created_at": row.created_at, "strategy": row.strategy, "params": row.params, "report": row.report}
