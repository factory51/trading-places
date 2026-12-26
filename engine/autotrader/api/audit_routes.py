"""The activity log: read-only, filterable, exportable. Nothing here changes a row."""
from __future__ import annotations

import csv
import io
import json
from datetime import date, datetime, time, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from ..audit import CATEGORIES
from ..db import (AuditRow, ExchangeConnectionRow, InstanceRunRow, SnapshotRow, StrategyInstanceRow, UserRow, aware,
                  get_control, utcnow)
from ..config import Settings
from .deps import current_user, get_cfg, get_db, require_admin

router = APIRouter()
EXPORT_LIMIT = 100_000


def parse_day(value: str, end: bool = False) -> datetime:
    try:
        day = date.fromisoformat(value)
    except ValueError:
        raise HTTPException(status_code=400, detail="dates must look like 2026-12-31")
    return datetime.combine(day + timedelta(days=1 if end else 0), time(0), tzinfo=timezone.utc)


def filtered(user: UserRow, category: str, user_id: int | None, everyone: bool, since: str, until: str,
             connection_id: int | None, instance_id: int | None, q: str):
    """A user's own log. An admin may ask for one user's, or everyone's
    (which also includes system rows that belong to no account)."""
    query = select(AuditRow)
    if user.role == "admin" and everyone:
        pass
    elif user.role == "admin" and user_id is not None:
        query = query.where(AuditRow.user_id == user_id)
    elif everyone or (user_id is not None and user_id != user.id):
        raise HTTPException(status_code=403, detail="admin only")
    else:
        query = query.where(AuditRow.user_id == user.id)
    if category:
        if category not in CATEGORIES:
            raise HTTPException(status_code=400, detail="unknown category")
        query = query.where(AuditRow.category == category)
    if since:
        query = query.where(AuditRow.ts >= parse_day(since))
    if until:
        query = query.where(AuditRow.ts < parse_day(until, end=True))
    if connection_id is not None:
        query = query.where(AuditRow.connection_id == connection_id)
    if instance_id is not None:
        query = query.where(AuditRow.instance_id == instance_id)
    if q.strip():
        like = f"%{q.strip().lower().replace(' ', '_')}%"
        plain = f"%{q.strip().lower()}%"
        query = query.where(or_(func.lower(AuditRow.action).like(like), func.lower(AuditRow.subject).like(plain)))
    return query


def names(db: Session, rows: list[AuditRow]) -> tuple[dict, dict, dict]:
    """Emails, connection labels and strategy names for the ids in these rows."""
    def lookup(model, column, ids):
        ids = {i for i in ids if i is not None}
        return dict(db.execute(select(model.id, column).where(model.id.in_(ids))).all()) if ids else {}

    return (lookup(UserRow, UserRow.email, [r.user_id for r in rows] + [r.actor_id for r in rows]),
            lookup(ExchangeConnectionRow, ExchangeConnectionRow.label, [r.connection_id for r in rows]),
            lookup(StrategyInstanceRow, StrategyInstanceRow.name, [r.instance_id for r in rows]))


@router.get("/api/audit")
def list_audit(category: str = "", user_id: int | None = None, everyone: bool = False, before: int | None = None,
               limit: int = 100, since: str = "", until: str = "", connection_id: int | None = None,
               instance_id: int | None = None, q: str = "",
               db: Session = Depends(get_db), user: UserRow = Depends(current_user)):
    query = filtered(user, category, user_id, everyone, since, until, connection_id, instance_id, q)
    if before:
        query = query.where(AuditRow.id < before)
    rows = db.scalars(query.order_by(AuditRow.id.desc()).limit(max(1, min(limit, 500)))).all()
    users, connections, instances = names(db, rows)
    return [
        {"id": r.id, "ts": r.ts, "actor_id": r.actor_id, "user_id": r.user_id, "connection_id": r.connection_id,
         "instance_id": r.instance_id, "category": r.category, "action": r.action, "subject": r.subject,
         "detail": r.detail, "ip": r.ip, "user": users.get(r.user_id, ""), "actor": users.get(r.actor_id, ""),
         "connection": connections.get(r.connection_id, ""), "strategy": instances.get(r.instance_id, "")}
        for r in rows
    ]


def safe_cell(value) -> str:
    """Spreadsheets run cells that start with = + - @ as formulas; text from the
    log must never be run."""
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


