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
import ipaddress
import json
import logging
import math
import time
import uuid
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
from starlette.requests import HTTPConnection

from api import fleet, fleet_activity
from api.auth.dependency import SESSION_COOKIE_NAME, AuthContext, _resolve_session, get_current_auth
from api.config import get_settings
from api.db import SessionFactory, get_session
from api.models import FleetCall, FleetMessage
from api.realtime import hub

log = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/fleet", tags=["fleet"])

limiter = fleet.RateLimiter()

# How often an open board socket re-checks the session it was opened with: an
# expired or deleted session, or an archived account, closes it within this
# long. (Logout only clears the cookie today, so it doesn't count: #35.)
WS_RECHECK_S = 60.0
# Close codes. 1008 is final in the web client (web/src/lib/realtime.ts);
# the other two make it reconnect, and the reconnect re-authenticates.
WS_ACTIVITY_ENDED = 4003  # still a human, no longer a viewer: reconnect board-only
WS_RECHECK_FAILED = 1011  # a transient error (say, "database is locked")

_RATE_DETAIL = ("Rate limit: burst 100, then 20 a second per token; an event costs 1, "
                "plus 1 per 4 KB of preview text")
PREVIEW_BYTES_PER_TOKEN = 4096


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


def _ingest_and_cards(account_id, events, now):  # type: ignore[no-untyped-def]
    with SessionFactory() as db:
        ids, rejected, frames = fleet.ingest(db, account_id, events, now)
        return fleet.cards_for(db, ids, fleet.now_utc()), rejected, frames


def activity_transport(request: Request) -> str | None:
    """Why activity can't be accepted on this request, or None if it can.

    Activity carries commands and their output (Hearth's rulings on #31):
    - the server switch must be on, else "activity disabled";
    - and the request must have come over TLS, or from loopback for local dev.

    "Over TLS" is the scheme uvicorn derives from X-Forwarded-Proto, which it
    takes only from the proxies in --forwarded-allow-ips (the pinned compose
    subnet, see scripts/entrypoint.sh). Caddy sets that header itself: https
    on the loopback-only listener tailscale serve points at, http on the LAN
    listener, whatever the client sent (web/Caddyfile)."""
    if not get_settings().fleet_activity:
        return "activity disabled"
    return None if secure_transport(request) else "activity needs TLS"


def secure_transport(conn: HTTPConnection) -> bool:
    """Over TLS (https, or wss for the socket), or a direct loopback client.

    Reads are held to this as well as ingest (Hearth, #31 round 2): activity
    is commands and their output, so it doesn't go back out in the clear
    either. Loopback counts only with no X-Forwarded-* header: through a
    proxy, client.host is what X-Forwarded-For said, not who connected."""
    if conn.url.scheme in ("https", "wss"):
        return True
    if "x-forwarded-for" in conn.headers or "x-forwarded-proto" in conn.headers:
        return False
    host = conn.client.host if conn.client else ""
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def activity_note(account: object, secure: bool) -> str | None:
    """For a viewer on the plain listener: where activity is."""
    if secure or not fleet_activity.can_view(account):
        return None
    url = get_settings().fleet_activity_url.strip()
    if url:
        return f"Activity is available over https at {url}"
    return "Activity is available over https."


def _clean_all(items, now, refused, account_id):  # type: ignore[no-untyped-def]
    """Validate and redact a batch. CPU-bound (redaction over 16 KB previews),
    so it runs in the threadpool, never on the event loop."""
    valid: list[tuple[int, fleet.CleanEvent]] = []
    rejected: list[dict[str, object]] = []
    for i, item in enumerate(items):
        # The budget is charged on the bytes as received, before redaction
        # reads them, so it bounds that work too (round-2 review).
        if (refused is None and isinstance(item, dict)
                and item.get("type") in fleet.ACTIVITY_TYPES | {"subagent.started"}
                and not fleet_activity.budget.charge(
                    account_id, fleet_activity.raw_preview_bytes(item), time.monotonic())):
            rejected.append({"index": i, "reason": fleet_activity.BUDGET_EXCEEDED})
            continue
        result = fleet.clean_event(item, now, refused)
        if isinstance(result, str):
            rejected.append({"index": i, "reason": result})
        else:
            valid.append((i, result))
    return valid, rejected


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
    # One token per event, plus one per PREVIEW_BYTES_PER_TOKEN of preview
    # text: redaction is linear now, but its worst case is about 5 ms a KB
    # (a regex per distinct secret value inside the vendored scrubber), so
    # the bucket bounds that CPU as well as the event count (round 2).
    preview = sum(fleet_activity.raw_preview_bytes(i) for i in items)
    cost = len(items) + preview // PREVIEW_BYTES_PER_TOKEN
    if cost > 1:
        rest = min(cost, limiter.burst) - 1
        wait = limiter.check(ctx.token_id, time.monotonic(), cost=rest)
        if wait:
            # The first token is already spent, and the retry pays it again.
            return _too_fast(wait + 1 / limiter.refill)

    now = fleet.now_utc()
    valid, rejected = await run_in_threadpool(
        _clean_all, items, now, activity_transport(request), ctx.account.id
    )

    if valid:
        cards, refused, frames = await run_in_threadpool(
            _ingest_and_cards, ctx.account.id, valid, now
        )
        rejected = sorted(rejected + refused, key=lambda r: r["index"])  # type: ignore[arg-type, return-value]
        for c in cards:
            hub.publish(fleet.FLEET_HUB_KEY, {"type": "fleet.session", "session": c})
        for f in frames:
            hub.publish(fleet_activity.FLEET_ACTIVITY_HUB_KEY, {**f, "handle": ctx.account.handle})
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


