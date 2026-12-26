"""Bringing the paper account this install traded before user accounts existed
(keys in .env, one strategy) across as the admin's first connection."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import audit, crypto
from ..config import Settings
from ..db import (EquitySnapshot, ExchangeConnectionRow, FillRow, InstanceRunRow, OrderRow, RunRow, SnapshotRow,
                  StrategyInstanceRow, UserRow, utcnow)
from ..strategies.library import STRATEGY_INFO, clean_params
from .connections import LIMIT_FIELDS, bad, check_account, check_budget, connection_json
from .deps import client_ip, get_cfg, get_db, get_exchanges, require_admin

router = APIRouter()
EXCHANGE = "alpaca_paper"


def state(db: Session, cfg: Settings, exchanges: dict) -> dict:
    spec = exchanges.get(EXCHANGE)
    if spec is None or not (cfg.alpaca_paper_key and cfg.alpaca_paper_secret):
        return {"available": False, "reason": "no paper account keys in .env"}
    fp = crypto.fingerprint(spec.id, cfg.alpaca_paper_key)
    if db.scalar(select(ExchangeConnectionRow.id).where(
            ExchangeConnectionRow.key_fingerprint == fp, ExchangeConnectionRow.removed_at.is_(None))):
        return {"available": False, "reason": "already connected"}
    if cfg.strategy not in STRATEGY_INFO:
        return {"available": False, "reason": f"unknown strategy {cfg.strategy!r} in .env"}
    first = db.scalar(select(EquitySnapshot.equity).order_by(EquitySnapshot.ts).limit(1))
    orders = db.scalar(select(func.count()).select_from(OrderRow).where(OrderRow.connection_id.is_(None)))
    return {"available": True, "exchange": spec.name, "currency": spec.currency, "strategy": cfg.strategy,
            "symbols": cfg.symbol_list, "orders": orders, "starting_value": first}


@router.get("/api/admin/legacy")
def legacy_state(db: Session = Depends(get_db), _: UserRow = Depends(require_admin), cfg: Settings = Depends(get_cfg),
                 exchanges: dict = Depends(get_exchanges)):
    return state(db, cfg, exchanges)


class ImportIn(BaseModel):
    budget: float | None = None


@router.post("/api/admin/legacy/import")
def legacy_import(body: ImportIn, request: Request, db: Session = Depends(get_db), admin: UserRow = Depends(require_admin),
                  cfg: Settings = Depends(get_cfg), exchanges: dict = Depends(get_exchanges)):
    info = state(db, cfg, exchanges)
    if not info["available"]:
        raise bad(f"nothing to import: {info['reason']}", 409)
    spec = exchanges[EXCHANGE]
    creds = {"key": cfg.alpaca_paper_key, "secret": cfg.alpaca_paper_secret}
    account = check_account(spec, creds, db, admin, ip=client_ip(request))
    # The old runner used the whole account. Starting from the value it began
    # with makes the strategy's book match the account: start + profit so far.
    suggested = min(info["starting_value"] or account.equity, account.equity)
    budget = check_budget(suggested if body.budget is None else body.budget, account.equity, spec.currency)

    conn = ExchangeConnectionRow(
        user_id=admin.id, exchange=spec.id, label="Imported paper account", currency=spec.currency, budget=budget,
        credentials=crypto.encrypt(cfg.secrets_key, creds), key_hint="…" + creds["key"][-4:],
        key_fingerprint=crypto.fingerprint(spec.id, creds["key"]), status="ok", last_checked_at=utcnow())
    db.add(conn)
    db.flush()
    inst = StrategyInstanceRow(
        connection_id=conn.id, user_id=admin.id, name=STRATEGY_INFO[cfg.strategy]["label"], strategy=cfg.strategy,
        params=clean_params(cfg.strategy, {}), symbols=cfg.symbol_list, allocation_pct=1.0, baseline_at=utcnow(),
        max_orders_per_day=cfg.max_orders_per_day, **{f: getattr(cfg, f) for f in LIMIT_FIELDS})
    db.add(inst)
    db.flush()

    counts = {"orders": 0, "fills": 0, "snapshots": 0, "runs": 0}
    for o in db.scalars(select(OrderRow).where(OrderRow.connection_id.is_(None)).order_by(OrderRow.id)):
        o.user_id, o.connection_id, o.instance_id = admin.id, conn.id, inst.id
        counts["orders"] += 1
        if (o.filled_qty or 0) > 0 and o.filled_avg_price:  # what the old runner bought now belongs to the strategy
            db.add(FillRow(order_id=o.id, instance_id=inst.id, connection_id=conn.id, symbol=o.symbol, side=o.side,
                           qty=o.filled_qty, price=o.filled_avg_price, fee=0.0, ts=o.created_at))
            counts["fills"] += 1
    for s in db.scalars(select(EquitySnapshot).order_by(EquitySnapshot.ts)):
        for instance_id in (None, inst.id):
            db.add(SnapshotRow(ts=s.ts, user_id=admin.id, connection_id=conn.id, instance_id=instance_id,
                               equity=s.equity, cash=s.cash, benchmark_price=s.benchmark_price,
                               allocated=None if instance_id is None else budget))
        counts["snapshots"] += 1
    for r in db.scalars(select(RunRow).where(RunRow.strategy == cfg.strategy)):
        # A day the old runner already traded is not traded a second time.
        db.add(InstanceRunRow(instance_id=inst.id, bar_date=r.trade_date, status=r.status, detail=r.detail, created_at=r.created_at))
        counts["runs"] += 1
    audit.record(db, "config", "legacy_account_imported", actor_id=admin.id, connection_id=conn.id, instance_id=inst.id,
                 subject=conn.label, ip=client_ip(request),
                 detail={"budget": budget, "strategy": cfg.strategy, "symbols": cfg.symbol_list, **counts,
                         "credentials": "stored encrypted"})
    return {"connection": connection_json(conn), "instance_id": inst.id, **counts}
