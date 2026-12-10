"""HTTP layer: GET /health and POST /decide."""
from __future__ import annotations

import logging
import os
import time

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.api_types import ApiResponse, error
from app.session import Registry, Session
from app.validation import validate

logging.basicConfig(level=os.environ.get("NW_LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("nightwatch")

REQUEST_BUDGET = float(os.environ.get("NW_REQUEST_BUDGET", "7.5"))
MAX_BODY = int(os.environ.get("NW_MAX_BODY", str(256 * 1024)))

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
registry = Registry()


def _send(r: ApiResponse) -> JSONResponse:
    return JSONResponse(status_code=r.status, content=r.body)


@app.get("/health")
async def health() -> JSONResponse:
    return JSONResponse({"status": "ok"})


@app.post("/decide")
async def decide(request: Request) -> JSONResponse:
    deadline = time.monotonic() + REQUEST_BUDGET
    cl = request.headers.get("content-length")
    if cl is not None and cl.isdigit() and int(cl) > MAX_BODY:
        return _send(error(413, "TOO_LARGE"))
    raw = await request.body()
    if len(raw) > MAX_BODY:
        return _send(error(413, "TOO_LARGE"))

    ev = validate(raw)
    if isinstance(ev, ApiResponse):
        return _send(ev)
    s = registry.get_or_create(ev)
    if isinstance(s, ApiResponse):
        if s.body.get("error") == "UNKNOWN_SESSION":
            log.info("unknown session probe")
        return _send(s)
    assert isinstance(s, Session)
    acct_err = s.account_error(ev)
    if acct_err is not None:
        return _send(acct_err)
    resp = await s.submit(ev, deadline)
    if resp.status == 409:
        log.info("409 %s session=%s seq=%s", resp.body.get("error"), ev.session_id, ev.seq)
    return _send(resp)


@app.exception_handler(Exception)
async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
    log.exception("unhandled error")
    return JSONResponse(status_code=500, content={"error": "INTERNAL"})
