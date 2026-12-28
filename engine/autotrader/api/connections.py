"""A user's exchange connections, budgets, strategy instances and their switches."""
from __future__ import annotations

import logging
import re

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import audit, crypto
from ..config import Settings
from ..db import ExchangeConnectionRow, StrategyInstanceRow, UserRow, get_control, set_control, utcnow
from ..ledger import build_slice, instance_fills
from ..strategies.exits import EXIT_INFO, clean_exits
from ..strategies.library import STRATEGY_INFO, clean_params
from .deps import client_ip, current_user, get_cfg, get_db, get_exchanges, require_admin

log = logging.getLogger("autotrader.api")
router = APIRouter()
_SYMBOL = re.compile(r"^[A-Z0-9][A-Z0-9./-]{0,15}$")
MAX_SYMBOLS = 30
HOURLY_ORDER_FACTOR = 24
LIMIT_FIELDS = ("max_position_pct", "max_gross_exposure_pct", "max_daily_loss_pct", "max_drawdown_pct")


def bad(detail: str, status: int = 400) -> HTTPException:
    return HTTPException(status_code=status, detail=detail)


# --- helpers -----------------------------------------------------------------
def own_connection(db: Session, user: UserRow, connection_id: int) -> ExchangeConnectionRow:
    conn = db.get(ExchangeConnectionRow, connection_id)
    # Someone else's connection looks exactly like one that does not exist.
    if conn is None or conn.user_id != user.id or conn.removed_at is not None:
        raise bad("no such connection", 404)
    return conn


def own_instance(db: Session, user: UserRow, instance_id: int) -> StrategyInstanceRow:
    inst = db.get(StrategyInstanceRow, instance_id)
    if inst is None or inst.user_id != user.id or inst.removed_at is not None:
        raise bad("no such strategy", 404)
    return inst


def live_instances(db: Session, connection_id: int) -> list[StrategyInstanceRow]:
    return list(db.scalars(select(StrategyInstanceRow).where(
        StrategyInstanceRow.connection_id == connection_id, StrategyInstanceRow.removed_at.is_(None)
    ).order_by(StrategyInstanceRow.id)))


def connection_json(c: ExchangeConnectionRow) -> dict:
    return {
        "id": c.id, "exchange": c.exchange, "label": c.label, "key_hint": c.key_hint, "budget": c.budget,
        "currency": c.currency, "status": c.status, "status_detail": c.status_detail,
        "last_checked_at": c.last_checked_at, "paused": c.paused, "pause_reason": c.pause_reason,
        "killed": c.killed, "created_at": c.created_at,
    }


def instance_json(i: StrategyInstanceRow) -> dict:
    return {
        "id": i.id, "connection_id": i.connection_id, "name": i.name, "strategy": i.strategy, "params": i.params,
        "symbols": i.symbols, "allocation_pct": i.allocation_pct, "enabled": i.enabled, "wind_down": i.wind_down,
        "paused": i.paused, "pause_reason": i.pause_reason, "max_orders_per_day": i.max_orders_per_day,
        "exits": i.exits or {}, "timeframe": i.timeframe or "1d",
        **{f: getattr(i, f) for f in LIMIT_FIELDS}, "created_at": i.created_at,
    }


def check_account(spec, credentials: dict, db: Session | None = None, user: UserRow | None = None,
                  connection_id: int | None = None, ip: str = ""):
    """The broker account behind these credentials, or a 400/502 explaining why not.
    With `db`, the call to the exchange is written to the log whatever its outcome."""
    import time

    import httpx
    import requests

    def note(outcome: str, started: float, error: str = "") -> None:
        if db is None:
            return
        detail = {"exchange": spec.id, "ms": round((time.perf_counter() - started) * 1000, 1), "outcome": outcome}
        if error:
            detail["error"] = error
        audit.record(db, "broker", "get_account", actor_id=user.id if user else None, connection_id=connection_id,
                     subject="key check", detail=detail, ip=ip)

    started = time.perf_counter()
    try:
        account = spec.make_broker(credentials).get_account()
    except (requests.ConnectionError, requests.Timeout, httpx.TransportError, ConnectionError, TimeoutError) as e:
        note("error", started, f"{type(e).__name__}: could not reach the exchange")
        raise bad(f"could not reach {spec.name}; try again shortly", 502)
    except Exception as e:  # noqa: BLE001 - any rejection by the exchange is a user-facing "no"
        log.info("credential check failed for %s: %s", spec.id, type(e).__name__)
        note("error", started, f"{type(e).__name__}: keys not accepted")
        raise bad(f"{spec.name} did not accept those keys. Check they are the paper-trading key and secret.")
    note("ok", started)
    return account


