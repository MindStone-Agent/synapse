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
import time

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
from api.db import SessionFactory, get_session
from api.realtime import hub

log = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/fleet", tags=["fleet"])

limiter = fleet.RateLimiter()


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


def _ingest_and_cards(account_id, events):  # type: ignore[no-untyped-def]
    with SessionFactory() as db:
        ids = fleet.ingest(db, account_id, events)
        return fleet.cards_for(db, ids, fleet.now_utc())


@router.post("/events", status_code=202)
async def post_events(request: Request, ctx: AuthContext = Depends(require_agent)) -> JSONResponse:
    if not limiter.allow(ctx.token_id, time.monotonic()):
        return JSONResponse(
            {"detail": "Rate limit: 10 requests per second per token"},
            status_code=429,
            headers={"Retry-After": "1"},
        )
    raw = await _read_capped(request)
    try:
        body = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="Body must be JSON") from None
    if not isinstance(body, dict) or not isinstance(body.get("events"), list):
        raise HTTPException(status_code=400, detail='Body must be {"events": [...]}')
    items = body["events"]
    if len(items) > fleet.MAX_EVENTS_PER_REQUEST:
        raise HTTPException(status_code=413, detail="At most 100 events per request")

    now = fleet.now_utc()
    accepted: list[fleet.CleanEvent] = []
    rejected: list[dict[str, object]] = []
    for i, item in enumerate(items):
        result = fleet.clean_event(item, now)
        if isinstance(result, str):
            rejected.append({"index": i, "reason": result})
        else:
            accepted.append(result)

    if accepted:
        cards = await run_in_threadpool(_ingest_and_cards, ctx.account.id, accepted)
        for c in cards:
            hub.publish(fleet.FLEET_HUB_KEY, {"type": "fleet.session", "session": c})
    return JSONResponse({"accepted": len(accepted), "rejected": rejected}, status_code=202)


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
        "now": now.isoformat().replace("+00:00", "Z"),
        "stale_after_s": int(fleet.STALE_AFTER.total_seconds()),
    }


@router.get("/needs-you")
def list_needs_you(
    ctx: AuthContext = Depends(require_human),
    db: Session = Depends(get_session),
) -> dict[str, object]:
    return {"sessions": fleet.needs_you(db, fleet.now_utc())}


@router.websocket("/ws")
async def fleet_stream(websocket: WebSocket) -> None:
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

    tasks = {asyncio.create_task(pump()), asyncio.create_task(drain())}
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


async def prune_loop() -> None:
    """Daily: drop raw events older than 7 days. Runs once at startup too."""
    while True:
        try:
            n = await asyncio.to_thread(_prune_once)
            if n:
                log.info("fleet: pruned %d events older than 7 days", n)
        except Exception:
            log.exception("fleet: prune failed; will retry tomorrow")
        await asyncio.sleep(24 * 3600)


def _prune_once() -> int:
    with SessionFactory() as db:
        return fleet.prune_events(db)
