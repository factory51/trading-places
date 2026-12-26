"""First-run setup, sign-in, invites and user administration."""
from __future__ import annotations

import hmac
from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import audit
from ..auth import (check_password_rules, create_session, create_user, end_sessions, hash_password, new_token,
                    normalise_email, open_invite, verify_password)
from ..config import Settings
from ..db import AuditRow, ExchangeConnectionRow, InviteRow, SessionRow, UserRow, utcnow
from .deps import COOKIE, client_ip, current_session, current_user, get_cfg, get_db, require_admin

router = APIRouter()

WINDOW = timedelta(minutes=15)
MAX_FAILS_PER_SUBJECT = 5
MAX_FAILS_PER_IP = 20


def user_json(u: UserRow) -> dict:
    return {"id": u.id, "email": u.email, "role": u.role, "status": u.status, "created_at": u.created_at}


def bad_request(e: ValueError) -> HTTPException:
    return HTTPException(status_code=400, detail=str(e))


def throttle(db: Session, action: str, subject: str, ip: str) -> None:
    """Refuse further attempts after repeated failures, counted from the audit log."""
    since = utcnow() - WINDOW
    base = select(func.count()).select_from(AuditRow).where(
        AuditRow.category == "auth", AuditRow.action == action, AuditRow.ts > since)
    by_subject = db.scalar(base.where(AuditRow.subject == subject)) if subject else 0
    by_ip = db.scalar(base.where(AuditRow.ip == ip)) if ip else 0
    if by_subject >= MAX_FAILS_PER_SUBJECT or by_ip >= MAX_FAILS_PER_IP:
        raise HTTPException(status_code=429, detail="too many failed attempts; try again in 15 minutes")


def sign_in(response: Response, db: Session, cfg: Settings, user: UserRow, ip: str) -> None:
    raw = create_session(db, user, cfg.session_days, ip)
    response.set_cookie(COOKIE, raw, max_age=cfg.session_days * 86400, httponly=True, samesite="strict",
                        secure=cfg.cookie_secure, path="/")


# --- first run ---------------------------------------------------------------
class SetupIn(BaseModel):
    setup_key: str
    email: str
    password: str


@router.get("/api/setup")
def setup_status(db: Session = Depends(get_db)):
    return {"needs_setup": db.scalar(select(func.count()).select_from(UserRow)) == 0}


@router.post("/api/setup")
def setup(body: SetupIn, request: Request, response: Response, db: Session = Depends(get_db),
          cfg: Settings = Depends(get_cfg)):
    ip = client_ip(request)
    if db.scalar(select(func.count()).select_from(UserRow)) != 0:
        raise HTTPException(status_code=409, detail="setup has already been completed")
    throttle(db, "setup_failed", "", ip)
    # Fails closed: with no SETUP_KEY configured, nobody can create the admin.
    if not cfg.setup_key or not hmac.compare_digest(body.setup_key.strip().encode(), cfg.setup_key.encode()):
        audit.record(db, "auth", "setup_failed", subject=body.email[:254], ip=ip)
        raise HTTPException(status_code=403, detail="that setup key is not correct")
    try:
        user = create_user(db, body.email, body.password, "admin")
    except ValueError as e:
        raise bad_request(e)
    sign_in(response, db, cfg, user, ip)
    audit.record(db, "auth", "admin_created", actor_id=user.id, subject=user.email, ip=ip)
    return user_json(user)


# --- sign in / out -----------------------------------------------------------
class LoginIn(BaseModel):
    email: str
    password: str


@router.post("/api/auth/login")
def login(body: LoginIn, request: Request, response: Response, db: Session = Depends(get_db),
          cfg: Settings = Depends(get_cfg)):
    ip = client_ip(request)
    email = body.email.strip().lower()[:254]
    throttle(db, "login_failed", email, ip)
    user = db.scalar(select(UserRow).where(UserRow.email == email))
    ok = verify_password(user.password_hash if user else None, body.password)
    if not ok or user.status != "active":
        audit.record(db, "auth", "login_failed", user_id=user.id if user else None, subject=email, ip=ip)
        raise HTTPException(status_code=401, detail="email or password is not correct")
    sign_in(response, db, cfg, user, ip)
    audit.record(db, "auth", "login", actor_id=user.id, subject=user.email, ip=ip)
    return user_json(user)


@router.post("/api/auth/logout")
def logout(request: Request, response: Response, db: Session = Depends(get_db),
           found: tuple[UserRow, SessionRow] = Depends(current_session)):
    user, session = found
    db.delete(session)
    response.delete_cookie(COOKIE, path="/")
    audit.record(db, "auth", "logout", actor_id=user.id, subject=user.email, ip=client_ip(request))
    return {"ok": True}


@router.get("/api/auth/me")
def me(user: UserRow = Depends(current_user), db: Session = Depends(get_db)):
    connections = db.scalar(select(func.count()).select_from(ExchangeConnectionRow).where(
        ExchangeConnectionRow.user_id == user.id, ExchangeConnectionRow.removed_at.is_(None)))
    # Until an exchange account is connected, the site shows only the onboarding step.
    return {**user_json(user), "onboarded": connections > 0}


class PasswordIn(BaseModel):
    current: str
    new: str