def clean_credentials(spec, supplied: dict) -> dict:
    creds = {}
    for f in spec.credential_fields:
        value = str(supplied.get(f.name, "")).strip()
        if not value or len(value) > 512:
            raise bad(f"{f.label} is required")
        creds[f.name] = value
    return creds


def check_budget(budget: float, equity: float, currency: str, others: float = 0.0) -> float:
    if not (budget >= 0) or budget != budget:
        raise bad("budget must be zero or more")
    if budget > equity + 0.005:
        raise bad(f"budget {budget:,.2f} {currency} is more than the account holds ({equity:,.2f} {currency})")
    if others and budget + others > equity + 0.005:
        raise bad(f"this account holds {equity:,.2f} {currency} and {others:,.2f} of it is already the budget of your "
                  f"other connection to the same account, so at most {max(0.0, equity - others):,.2f} is left")
    return round(float(budget), 2)


def sibling_budgets(db: Session, exchanges: dict, spec, account_key: str) -> float:
    """Budgets of other connections that are views of the same exchange account
    (Alpaca stocks and Alpaca crypto share one account and its cash)."""
    if not spec.account_group:
        return 0.0
    prints = [crypto.fingerprint(s.id, account_key) for s in exchanges.values()
              if s.account_group == spec.account_group and s.id != spec.id]
    if not prints:
        return 0.0
    return float(db.scalar(select(func.coalesce(func.sum(ExchangeConnectionRow.budget), 0.0)).where(
        ExchangeConnectionRow.key_fingerprint.in_(prints), ExchangeConnectionRow.removed_at.is_(None))) or 0.0)


def reset_baselines(db: Session, connection_id: int) -> None:
    """A slice that changes size would otherwise look like a sudden loss or gain."""
    for inst in live_instances(db, connection_id):
        inst.baseline_at = utcnow()


# --- catalogue ---------------------------------------------------------------
@router.get("/api/exchanges")
def list_exchanges(_: UserRow = Depends(current_user), exchanges: dict = Depends(get_exchanges)):
    return [spec.public() for spec in exchanges.values()]


@router.get("/api/strategies")
def list_strategies(_: UserRow = Depends(current_user), cfg: Settings = Depends(get_cfg)):
    return {
        "strategies": [{"id": k, **v} for k, v in STRATEGY_INFO.items()],
        "exit_settings": EXIT_INFO, "hourly_order_factor": HOURLY_ORDER_FACTOR,
        "limit_ceilings": {f: getattr(cfg, f) for f in LIMIT_FIELDS} | {"max_orders_per_day": cfg.max_orders_per_day},
    }


# --- connections -------------------------------------------------------------
class ConnectionIn(BaseModel):
    exchange: str
    label: str = ""
    credentials: dict[str, str]
    budget: float = 0.0


@router.get("/api/connections")
def list_connections(db: Session = Depends(get_db), user: UserRow = Depends(current_user)):
    rows = db.scalars(select(ExchangeConnectionRow).where(
        ExchangeConnectionRow.user_id == user.id, ExchangeConnectionRow.removed_at.is_(None)
    ).order_by(ExchangeConnectionRow.id))
    return [connection_json(c) for c in rows]


