import logging
import os
import time

import psycopg
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from . import auth
from .api import admin, approvals, ledger, master, reports, risk, timesheets
from .db import mdb, pool

log = logging.getLogger("chronoledger")
app = FastAPI(title="ChronoLedger")


class ServerTiming:  # pure ASGI: no per-request task/queue overhead like BaseHTTPMiddleware
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        t0 = time.perf_counter()

        async def send2(msg):
            if msg["type"] == "http.response.start":
                msg.setdefault("headers", []).append(
                    (b"server-timing", b"app;dur=%.1f" % ((time.perf_counter() - t0) * 1000)))
            await send(msg)

        await self.app(scope, receive, send2)


app.add_middleware(ServerTiming)

_STATUS = {"42501": 403, "P0002": 404, "23514": 422, "23P01": 422, "23502": 422,
           "23505": 409, "23503": 409, "40001": 409}


@app.exception_handler(psycopg.Error)
def pg_error(request: Request, e: psycopg.Error):
    code = e.sqlstate or ""
    status = _STATUS.get(code) or (422 if code.startswith("22") else None)
    if status:
        return JSONResponse({"detail": e.diag.message_primary or str(e)}, status_code=status)
    log.exception("unhandled database error on %s", request.url.path)
    if isinstance(e, psycopg.OperationalError):
        return JSONResponse({"detail": "Database unavailable"}, status_code=503)
    return JSONResponse({"detail": "Internal server error"}, status_code=500)


api = "/api"
app.include_router(auth.router, prefix=api)
for m in (master, timesheets, approvals, ledger, reports, risk, admin):
    app.include_router(m.router, prefix=api)


@app.get("/api/health")
def health():
    try:
        with pool.connection() as c:
            c.execute("SELECT 1")
        pg = True
    except Exception:
        pg = False
    try:
        mdb.command("ping")
        mg = True
    except Exception:
        mg = False
    return {"ok": pg and mg, "postgres": pg, "mongo": mg}


FRONTEND_DIR = os.environ.get("FRONTEND_DIR")
if FRONTEND_DIR and os.path.isdir(FRONTEND_DIR):
    app.mount("/", StaticFiles(directory=FRONTEND_DIR, html=True), name="frontend")  # must be last
