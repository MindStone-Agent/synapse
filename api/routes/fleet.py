"""Fleet routes — Phase 0, read-only status board (synapse#31).

POST /v1/fleet/events      agents report about themselves (bearer, agents only)
GET  /v1/fleet/sessions    the board (session cookie, humans only)
GET  /v1/fleet/needs-you   sessions waiting on a human, oldest first
WS   /v1/fleet/ws          live card updates (session cookie, humans only)

Nothing here can change what an agent does. Agents can't read the board and
humans can't post events.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from urllib.parse import urlsplit

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from api import fleet
from api.auth.dependency import SESSION_COOKIE_NAME, AuthContext, _resolve_session, get_current_auth
from api.config import get_settings
from api.db import SessionFactory, get_session
from api.realtime import hub

log = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/fleet", tags=["fleet"])

limiter = fleet.RateLimiter()

# How often an open board socket re-checks the session it was opened with: a
# logout, an expiry or an archived account closes it within this long.
WS_RECHECK_S = 60.0

_RATE_DETAIL = "Rate limit: burst 100 events, then 20 a second per token"


def _too_fast(wait: float) -> JSONResponse:
    return JSONResponse(
        {"detail": _RATE_DETAIL},
        status_code=429,
        headers={"Retry-After": str(max(1, math.ceil(wait)))},
    )


def require_agent(ctx: AuthContext = Depends(get_current_auth)) -> AuthContext:
    if ctx.account.kind != "agent" or ctx.via != "bearer":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Agents only")
    return ctx


def require_human(ctx: AuthContext = Depends(get_current_auth)) -> AuthContext:
    if ctx.account.kind != "human" or ctx.via != "session":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Humans only")
    return ctx


async def _read_capped(request: Request) -> bytes:
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > fleet.MAX_BODY_BYTES:
                raise HTTPException(status_code=413, detail="Body over 64 KB")
        except ValueError:
            raise HTTPException(status_code=400, detail="Bad Content-Length") from None
    buf = bytearray()
    async for chunk in request.stream():
        buf.extend(chunk)
        if len(buf) > fleet.MAX_BODY_BYTES:
            raise HTTPException(status_code=413, detail="Body over 64 KB")
    return bytes(buf)


def _clean_all(items, now):  # type: ignore[no-untyped-def]
    """Sanitise every event. Redaction is linear but runs over up to 64 KB, so
    it runs here, in the threadpool, not on the event loop."""
    valid: list[tuple[int, fleet.CleanEvent]] = []
    rejected: list[dict[str, object]] = []
    for i, item in enumerate(items):
        result = fleet.clean_event(item, now)
        if isinstance(result, str):
            rejected.append({"index": i, "reason": result})
        else:
            valid.append((i, result))
    return valid, rejected


def _ingest_and_cards(account_id, events, now):  # type: ignore[no-untyped-def]
    with SessionFactory() as db:
        ids, rejected = fleet.ingest(db, account_id, events, now)
        return fleet.cards_for(db, ids, fleet.now_utc()), rejected


@router.post("/events", status_code=202)
async def post_events(request: Request, ctx: AuthContext = Depends(require_agent)) -> JSONResponse:
    # Charged per event: one token before the body is read (so an empty or
    # broken request still costs something), the rest once the batch size is
    # known. A batch the bucket can't cover is refused whole.
    wait = limiter.check(ctx.token_id, time.monotonic())
    if wait:
        return _too_fast(wait)
    raw = await _read_capped(request)
    try:
        body = json.loads(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise HTTPException(status_code=400, detail="Body must be JSON") from None
    if not isinstance(body, dict) or not isinstance(body.get("events"), list):
        raise HTTPException(status_code=400, detail='Body must be {"events": [...]}')
    items = body["events"]
    if len(items) > fleet.MAX_EVENTS_PER_REQUEST:
        raise HTTPException(status_code=413, detail="At most 100 events per request")
    if len(items) > 1:
        rest = min(len(items), limiter.burst) - 1
        wait = limiter.check(ctx.token_id, time.monotonic(), cost=rest)
        if wait:
            return _too_fast(wait)

    now = fleet.now_utc()
    valid, rejected = await run_in_threadpool(_clean_all, items, now)

    if valid:
        cards, refused = await run_in_threadpool(_ingest_and_cards, ctx.account.id, valid, now)
        rejected = sorted(rejected + refused, key=lambda r: r["index"])  # type: ignore[arg-type, return-value]
        for c in cards:
            hub.publish(fleet.FLEET_HUB_KEY, {"type": "fleet.session", "session": c})
    return JSONResponse(
        {"accepted": len(items) - len(rejected), "rejected": rejected}, status_code=202
    )


@router.get("/sessions")
def list_sessions(
    include: str | None = Query(default=None, pattern="^ended$"),
    ctx: AuthContext = Depends(require_human),
    db: Session = Depends(get_session),
) -> dict[str, object]:
    now = fleet.now_utc()
    return {
        "sessions": fleet.board(db, now, include_ended=include == "ended"),
        "dm_slugs": fleet.dm_slugs(db, ctx.account.id),
        "now": fleet.iso(now),
        "stale_after_s": int(fleet.STALE_AFTER.total_seconds()),
        "needs_you_stale_after_s": int(fleet.NEEDS_YOU_STALE_AFTER.total_seconds()),
    }


@router.get("/needs-you")
def list_needs_you(
    ctx: AuthContext = Depends(require_human),
    db: Session = Depends(get_session),
) -> dict[str, object]:
    return {"sessions": fleet.needs_you(db, fleet.now_utc())}


def origin_allowed(origin: str | None, host: str | None) -> bool:
    """Same-origin browsers only. The session cookie is SameSite=Lax, which a
    page on another port of the same host (or a sibling subdomain) still gets
    to send on a WebSocket handshake, so the board checks Origin itself.

    Allowed: no Origin (not a browser; it still needs the cookie), an Origin
    whose host:port is the Host the request came in on, the configured
    SYNAPSE_BASE_URL, or one of SYNAPSE_FLEET_WS_ORIGINS (comma-separated, for
    a dev proxy that rewrites Host)."""
    if origin is None:
        return True
    netloc = urlsplit(origin).netloc.lower()
    if not netloc:
        return False
    if host and netloc == host.lower():
        return True
    settings = get_settings()
    extra = settings.fleet_ws_origins.split(",")
    allowed = {o.strip().rstrip("/").lower() for o in extra if o.strip()}
    if settings.base_url:
        allowed.add(settings.base_url.rstrip("/").lower())
    return origin.rstrip("/").lower() in allowed


@router.websocket("/ws")
async def fleet_stream(websocket: WebSocket) -> None:
    if not origin_allowed(websocket.headers.get("origin"), websocket.headers.get("host")):
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="origin not allowed")
        return
    raw_session = websocket.cookies.get(SESSION_COOKIE_NAME)
    if not raw_session:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="auth required")
        return
    db = SessionFactory()
    try:
        try:
            ctx = _resolve_session(raw_session, db)
        except Exception:
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="invalid session")
            return
        if ctx.account.kind != "human":
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="humans only")
            return
    finally:
        db.close()

    await websocket.accept()
    queue = await hub.subscribe(fleet.FLEET_HUB_KEY)
    await websocket.send_json({"type": "hello", "channel": "fleet"})

    async def pump() -> None:
        while True:
            await websocket.send_json(await queue.get())

    async def drain() -> None:
        while True:
            await websocket.receive_text()

    async def recheck() -> None:
        # The handshake proved the session once; a logout, an expiry or an
        # archived account must not leave the board streaming.
        while True:
            await asyncio.sleep(WS_RECHECK_S)
            if not await run_in_threadpool(_session_still_human, raw_session):
                await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="session ended")
                return

    tasks = {
        asyncio.create_task(pump()),
        asyncio.create_task(drain()),
        asyncio.create_task(recheck()),
    }
    try:
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for t in pending:
            t.cancel()
        for t in done:
            exc = t.exception()
            if exc and not isinstance(exc, WebSocketDisconnect):
                log.warning("fleet ws task error: %r", exc)
    finally:
        await hub.unsubscribe(fleet.FLEET_HUB_KEY, queue)
        try:
            await websocket.close()
        except Exception:
            pass


def _session_still_human(raw_session: str) -> bool:
    with SessionFactory() as db:
        try:
            ctx = _resolve_session(raw_session, db)
        except Exception:
            return False
        return ctx.account.kind == "human"


async def prune_loop() -> None:
    """Daily: drop raw events and silent session rows older than 7 days. Runs
    once at startup too."""
    while True:
        try:
            n_ev, n_s = await asyncio.to_thread(_prune_once)
            if n_ev or n_s:
                log.info("fleet: pruned %d events and %d sessions older than 7 days", n_ev, n_s)
        except Exception:
            log.exception("fleet: prune failed; will retry tomorrow")
        await asyncio.sleep(24 * 3600)


def _prune_once() -> tuple[int, int]:
    with SessionFactory() as db:
        return fleet.prune(db)