def _viewer(ctx: AuthContext) -> AuthContext:
    if not fleet_activity.can_view(ctx.account):
        raise HTTPException(status_code=403, detail="Not a fleet activity viewer")
    return ctx


def require_viewer(request: Request, ctx: AuthContext = Depends(require_human)) -> AuthContext:
    _viewer(ctx)
    if not secure_transport(request):
        raise HTTPException(status_code=403, detail="activity needs TLS")
    return ctx


@router.get("/agents")
def list_agents(
    request: Request,
    ctx: AuthContext = Depends(require_human),
    db: Session = Depends(get_session),
) -> dict[str, object]:
    """One panel per agent: its current session (the latest live one, else the
    latest), the others as previous sessions, and for activity viewers the
    current session's subagent tree."""
    now = fleet.now_utc()
    secure = secure_transport(request)
    viewer = fleet_activity.can_view(ctx.account) and secure
    by_handle: dict[str, list[dict[str, object]]] = {}
    for c in fleet.board(db, now, include_ended=True):
        by_handle.setdefault(str(c["handle"]), []).append(c)
    panels = []
    for handle, cards in sorted(by_handle.items()):
        live = [c for c in cards if c["state"] not in ("ended", "stale")]
        current = (live or cards)[0]  # board order is newest first
        panel: dict[str, object] = {
            "handle": handle,
            "display_name": current["display_name"],
            "current": current,
            "previous": [c for c in cards if c["id"] != current["id"]],
        }
        if viewer:
            s = fleet_activity.session_row(db, uuid.UUID(str(current["id"])))
            panel["subagents"] = fleet_activity.subagents(db, s) if s else []
        panels.append(panel)
    return {
        "agents": panels,
        "activity": viewer,
        "activity_note": activity_note(ctx.account, secure),
        "dm_slugs": fleet.dm_slugs(db, ctx.account.id),
        "now": fleet.iso(now),
        "stale_after_s": int(fleet.STALE_AFTER.total_seconds()),
        "needs_you_stale_after_s": int(fleet.NEEDS_YOU_STALE_AFTER.total_seconds()),
    }


def _uuid_or_404(v: str) -> uuid.UUID:
    try:
        return uuid.UUID(v)
    except ValueError:
        raise HTTPException(status_code=404, detail="Not found") from None


@router.get("/sessions/{row_id}/timeline")
def session_timeline(
    row_id: str,
    agent_id: str | None = Query(default=None, max_length=128),
    before: str | None = Query(default=None, max_length=128),
    limit: int = Query(default=100, ge=1, le=500),
    ctx: AuthContext = Depends(require_viewer),
    db: Session = Depends(get_session),
) -> dict[str, object]:
    """Calls and replies for a session, newest first. Summaries only: the full
    input and output come from GET /v1/fleet/calls/{id}, which is audited."""
    s = fleet_activity.session_row(db, _uuid_or_404(row_id))
    if s is None:
        raise HTTPException(status_code=404, detail="Not found")
    cursor = None
    if before:
        try:
            cursor = fleet_activity.decode_cursor(before)
        except ValueError:
            raise HTTPException(status_code=400, detail="Bad `before`") from None
    return fleet_activity.timeline(db, s, agent_id, cursor, limit)


VIA = Query(default="click", pattern="^(click|follow)$")