@router.post("/api/auth/password")
def change_password(body: PasswordIn, request: Request, db: Session = Depends(get_db),
                    found: tuple[UserRow, SessionRow] = Depends(current_session)):
    user, session = found
    ip = client_ip(request)
    throttle(db, "password_change_failed", user.email, ip)
    if not verify_password(user.password_hash, body.current):
        audit.record(db, "auth", "password_change_failed", actor_id=user.id, subject=user.email, ip=ip)
        raise HTTPException(status_code=403, detail="current password is not correct")
    try:
        check_password_rules(body.new)
    except ValueError as e:
        raise bad_request(e)
    user.password_hash = hash_password(body.new)
    end_sessions(db, user.id, keep=session.id)  # sign out every other browser
    audit.record(db, "auth", "password_changed", actor_id=user.id, subject=user.email, ip=ip)
    return {"ok": True}


# --- invites -----------------------------------------------------------------
class InviteIn(BaseModel):
    email: str


def invite_json(i: InviteRow) -> dict:
    state = "used" if i.used_at else "revoked" if i.revoked_at else "open"
    if state == "open" and i.expires_at.replace(tzinfo=None) < utcnow().replace(tzinfo=None):
        state = "expired"
    return {"id": i.id, "email": i.email, "state": state, "created_at": i.created_at, "expires_at": i.expires_at}


@router.post("/api/admin/invites")
def create_invite(body: InviteIn, request: Request, db: Session = Depends(get_db),
                  cfg: Settings = Depends(get_cfg), admin: UserRow = Depends(require_admin)):
    try:
        email = normalise_email(body.email)
    except ValueError as e:
        raise bad_request(e)
    if db.scalar(select(UserRow).where(UserRow.email == email)):
        raise HTTPException(status_code=409, detail="an account with that email already exists")
    raw, hashed = new_token()
    invite = InviteRow(token_hash=hashed, email=email, created_by=admin.id,
                       expires_at=utcnow() + timedelta(days=cfg.invite_days))
    db.add(invite)
    db.flush()
    audit.record(db, "auth", "invite_created", actor_id=admin.id, subject=email, ip=client_ip(request),
                 detail={"invite_id": invite.id})
    # The token is shown this once; only its hash is stored.
    return {**invite_json(invite), "token": raw, "path": f"/invite/{raw}"}


@router.get("/api/admin/invites")
def list_invites(db: Session = Depends(get_db), _: UserRow = Depends(require_admin)):
    return [invite_json(i) for i in db.scalars(select(InviteRow).order_by(InviteRow.id.desc()).limit(200))]


@router.post("/api/admin/invites/{invite_id}/revoke")
def revoke_invite(invite_id: int, request: Request, db: Session = Depends(get_db),
                  admin: UserRow = Depends(require_admin)):
    invite = db.get(InviteRow, invite_id)
    if invite is None or invite.used_at:
        raise HTTPException(status_code=404, detail="no open invite with that id")
    invite.revoked_at = invite.revoked_at or utcnow()
    audit.record(db, "auth", "invite_revoked", actor_id=admin.id, subject=invite.email, ip=client_ip(request),
                 detail={"invite_id": invite.id})
    return invite_json(invite)


@router.get("/api/invites/{token}")
def view_invite(token: str, db: Session = Depends(get_db)):
    invite = open_invite(db, token)
    if invite is None:
        raise HTTPException(status_code=404, detail="this invite link is not valid any more")
    return {"email": invite.email}


class AcceptIn(BaseModel):
    password: str


@router.post("/api/invites/{token}/accept")
def accept_invite(token: str, body: AcceptIn, request: Request, response: Response, db: Session = Depends(get_db),
                  cfg: Settings = Depends(get_cfg)):
    ip = client_ip(request)
    invite = open_invite(db, token)
    if invite is None:
        raise HTTPException(status_code=404, detail="this invite link is not valid any more")
    if db.scalar(select(UserRow).where(UserRow.email == invite.email)):
        raise HTTPException(status_code=409, detail="an account with that email already exists")
    try:
        user = create_user(db, invite.email, body.password, "user")
    except ValueError as e:
        raise bad_request(e)
    invite.used_at = utcnow()
    sign_in(response, db, cfg, user, ip)
    audit.record(db, "auth", "invite_accepted", actor_id=user.id, subject=user.email, ip=ip,
                 detail={"invite_id": invite.id})
    return user_json(user)


# --- users -------------------------------------------------------------------
@router.get("/api/admin/users")
def list_users(db: Session = Depends(get_db), _: UserRow = Depends(require_admin)):
    return [user_json(u) for u in db.scalars(select(UserRow).order_by(UserRow.id))]


@router.post("/api/admin/users/{user_id}/{action}")
def set_user_status(user_id: int, action: str, request: Request, db: Session = Depends(get_db),
                    admin: UserRow = Depends(require_admin)):
    if action not in ("disable", "enable"):
        raise HTTPException(status_code=404, detail="unknown action")
    user = db.get(UserRow, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="no such user")
    if user.id == admin.id:
        raise HTTPException(status_code=400, detail="you cannot disable your own account")
    user.status = "disabled" if action == "disable" else "active"
    if action == "disable":
        end_sessions(db, user.id)
    audit.record(db, "auth", f"user_{action}d", actor_id=admin.id, user_id=user.id, subject=user.email,
                 ip=client_ip(request))
    return user_json(user)
