"""Passwords, session tokens and invite tokens."""
from __future__ import annotations

import hashlib
import re
import secrets
from datetime import timedelta

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from .db import InviteRow, SessionRow, UserRow, utcnow

MIN_PASSWORD = 10
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_hasher = PasswordHasher()
# Verified against when the email is unknown, so both cases take the same time.
_DUMMY_HASH = _hasher.hash("not-a-real-password")


def normalise_email(email: str) -> str:
    email = email.strip().lower()
    if len(email) > 254 or not _EMAIL.match(email):
        raise ValueError("that does not look like an email address")
    return email


def check_password_rules(password: str) -> None:
    if len(password) < MIN_PASSWORD:
        raise ValueError(f"password must be at least {MIN_PASSWORD} characters")
    if len(password) > 256:
        raise ValueError("password is too long")


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str | None, password: str) -> bool:
    try:
        return _hasher.verify(password_hash or _DUMMY_HASH, password) and password_hash is not None
    except (VerificationError, InvalidHashError):
        return False


def new_token() -> tuple[str, str]:
    """(value to hand out once, hash to store)."""
    raw = secrets.token_urlsafe(32)
    return raw, hash_token(raw)


def hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def create_user(db: Session, email: str, password: str, role: str) -> UserRow:
    check_password_rules(password)
    user = UserRow(email=normalise_email(email), password_hash=hash_password(password), role=role, status="active")
    db.add(user)
    db.flush()
    return user


def create_session(db: Session, user: UserRow, days: int, ip: str = "") -> str:
    raw, hashed = new_token()
    db.add(SessionRow(token_hash=hashed, user_id=user.id, expires_at=utcnow() + timedelta(days=days), ip=ip[:64]))
    db.execute(delete(SessionRow).where(SessionRow.expires_at < utcnow()))
    return raw


def user_for_session(db: Session, raw: str | None) -> tuple[UserRow, SessionRow] | None:
    if not raw:
        return None
    row = db.scalar(select(SessionRow).where(SessionRow.token_hash == hash_token(raw), SessionRow.expires_at > utcnow()))
    if row is None:
        return None
    user = db.get(UserRow, row.user_id)
    if user is None or user.status != "active":
        return None
    return user, row


def end_sessions(db: Session, user_id: int, keep: int | None = None) -> None:
    q = delete(SessionRow).where(SessionRow.user_id == user_id)
    if keep is not None:
        q = q.where(SessionRow.id != keep)
    db.execute(q)


def open_invite(db: Session, raw: str) -> InviteRow | None:
    """The invite for this token if it can still be used."""
    return db.scalar(
        select(InviteRow).where(
            InviteRow.token_hash == hash_token(raw),
            InviteRow.used_at.is_(None),
            InviteRow.revoked_at.is_(None),
            InviteRow.expires_at > utcnow(),
        )
    )
