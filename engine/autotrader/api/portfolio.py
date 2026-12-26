"""What a connection and its strategies hold and have done: the dashboard's data."""
from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..db import AuditRow, InstanceRunRow, OrderRow, SnapshotRow, StrategyInstanceRow, UserRow, aware, utcnow
from ..ledger import build_slice, instance_fills
from .connections import connection_json, instance_json, live_instances, own_connection
from .deps import current_user, get_db

router = APIRouter()
MAX_POINTS = 400


@router.get("/api/connections/{connection_id}/summary")
def summary(connection_id: int, db: Session = Depends(get_db), user: UserRow = Depends(current_user)):
    conn = own_connection(db, user, connection_id)
    prices = conn.last_prices or {}
    account = db.scalar(select(SnapshotRow).where(
        SnapshotRow.connection_id == conn.id, SnapshotRow.instance_id.is_(None)).order_by(SnapshotRow.ts.desc()).limit(1))
    instances = []
    for inst in live_instances(db, conn.id):
        allocated = conn.budget * inst.allocation_pct
        sl = build_slice(allocated, instance_fills(db, inst.id))
        equity = sl.equity(prices)
        decided = db.scalar(select(AuditRow).where(
            AuditRow.instance_id == inst.id, AuditRow.category == "decision", AuditRow.action == "rebalance",
        ).order_by(AuditRow.id.desc()).limit(1))
        run = db.scalar(select(InstanceRunRow).where(InstanceRunRow.instance_id == inst.id).order_by(InstanceRunRow.id.desc()).limit(1))
        instances.append({
            **instance_json(inst), "allocated": allocated, "equity": equity, "cash": sl.cash,
            "profit": equity - allocated, "realised": sl.realised, "fees": sl.fees,
            "last_run": {"date": run.bar_date, "status": run.status, "detail": run.detail} if run else None,
            "last_decision": {
                "ts": decided.ts, "bar_date": decided.detail.get("bar_date"), "last_bar": decided.detail.get("last_bar"),
                "target_weights": decided.detail.get("target_weights", {}), "reasons": decided.detail.get("reasons", {}),
                "orders": decided.detail.get("orders", []), "rejected": decided.detail.get("rejected", []),
            } if decided else None,
            "positions": [
                {"symbol": s, "qty": p.qty, "avg_price": p.avg_price, "price": prices.get(s),
                 "market_value": p.qty * prices.get(s, p.avg_price), "unrealised": p.qty * (prices.get(s, p.avg_price) - p.avg_price)}
                for s, p in sorted(sl.positions.items())],
        })
    return {
        "connection": connection_json(conn),
        "account": {"equity": account.equity, "cash": account.cash, "ts": account.ts} if account else None,
        "instances": instances,
        "unallocated": conn.budget * max(0.0, 1 - sum(i["allocation_pct"] for i in instances)),
    }


def thin(points: list) -> list:
    """At most MAX_POINTS, evenly spaced, always keeping the latest."""
    if len(points) <= MAX_POINTS:
        return points
    step = len(points) / MAX_POINTS
    kept = [points[int(i * step)] for i in range(MAX_POINTS)]
    kept[-1] = points[-1]
    return kept


@router.get("/api/connections/{connection_id}/equity")
def equity(connection_id: int, days: int = 30, db: Session = Depends(get_db), user: UserRow = Depends(current_user)):
    conn = own_connection(db, user, connection_id)
    q = select(SnapshotRow.instance_id, SnapshotRow.ts, SnapshotRow.equity, SnapshotRow.benchmark_price, SnapshotRow.allocated).where(
        SnapshotRow.connection_id == conn.id).order_by(SnapshotRow.ts)
    if days > 0:
        q = q.where(SnapshotRow.ts >= utcnow() - timedelta(days=min(days, 3650)))
    series: dict[int | None, list] = {}
    benchmark = []
    for instance_id, ts, value, bench, allocated in db.execute(q):
        t = int(aware(ts).timestamp() * 1000)
        # [time, value, profit so far]; profit is unaffected by changes to the strategy's share
        series.setdefault(instance_id, []).append([t, value] if instance_id is None else [t, value, value - (allocated or 0.0) if allocated is not None else None])
        if instance_id is None and bench:
            benchmark.append([t, bench])
    names = {i.id: i.name for i in live_instances(db, conn.id)}
    return {
        "account": thin(series.get(None, [])),
        "benchmark": thin(benchmark),
        "instances": [{"id": i, "name": name, "points": thin(series.get(i, []))} for i, name in names.items()],
    }


@router.get("/api/connections/{connection_id}/orders")
def orders(connection_id: int, limit: int = 50, db: Session = Depends(get_db), user: UserRow = Depends(current_user)):
    conn = own_connection(db, user, connection_id)
    names = dict(db.execute(select(StrategyInstanceRow.id, StrategyInstanceRow.name).where(
        StrategyInstanceRow.connection_id == conn.id)).all())  # removed strategies keep their name here
    rows = db.scalars(select(OrderRow).where(OrderRow.connection_id == conn.id).order_by(OrderRow.id.desc()).limit(max(1, min(limit, 500))))
    return [
        {"id": o.id, "created_at": o.created_at, "instance_id": o.instance_id, "strategy": names.get(o.instance_id, o.strategy),
         "symbol": o.symbol, "side": o.side, "qty": o.qty, "status": o.status, "filled_qty": o.filled_qty,
         "filled_avg_price": o.filled_avg_price}
        for o in rows
    ]