@router.get("/api/audit.csv")
def export_audit(category: str = "", user_id: int | None = None, everyone: bool = False, since: str = "", until: str = "",
                 connection_id: int | None = None, instance_id: int | None = None, q: str = "",
                 db: Session = Depends(get_db), user: UserRow = Depends(current_user)):
    query = filtered(user, category, user_id, everyone, since, until, connection_id, instance_id, q)
    rows = db.scalars(query.order_by(AuditRow.id.desc()).limit(EXPORT_LIMIT)).all()
    users, connections, instances = names(db, rows)

    def lines():
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(["id", "time_utc", "category", "action", "subject", "user", "done_by", "connection", "strategy", "ip", "detail"])
        for r in rows:
            writer.writerow([r.id, aware(r.ts).isoformat(timespec="seconds"), r.category, r.action] + [safe_cell(v) for v in (
                r.subject, users.get(r.user_id, ""), users.get(r.actor_id, ""), connections.get(r.connection_id, ""),
                instances.get(r.instance_id, ""), r.ip, json.dumps(r.detail, sort_keys=True, default=str) if r.detail else "")])
            if buffer.tell() > 64_000:
                yield buffer.getvalue()
                buffer.seek(0)
                buffer.truncate()
        yield buffer.getvalue()

    filename = f"autotrader-log-{utcnow():%Y%m%d-%H%M}.csv"
    return StreamingResponse(lines(), media_type="text/csv; charset=utf-8",
                             headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@router.get("/api/admin/overview")
def overview(db: Session = Depends(get_db), _: UserRow = Depends(require_admin), cfg: Settings = Depends(get_cfg)):
    """Every user's connections and strategies, read-only, with no credentials:
    what the admin needs to see that the install is healthy."""
    day_ago = utcnow() - timedelta(days=1)
    users = db.scalars(select(UserRow).order_by(UserRow.id)).all()
    connections = db.scalars(select(ExchangeConnectionRow).where(ExchangeConnectionRow.removed_at.is_(None)).order_by(ExchangeConnectionRow.id)).all()
    instances = db.scalars(select(StrategyInstanceRow).where(StrategyInstanceRow.removed_at.is_(None)).order_by(StrategyInstanceRow.id)).all()
    last_seen = dict(db.execute(select(SnapshotRow.connection_id, func.max(SnapshotRow.ts)).where(
        SnapshotRow.instance_id.is_(None)).group_by(SnapshotRow.connection_id)).all())
    problems = dict(db.execute(select(AuditRow.connection_id, func.count()).where(
        AuditRow.ts >= day_ago, AuditRow.connection_id.is_not(None),
        or_(AuditRow.action.in_(("error", "rebalance_failed", "reconciliation_failed", "strategy_paused", "offline")))
    ).group_by(AuditRow.connection_id)).all())
    last_activity = dict(db.execute(select(AuditRow.user_id, func.max(AuditRow.ts)).where(
        AuditRow.category == "auth", AuditRow.action == "login").group_by(AuditRow.user_id)).all())

    def value(connection_id: int):
        snap = db.scalar(select(SnapshotRow).where(SnapshotRow.connection_id == connection_id, SnapshotRow.instance_id.is_(None))
                         .order_by(SnapshotRow.ts.desc()).limit(1))
        return snap.equity if snap else None

    def last_run(instance_id: int):
        run = db.scalar(select(InstanceRunRow).where(InstanceRunRow.instance_id == instance_id).order_by(InstanceRunRow.id.desc()).limit(1))
        return {"date": run.bar_date, "status": run.status} if run else None

    runner_seen = max((aware(t) for t in last_seen.values() if t), default=None)
    return {
        "system": {
            "global_kill": get_control(db).get("global_kill") == "1", "env_kill": bool(cfg.kill_switch), "mode": cfg.mode,
            "runner_last_seen": runner_seen,
            "runner_started": db.scalar(select(func.max(AuditRow.ts)).where(AuditRow.action == "runner_started")),
            "problems_24h": sum(problems.values()),
        },
        "users": [
            {"id": u.id, "email": u.email, "role": u.role, "status": u.status, "last_login": last_activity.get(u.id),
             "connections": [
                 {"id": c.id, "label": c.label, "exchange": c.exchange, "currency": c.currency, "budget": c.budget,
                  "status": c.status, "paused": c.paused, "pause_reason": c.pause_reason, "killed": c.killed,
                  "account_value": value(c.id), "last_seen": last_seen.get(c.id), "problems_24h": problems.get(c.id, 0),
                  "strategies": [
                      {"id": i.id, "name": i.name, "strategy": i.strategy, "allocation_pct": i.allocation_pct, "enabled": i.enabled,
                       "wind_down": i.wind_down, "paused": i.paused, "pause_reason": i.pause_reason, "last_run": last_run(i.id)}
                      for i in instances if i.connection_id == c.id]}
                 for c in connections if c.user_id == u.id]}
            for u in users
        ],
    }