@router.post("/api/connections")
def add_connection(body: ConnectionIn, request: Request, db: Session = Depends(get_db),
                   user: UserRow = Depends(current_user), cfg: Settings = Depends(get_cfg),
                   exchanges: dict = Depends(get_exchanges)):
    spec = exchanges.get(body.exchange)
    if spec is None:
        raise bad("unknown exchange")
    creds = clean_credentials(spec, body.credentials)
    fp = crypto.fingerprint(spec.id, creds[spec.account_field])
    if db.scalar(select(ExchangeConnectionRow).where(
            ExchangeConnectionRow.key_fingerprint == fp, ExchangeConnectionRow.removed_at.is_(None))):
        # Two connections trading one exchange account could not be told apart.
        raise bad("that exchange account is already connected", 409)
    account = check_account(spec, creds, db, user, ip=client_ip(request))
    budget = check_budget(body.budget, account.equity, spec.currency,
                          sibling_budgets(db, exchanges, spec, creds[spec.account_field]))
    conn = ExchangeConnectionRow(
        user_id=user.id, exchange=spec.id, label=(body.label.strip() or spec.name)[:64],
        credentials=crypto.encrypt(cfg.secrets_key, creds), key_hint="…" + creds[spec.account_field][-4:],
        key_fingerprint=fp, budget=budget, currency=spec.currency, status="ok", last_checked_at=utcnow(),
    )
    db.add(conn)
    db.flush()
    audit.record(db, "config", "connection_added", actor_id=user.id, connection_id=conn.id, subject=conn.label,
                 ip=client_ip(request), detail={"exchange": spec.id, "budget": budget, "credentials": "stored encrypted",
                                                "account_equity": account.equity})
    return {**connection_json(conn), "account_equity": account.equity}


class ConnectionPatch(BaseModel):
    label: str | None = None
    budget: float | None = None


@router.patch("/api/connections/{connection_id}")
def update_connection(connection_id: int, body: ConnectionPatch, request: Request, db: Session = Depends(get_db),
                      user: UserRow = Depends(current_user), cfg: Settings = Depends(get_cfg),
                      exchanges: dict = Depends(get_exchanges)):
    conn = own_connection(db, user, connection_id)
    changes = {}
    if body.budget is not None and round(float(body.budget), 2) != conn.budget:
        spec = exchanges[conn.exchange]
        creds = crypto.decrypt(cfg.secrets_key, conn.credentials)
        account = check_account(spec, creds, db, user, conn.id, client_ip(request))
        new = check_budget(body.budget, account.equity, conn.currency,
                           sibling_budgets(db, exchanges, spec, creds[spec.account_field]))
        changes["budget"] = [conn.budget, new]
        conn.budget = new
        reset_baselines(db, conn.id)
    if body.label is not None and body.label.strip() and body.label.strip()[:64] != conn.label:
        changes["label"] = [conn.label, body.label.strip()[:64]]
        conn.label = body.label.strip()[:64]
    if changes:
        audit.record(db, "config", "connection_updated", actor_id=user.id, connection_id=conn.id, subject=conn.label,
                     ip=client_ip(request), detail=changes)
    return connection_json(conn)


class CredentialsIn(BaseModel):
    credentials: dict[str, str]


@router.post("/api/connections/{connection_id}/credentials")
def replace_credentials(connection_id: int, body: CredentialsIn, request: Request, db: Session = Depends(get_db),
                        user: UserRow = Depends(current_user), cfg: Settings = Depends(get_cfg),
                        exchanges: dict = Depends(get_exchanges)):
    conn = own_connection(db, user, connection_id)
    spec = exchanges[conn.exchange]
    creds = clean_credentials(spec, body.credentials)
    fp = crypto.fingerprint(spec.id, creds[spec.account_field])
    clash = db.scalar(select(ExchangeConnectionRow).where(
        ExchangeConnectionRow.key_fingerprint == fp, ExchangeConnectionRow.removed_at.is_(None),
        ExchangeConnectionRow.id != conn.id))
    if clash:
        raise bad("that exchange account is already connected", 409)
    check_account(spec, creds, db, user, conn.id, client_ip(request))
    conn.credentials = crypto.encrypt(cfg.secrets_key, creds)
    conn.key_hint, conn.key_fingerprint = "…" + creds[spec.account_field][-4:], fp
    conn.status, conn.status_detail, conn.last_checked_at = "ok", "", utcnow()
    audit.record(db, "config", "credentials_replaced", actor_id=user.id, connection_id=conn.id, subject=conn.label,
                 ip=client_ip(request))
    return connection_json(conn)


