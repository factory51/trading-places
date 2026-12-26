from __future__ import annotations

import logging
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from . import accounts, audit_routes, backtests, connections, dashboard, legacy, portfolio

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
app = FastAPI(title="autotrader", docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def same_origin_only(request: Request, call_next):
    """Reject state-changing requests sent from another site. Together with the
    SameSite=Strict session cookie this is the CSRF defence."""
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("origin")
        if origin and urlsplit(origin).netloc != request.headers.get("host", ""):
            return JSONResponse({"detail": "cross-site request refused"}, status_code=403)
    return await call_next(request)


@app.get("/api/health")
def health():
    return {"ok": True}


app.include_router(accounts.router)
app.include_router(audit_routes.router)
app.include_router(connections.router)
app.include_router(portfolio.router)
app.include_router(backtests.router)
app.include_router(legacy.router)
app.include_router(dashboard.router)