@router.get("/calls/{call_id}")
def get_call(
    call_id: str,
    via: str = VIA,
    ctx: AuthContext = Depends(require_viewer),
    db: Session = Depends(get_session),
) -> dict[str, object]:
    """The full captured input and output of one call. Every read is audited."""
    c = db.get(FleetCall, _uuid_or_404(call_id))
    if c is None or fleet.aware(c.at) < fleet.now_utc() - fleet_activity.retention():
        raise HTTPException(status_code=404, detail="Not found")
    fleet_activity.audit_expand(db, ctx.account.id, "call", c, via, tool_name=c.tool_name)
    return fleet_activity.call_full(c)


@router.get("/messages/{message_id}")
def get_message(
    message_id: str,
    via: str = VIA,
    ctx: AuthContext = Depends(require_viewer),
    db: Session = Depends(get_session),
) -> dict[str, object]:
    """The full text of one reply. Every read is audited."""
    m = db.get(FleetMessage, _uuid_or_404(message_id))
    if m is None or fleet.aware(m.at) < fleet.now_utc() - fleet_activity.retention():
        raise HTTPException(status_code=404, detail="Not found")
    fleet_activity.audit_expand(db, ctx.account.id, "message", m, via)
    return {**fleet_activity.message_summary(m), "text": m.text, "truncated": m.truncated}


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
        viewer = fleet_activity.can_view(ctx.account) and secure_transport(websocket)
    finally:
        db.close()

    await websocket.accept()
    queue = await hub.subscribe(fleet.FLEET_HUB_KEY)
    # Activity frames (summaries, never full output) go only to viewers.
    activity_q = await hub.subscribe(fleet_activity.FLEET_ACTIVITY_HUB_KEY) if viewer else None
    await websocket.send_json({"type": "hello", "channel": "fleet", "activity": viewer})

    async def pump() -> None:
        while True:
            await websocket.send_json(await queue.get())

    async def pump_activity() -> None:
        while True:
            await websocket.send_json(await activity_q.get())  # type: ignore[union-attr]

    async def drain() -> None:
        while True:
            await websocket.receive_text()

    async def recheck() -> None:
        # The handshake proved the session once; an expired or deleted session
        # or an archived account must not leave the board streaming, and a
        # viewer taken off SYNAPSE_FLEET_VIEWERS must stop getting activity
        # frames (the client reconnects and gets the board without them).
        while True:
            await asyncio.sleep(WS_RECHECK_S)
            try:
                access = await run_in_threadpool(_session_access, raw_session)
            except Exception:
                log.warning("fleet ws: session re-check failed; asking the client to reconnect")
                await websocket.close(code=WS_RECHECK_FAILED, reason="recheck failed")
                return
            if access is None:
                await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="session ended")
                return
            if viewer and not access:
                await websocket.close(code=WS_ACTIVITY_ENDED, reason="activity access ended")
                return

    tasks = {
        asyncio.create_task(pump()),
        asyncio.create_task(drain()),
        asyncio.create_task(recheck()),
    }
    if activity_q is not None:
        tasks.add(asyncio.create_task(pump_activity()))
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
        if activity_q is not None:
            await hub.unsubscribe(fleet_activity.FLEET_ACTIVITY_HUB_KEY, activity_q)
        try:
            await websocket.close()
        except Exception:
            pass


def _session_access(raw_session: str) -> bool | None:
    """None if the session no longer proves a human; else whether that human
    may still see activity. Anything but an auth refusal (a database error)
    raises, so the caller can tell "signed out" from "try again"."""
    with SessionFactory() as db:
        try:
            ctx = _resolve_session(raw_session, db)
        except HTTPException:
            return None
        if ctx.account.kind != "human":
            return None
        return fleet_activity.can_view(ctx.account)


async def prune_loop() -> None:
    """Hourly: activity past its retention (72 h by default). Daily: raw events
    and silent session rows older than 7 days. Both run once at startup too."""
    hour = 0
    while True:
        # Separate tries: a failed activity prune mustn't skip the daily one.
        try:
            n_act = await asyncio.to_thread(_prune_activity)
            if n_act:
                log.info("fleet: pruned %d activity rows past retention", n_act)
        except Exception:
            log.exception("fleet: activity prune failed; will retry next hour")
        if hour % 24 == 0:
            try:
                n_ev, n_s = await asyncio.to_thread(_prune_once)
                if n_ev or n_s:
                    log.info("fleet: pruned %d events and %d sessions older than 7 days",
                             n_ev, n_s)
            except Exception:
                log.exception("fleet: daily prune failed; will retry tomorrow")
        hour += 1
        await asyncio.sleep(3600)


def _prune_activity() -> int:
    with SessionFactory() as db:
        return fleet_activity.prune(db)


def _prune_once() -> tuple[int, int]:
    with SessionFactory() as db:
        return fleet.prune(db)