@router.post("/api/connections/{connection_id}/actions/{action}")
def connection_action(connection_id: int, action: str, request: Request, db: Session = Depends(get_db),
                      user: UserRow = Depends(current_user), cfg: Settings = Depends(get_cfg),
                      exchanges: dict = Depends(get_exchanges)):
    conn = own_connection(db, user, connection_id)
    detail: dict = {}
    if action == "verify":
        try:
            account = check_account(exchanges[conn.exchange], crypto.decrypt(cfg.secrets_key, conn.credentials),
                                    db, user, conn.id, client_ip(request))
            conn.status, conn.status_detail, detail = "ok", "", {"account_equity": account.equity}
        except HTTPException as e:
            conn.status, conn.status_detail, detail = "error", str(e.detail), {"error": str(e.detail)}
        conn.last_checked_at = utcnow()
    elif action == "pause":
        conn.paused, conn.pause_reason = True, "paused by you"
    elif action == "resume":
        conn.paused, conn.pause_reason = False, ""
        reset_baselines(db, conn.id)
    elif action == "kill":
        conn.killed, conn.kill_handled = True, False
    elif action == "clear-kill":
        # Coming back from a kill is deliberate: trading stays paused until resumed.
        conn.killed, conn.kill_handled, conn.paused, conn.pause_reason = False, False, True, "kill switch cleared; resume when ready"
    elif action == "remove":
        holding = [i.name for i in live_instances(db, conn.id) if build_slice(0, instance_fills(db, i.id)).positions]
        if holding:
            raise bad("these strategies still hold positions: " + ", ".join(holding) + ". Wind them down first.", 409)
        for inst in live_instances(db, conn.id):
            inst.removed_at = utcnow()
        conn.removed_at = utcnow()
    else:
        raise bad("unknown action", 404)
    category = "config" if action in ("verify", "remove") else "risk"
    audit.record(db, category, f"connection_{action.replace('-', '_')}", actor_id=user.id, connection_id=conn.id,
                 subject=conn.label, ip=client_ip(request), detail=detail)
    return connection_json(conn)


# --- strategy instances ------------------------------------------------------
class InstanceIn(BaseModel):
    name: str = ""
    strategy: str
    params: dict = {}
    symbols: list[str]
    allocation_pct: float
    max_position_pct: float | None = None
    max_gross_exposure_pct: float | None = None
    max_daily_loss_pct: float | None = None
    max_drawdown_pct: float | None = None
    max_orders_per_day: int | None = None
    exits: dict | None = None
    timeframe: str | None = None


class InstancePatch(BaseModel):
    name: str | None = None
    params: dict | None = None
    symbols: list[str] | None = None
    allocation_pct: float | None = None
    max_position_pct: float | None = None
    max_gross_exposure_pct: float | None = None
    max_daily_loss_pct: float | None = None
    max_drawdown_pct: float | None = None
    max_orders_per_day: int | None = None
    exits: dict | None = None
    timeframe: str | None = None


def clean_timeframe(value: str | None, spec) -> str:
    value = value or "1d"
    allowed = spec.timeframes if spec else ("1d",)
    if value not in allowed:
        raise bad(f"{spec.name if spec else 'this exchange'} can only be traded once a day" if value == "1h"
                  else f"unknown trading frequency {value!r}")
    return value


def exit_rules(raw: dict | None) -> dict:
    try:
        return clean_exits(raw)
    except ValueError as e:
        raise bad(str(e))


