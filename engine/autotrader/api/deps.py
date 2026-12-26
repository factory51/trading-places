from __future__ import annotations

from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from ..auth import user_for_session
from ..config import Settings, get_settings
from ..db import SessionRow, UserRow, make_session_factory

COOKIE = "at_session"
_factory = None


def get_cfg() -> Settings:
    return get_settings()


def get_exchanges() -> dict:
    from ..exchanges.registry import load_builtin

    return load_builtin()


def get_db():
    global _factory
    if _factory is None:
        _factory = make_session_factory(get_settings().database_url)
    with _factory() as session:
        yield session


def client_ip(request: Request) -> str:
    # nginx sets X-Real-IP; the API port itself is never published.
    return request.headers.get("x-real-ip") or (request.client.host if request.client else "")


def current_session(request: Request, db: Session = Depends(get_db)) -> tuple[UserRow, SessionRow]:
    found = user_for_session(db, request.cookies.get(COOKIE))
    if found is None:
        raise HTTPException(status_code=401, detail="not signed in")
    return found


def current_user(found: tuple[UserRow, SessionRow] = Depends(current_session)) -> UserRow:
    return found[0]


def require_admin(user: UserRow = Depends(current_user)) -> UserRow:
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="admin only")
    return user
