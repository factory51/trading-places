"""The audit log: one function, used for everything worth knowing afterwards."""
from __future__ import annotations

import json
from datetime import datetime
import logging
import re

from sqlalchemy.orm import Session

from .db import AuditRow, utcnow

log = logging.getLogger("autotrader.audit")
_SECRET_KEY = re.compile(r"password|secret|token|credential|api_?key|setup_key", re.I)

CATEGORIES = ("auth", "config", "decision", "order", "risk", "broker", "system")


def scrub(value):
    """Copy of `value` with anything that looks like a secret blanked out."""
    if isinstance(value, dict):
        return {k: "[redacted]" if _SECRET_KEY.search(str(k)) else scrub(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub(v) for v in value]
    return value


def record(
    session: Session,
    category: str,
    action: str,
    *,
    actor_id: int | None = None,
    user_id: int | None = None,
    connection_id: int | None = None,
    instance_id: int | None = None,
    subject: str = "",
    detail: dict | None = None,
    ip: str = "",
    commit: bool = True,
    ts: datetime | None = None,
) -> AuditRow:
    if category not in CATEGORIES:
        raise ValueError(f"unknown audit category {category!r}")
    row = AuditRow(
        ts=ts or utcnow(), actor_id=actor_id, user_id=user_id if user_id is not None else actor_id,
        connection_id=connection_id, instance_id=instance_id, category=category, action=action,
        subject=subject[:254], detail=scrub(detail or {}), ip=ip[:64],
    )
    session.add(row)
    if commit:
        session.commit()
    log.info(json.dumps({
        "ts": row.ts.isoformat(), "category": category, "action": action, "actor": actor_id, "user": row.user_id,
        "connection": connection_id, "instance": instance_id, "subject": row.subject, "detail": row.detail, "ip": row.ip,
    }, default=str))
    return row