def clean_symbols(symbols: list[str], spec=None) -> list[str]:
    out = list(dict.fromkeys(s.strip().upper() for s in symbols if s.strip()))
    if not out:
        raise bad("choose at least one symbol")
    if len(out) > MAX_SYMBOLS:
        raise bad(f"at most {MAX_SYMBOLS} symbols per strategy")
    for s in out:
        if not _SYMBOL.match(s):
            raise bad(f"{s!r} is not a valid symbol")
        if spec is not None and spec.symbol_pattern and not re.fullmatch(spec.symbol_pattern, s):
            raise bad(f"{s} cannot be traded on {spec.name}. {spec.symbol_hint}.")
    return out


def clean_limits(body, cfg: Settings, current: StrategyInstanceRow | None = None, timeframe: str = "1d") -> dict:
    """Limits may be tightened freely but never loosened past the install's ceilings."""
    out = {}
    for f in LIMIT_FIELDS:
        ceiling = getattr(cfg, f)
        value = getattr(body, f)
        if value is None:
            value = getattr(current, f) if current else ceiling
        if not 0 < value <= ceiling:
            raise bad(f"{f} must be above 0 and at most {ceiling}")
        out[f] = float(value)
    orders = body.max_orders_per_day
    if orders is None:
        orders = current.max_orders_per_day if current else cfg.max_orders_per_day
    most = cfg.max_orders_per_day * (HOURLY_ORDER_FACTOR if timeframe == "1h" else 1)  # an hourly strategy decides 24 times a day
    if not 1 <= orders <= most:
        raise bad(f"orders per day must be between 1 and {most}")
    out["max_orders_per_day"] = int(orders)
    return out


def check_allocation(db: Session, connection_id: int, pct: float, exclude: int | None = None) -> float:
    if not 0 < pct <= 1:
        raise bad("allocation must be above 0% and at most 100% of the budget")
    used = sum(i.allocation_pct for i in live_instances(db, connection_id) if i.id != exclude)
    if used + pct > 1 + 1e-9:
        raise bad(f"only {max(0.0, 1 - used):.0%} of the budget is unallocated")
    return float(pct)


@router.get("/api/connections/{connection_id}/instances")
def list_instances(connection_id: int, db: Session = Depends(get_db), user: UserRow = Depends(current_user)):
    conn = own_connection(db, user, connection_id)
    return [instance_json(i) for i in live_instances(db, conn.id)]


@router.post("/api/connections/{connection_id}/instances")
def add_instance(connection_id: int, body: InstanceIn, request: Request, db: Session = Depends(get_db),
                 user: UserRow = Depends(current_user), cfg: Settings = Depends(get_cfg),
                 exchanges: dict = Depends(get_exchanges)):
    conn = own_connection(db, user, connection_id)
    timeframe = clean_timeframe(body.timeframe, exchanges.get(conn.exchange))
    try:
        params = clean_params(body.strategy, body.params)
    except ValueError as e:
        raise bad(str(e))
    inst = StrategyInstanceRow(
        connection_id=conn.id, user_id=user.id, name=(body.name.strip() or STRATEGY_INFO[body.strategy]["label"])[:64],
        strategy=body.strategy, params=params, symbols=clean_symbols(body.symbols, exchanges.get(conn.exchange)),
        allocation_pct=check_allocation(db, conn.id, body.allocation_pct), baseline_at=utcnow(),
        exits=exit_rules(body.exits), timeframe=timeframe, **clean_limits(body, cfg, timeframe=timeframe),
    )
    db.add(inst)
    db.flush()
    audit.record(db, "config", "strategy_added", actor_id=user.id, connection_id=conn.id, instance_id=inst.id,
                 subject=inst.name, ip=client_ip(request), detail=instance_json(inst) | {"created_at": None})
    return instance_json(inst)


@router.patch("/api/instances/{instance_id}")
def update_instance(instance_id: int, body: InstancePatch, request: Request, db: Session = Depends(get_db),
                    user: UserRow = Depends(current_user), cfg: Settings = Depends(get_cfg),
                    exchanges: dict = Depends(get_exchanges)):
    inst = own_instance(db, user, instance_id)
    before = instance_json(inst)
    if body.name is not None and body.name.strip():
        inst.name = body.name.strip()[:64]
    if body.params is not None:
        try:
            inst.params = clean_params(inst.strategy, body.params)
        except ValueError as e:
            raise bad(str(e))
    if body.symbols is not None:
        wanted = clean_symbols(body.symbols)
        added = [s for s in wanted if s not in inst.symbols]  # what it already trades stays allowed
        if added:
            clean_symbols(added, exchanges.get(db.get(ExchangeConnectionRow, inst.connection_id).exchange))
        inst.symbols = wanted
    if body.allocation_pct is not None and body.allocation_pct != inst.allocation_pct:
        inst.allocation_pct = check_allocation(db, inst.connection_id, body.allocation_pct, exclude=inst.id)
        inst.baseline_at = utcnow()
    if body.timeframe is not None:
        inst.timeframe = clean_timeframe(body.timeframe, exchanges.get(db.get(ExchangeConnectionRow, inst.connection_id).exchange))
    for field, value in clean_limits(body, cfg, inst, inst.timeframe or "1d").items():
        setattr(inst, field, value)
    if body.exits is not None:
        inst.exits = exit_rules(body.exits)
    after = instance_json(inst)
    changes = {k: [before[k], after[k]] for k in after if before[k] != after[k]}
    if changes:
        audit.record(db, "config", "strategy_updated", actor_id=user.id, connection_id=inst.connection_id,
                     instance_id=inst.id, subject=inst.name, ip=client_ip(request), detail=changes)
    return after


@router.post("/api/instances/{instance_id}/actions/{action}")
def instance_action(instance_id: int, action: str, request: Request, db: Session = Depends(get_db),
                    user: UserRow = Depends(current_user)):
    inst = own_instance(db, user, instance_id)
    holding = bool(build_slice(0, instance_fills(db, inst.id)).positions)
    if action == "pause":
        inst.paused, inst.pause_reason = True, "paused by you"
    elif action == "resume":
        inst.paused, inst.pause_reason, inst.baseline_at = False, "", utcnow()
    elif action == "enable":
        inst.enabled, inst.wind_down = True, False
    elif action == "disable":  # stop trading, keep whatever it holds
        inst.enabled, inst.wind_down = False, False
    elif action == "wind-down":  # sell everything at the next rebalance, then stop
        inst.enabled, inst.wind_down = True, True
    elif action == "remove":
        if holding:
            raise bad("this strategy still holds positions. Wind it down first.", 409)
        inst.removed_at = utcnow()
    else:
        raise bad("unknown action", 404)
    category = "config" if action in ("enable", "disable", "remove", "wind-down") else "risk"
    audit.record(db, category, f"strategy_{action.replace('-', '_')}", actor_id=user.id,
                 connection_id=inst.connection_id, instance_id=inst.id, subject=inst.name, ip=client_ip(request))
    return instance_json(inst)


# --- admin: stop everything --------------------------------------------------
@router.post("/api/admin/kill-all/{state}")
def kill_all(state: str, request: Request, db: Session = Depends(get_db), admin: UserRow = Depends(require_admin)):
    if state not in ("on", "off"):
        raise bad("unknown action", 404)
    if state == "on":
        for conn in db.scalars(select(ExchangeConnectionRow).where(ExchangeConnectionRow.removed_at.is_(None))):
            conn.kill_handled = False  # every connection must cancel its open orders again
    set_control(db, global_kill="1" if state == "on" else "0")  # commits
    audit.record(db, "risk", f"global_kill_{state}", actor_id=admin.id, ip=client_ip(request))
    return {"global_kill": state == "on"}


@router.get("/api/admin/system")
def system_state(db: Session = Depends(get_db), _: UserRow = Depends(require_admin), cfg: Settings = Depends(get_cfg)):
    return {"global_kill": get_control(db).get("global_kill") == "1", "env_kill": bool(cfg.kill_switch)}
