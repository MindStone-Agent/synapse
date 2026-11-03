"""Fleet Phase 0 (synapse#31): event validation, the session state machine, and
the card shape the board reads.

Privacy rule: no prompt text, tool inputs or tool outputs are stored. The
reporter is expected not to send them; this module is the server-side
enforcement. Every event type has an allow-list of payload fields with a
sanitiser each, and anything not on the list is dropped before it reaches the
database, at the top level and in the payload.
"""

from __future__ import annotations

import math
import re
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from api.models import Account, Channel, ChannelMembership, FleetEvent, FleetSession

# --- Limits (contract section 2 and 3) ------------------------------------

MAX_EVENTS_PER_REQUEST = 100
MAX_BODY_BYTES = 64 * 1024
RATE_LIMIT_PER_SECOND = 10
TS_CLAMP = timedelta(minutes=5)
STALE_AFTER = timedelta(minutes=15)
ENDED_VISIBLE_FOR = timedelta(hours=24)
BOARD_WINDOW = timedelta(hours=24)  # non-ended sessions silent longer than this leave the board
EVENT_RETENTION = timedelta(days=7)
MAX_OPEN_TASKS = 20

# Hub key for the fleet stream. Channel ids are random uuid4s, so a fixed
# uuid5 can't collide with one.
FLEET_HUB_KEY = uuid.uuid5(uuid.NAMESPACE_URL, "synapse:fleet")


def now_utc() -> datetime:
    return datetime.now(tz=UTC)


def aware(dt: datetime) -> datetime:
    """SQLite hands back naive datetimes; they are UTC."""
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


# --- Field sanitisers -------------------------------------------------------
# Each returns the cleaned value, or None to drop the field.

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def _text(limit: int) -> Callable[[Any], str | None]:
    def clean(v: Any) -> str | None:
        if not isinstance(v, str):
            return None
        v = _CONTROL.sub(" ", v).strip()
        return v[:limit] or None

    return clean


def _basename(limit: int) -> Callable[[Any], str | None]:
    text = _text(limit * 4)

    def clean(v: Any) -> str | None:
        v = text(v)
        if v is None:
            return None
        base = re.split(r"[\\/]", v.rstrip("/\\"))[-1]
        return base[:limit] or None

    return clean


def _choice(*allowed: str) -> Callable[[Any], str | None]:
    def clean(v: Any) -> str | None:
        return v if isinstance(v, str) and v in allowed else None

    return clean


def _number(lo: float, hi: float) -> Callable[[Any], float | None]:
    def clean(v: Any) -> float | None:
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return None
        f = float(v)
        if not math.isfinite(f):
            return None
        return min(hi, max(lo, f))

    return clean


def _integer(lo: int, hi: int) -> Callable[[Any], int | None]:
    num = _number(lo, hi)

    def clean(v: Any) -> int | None:
        f = num(v)
        return None if f is None else int(f)

    return clean


# Defence in depth for task subjects: the reporter redacts first, this
# catches the obvious shapes it might miss.
_SECRETISH = re.compile(
    r"(?i)(sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}"
    r"|xox[abprs]-[A-Za-z0-9-]{10,}|bearer\s+[A-Za-z0-9._~+/=-]{16,}"
    r"|(?:password|passwd|secret|token|api[_-]?key)\s*[:=]\s*\S+"
    r"|[A-Za-z0-9+/_-]{32,}={0,2})"
)


def _subject(v: Any) -> str | None:
    v = _text(400)(v)
    if v is None:
        return None
    return _SECRETISH.sub("[redacted]", v)[:120] or None


_pct = _number(0, 100)
_short = _text(64)

PAYLOAD_FIELDS: dict[str, dict[str, Callable[[Any], Any]]] = {
    "session.started": {
        "cwd_name": _basename(128),
        "model": _short,
        "source": _choice("startup", "resume", "compact"),
    },
    "session.ended": {"reason": _short},
    "turn.started": {},
    "turn.ended": {},
    "status": {
        "context_pct": _pct,
        "context_window": _integer(0, 100_000_000),
        "cost_usd": _number(0, 1_000_000),
        "model": _short,
        "rate_5h_pct": _pct,
        "rate_7d_pct": _pct,
        "permission_mode": _text(32),
    },
    "tool": {"tool_name": _short},
    "subagent.started": {"agent_type": _short},
    "subagent.stopped": {"agent_type": _short},
    "task.created": {"task_id": _text(128), "subject": _subject},
    "task.completed": {"task_id": _text(128), "subject": _subject},
    "needs_input": {"kind": _text(32), "tool_name": _short},
    "compact": {"phase": _choice("pre", "post")},
}
EVENT_TYPES = frozenset(PAYLOAD_FIELDS)

_SESSION_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


@dataclass
class CleanEvent:
    type: str
    ts: datetime
    session_id: str
    machine: str | None
    harness: str | None
    agent_id: str | None
    parent_agent_id: str | None
    payload: dict[str, Any] = field(default_factory=dict)


def _parse_ts(v: Any, now: datetime) -> datetime | None:
    if v is None:
        return now
    if not isinstance(v, str) or len(v) > 64:
        return None
    try:
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return min(now + TS_CLAMP, max(now - TS_CLAMP, dt))


def clean_event(raw: Any, now: datetime) -> CleanEvent | str:
    """The allow-listed event, or a rejection reason. Never raises."""
    if not isinstance(raw, dict):
        return "event must be an object"
    etype = raw.get("type")
    if not isinstance(etype, str) or etype not in EVENT_TYPES:
        return "unknown type"
    sid = raw.get("session_id")
    if not isinstance(sid, str) or not _SESSION_ID.match(sid):
        return "session_id must be 1-128 of [A-Za-z0-9._:-]"
    ts = _parse_ts(raw.get("ts"), now)
    if ts is None:
        return "ts must be an ISO 8601 timestamp"
    payload_in = raw.get("payload")
    payload: dict[str, Any] = {}
    if isinstance(payload_in, dict):
        for name, sanitise in PAYLOAD_FIELDS[etype].items():
            if name in payload_in:
                value = sanitise(payload_in[name])
                if value is not None:
                    payload[name] = value
    return CleanEvent(
        type=etype,
        ts=ts,
        session_id=sid,
        machine=_text(64)(raw.get("machine")),
        harness=_text(32)(raw.get("harness")),
        agent_id=_text(128)(raw.get("agent_id")),
        parent_agent_id=_text(128)(raw.get("parent_agent_id")),
        payload=payload,
    )


# --- State machine (contract section 3) -------------------------------------


def _set_state(s: FleetSession, state: str, ts: datetime) -> None:
    """Move to `state` unless a newer event already set it, or it has ended."""
    if ts < aware(s.state_at) or s.state == "ended":
        return
    s.state = state
    s.state_at = ts
    if state != "needs_you":
        s.needs_kind = None
        s.needs_tool = None


def apply_event(s: FleetSession, ev: CleanEvent) -> None:
    p = ev.payload
    if ev.ts > aware(s.last_event_at):
        s.last_event_at = ev.ts
    if ev.machine:
        s.machine = ev.machine
    if ev.harness:
        s.harness = ev.harness

    t = ev.type
    if t == "session.started":
        s.cwd_name = p.get("cwd_name", s.cwd_name)
        s.model = p.get("model", s.model)
        if ev.ts >= aware(s.state_at):
            # The one event that can revive an ended session (a resume). A new
            # process has no subagents running yet.
            s.state, s.state_at = "idle", ev.ts
            s.needs_kind = s.needs_tool = None
            s.subagents_open = 0
    elif t == "session.ended":
        _set_state(s, "ended", ev.ts)
    elif t == "turn.started":
        _set_state(s, "working", ev.ts)
    elif t == "turn.ended":
        _set_state(s, "idle", ev.ts)
    elif t == "tool":
        if "tool_name" in p:
            s.last_tool = p["tool_name"]
        _set_state(s, "working", ev.ts)
    elif t in ("subagent.started", "subagent.stopped"):
        delta = 1 if t == "subagent.started" else -1
        s.subagents_open = max(0, (s.subagents_open or 0) + delta)
        # needs_you clears only on the next turn.* or tool event.
        if s.state != "needs_you":
            _set_state(s, "working", ev.ts)
    elif t == "task.created":
        if "task_id" in p:
            tasks = [x for x in (s.open_tasks or []) if x.get("task_id") != p["task_id"]]
            tasks.append({"task_id": p["task_id"], "subject": p.get("subject")})
            s.open_tasks = tasks[-MAX_OPEN_TASKS:]
    elif t == "task.completed":
        if "task_id" in p:
            s.open_tasks = [x for x in (s.open_tasks or []) if x.get("task_id") != p["task_id"]]
    elif t == "needs_input":
        _set_state(s, "needs_you", ev.ts)
        if s.state == "needs_you" and aware(s.state_at) == ev.ts:
            s.needs_kind = p.get("kind")
            s.needs_tool = p.get("tool_name")
    elif t == "status":
        for name in ("model", "context_pct", "cost_usd", "rate_5h_pct", "permission_mode"):
            if name in p:
                setattr(s, name, p[name])
    # "compact" only refreshes last_event_at.


def ingest(db: Session, account_id: uuid.UUID, events: list[CleanEvent]) -> list[uuid.UUID]:
    """Apply a batch for one account in one transaction; returns touched session row ids.

    The account comes from the caller's token. Nothing in an event can change it.
    """
    for attempt in range(2):
        try:
            touched: dict[str, FleetSession] = {}
            for ev in events:
                s = touched.get(ev.session_id)
                if s is None:
                    s = db.execute(
                        select(FleetSession).where(
                            FleetSession.account_id == account_id,
                            FleetSession.session_id == ev.session_id,
                        )
                    ).scalar_one_or_none()
                if s is None:
                    s = FleetSession(
                        account_id=account_id,
                        session_id=ev.session_id,
                        state="idle",
                        state_at=ev.ts,
                        started_at=ev.ts,
                        last_event_at=ev.ts,
                        subagents_open=0,
                        open_tasks=[],
                    )
                    db.add(s)
                touched[ev.session_id] = s
                apply_event(s, ev)
                db.add(
                    FleetEvent(
                        account_id=account_id,
                        session_id=ev.session_id,
                        type=ev.type,
                        ts=ev.ts,
                        machine=ev.machine,
                        harness=ev.harness,
                        agent_id=ev.agent_id,
                        parent_agent_id=ev.parent_agent_id,
                        payload=ev.payload,
                    )
                )
            db.commit()
            return [s.id for s in touched.values()]
        except IntegrityError:
            # Two requests created the same session at once; the other one
            # won, so the retry finds its row.
            db.rollback()
            if attempt:
                raise
    return []


def prune_events(db: Session, now: datetime | None = None) -> int:
    cutoff = (now or now_utc()) - EVENT_RETENTION
    stmt = delete(FleetEvent).where(FleetEvent.received_at < cutoff)
    n = db.execute(stmt.execution_options(synchronize_session=False)).rowcount
    db.commit()
    return int(n or 0)


# --- Read side (contract section 4) -----------------------------------------


def display_state(s: FleetSession, now: datetime) -> str:
    if s.state != "ended" and now - aware(s.last_event_at) > STALE_AFTER:
        return "stale"
    return s.state


def _iso(dt: datetime | None) -> str | None:
    return None if dt is None else aware(dt).isoformat().replace("+00:00", "Z")


def card(s: FleetSession, acc: Account, now: datetime) -> dict[str, Any]:
    state = display_state(s, now)
    return {
        "id": str(s.id),
        "handle": acc.handle,
        "display_name": acc.display_name,
        "session_id": s.session_id,
        "machine": s.machine,
        "harness": s.harness,
        "cwd_name": s.cwd_name,
        "model": s.model,
        "state": state,
        "stored_state": s.state,
        "waiting_since": _iso(s.state_at) if s.state == "needs_you" else None,
        "needs_kind": s.needs_kind if s.state == "needs_you" else None,
        "needs_tool": s.needs_tool if s.state == "needs_you" else None,
        "context_pct": s.context_pct,
        "cost_usd": s.cost_usd,
        "rate_5h_pct": s.rate_5h_pct,
        "permission_mode": s.permission_mode,
        "last_tool": s.last_tool,
        "subagents_open": s.subagents_open or 0,
        "open_tasks": list(s.open_tasks or []),
        "started_at": _iso(s.started_at),
        "last_event_at": _iso(s.last_event_at),
    }


def board(db: Session, now: datetime, include_ended: bool) -> list[dict[str, Any]]:
    rows = db.execute(
        select(FleetSession, Account)
        .join(Account, Account.id == FleetSession.account_id)
        .where(
            Account.archived_at.is_(None),
            FleetSession.last_event_at >= now - max(BOARD_WINDOW, ENDED_VISIBLE_FOR),
        )
        .order_by(FleetSession.last_event_at.desc())
    ).all()
    out = []
    for s, acc in rows:
        if s.state == "ended":
            if not include_ended or now - aware(s.last_event_at) > ENDED_VISIBLE_FOR:
                continue
        elif now - aware(s.last_event_at) > BOARD_WINDOW:
            continue
        out.append(card(s, acc, now))
    return out


def needs_you(db: Session, now: datetime) -> list[dict[str, Any]]:
    rows = db.execute(
        select(FleetSession, Account)
        .join(Account, Account.id == FleetSession.account_id)
        .where(Account.archived_at.is_(None), FleetSession.state == "needs_you")
        .order_by(FleetSession.state_at.asc())
    ).all()
    return [card(s, acc, now) for s, acc in rows if display_state(s, now) == "needs_you"]


def cards_for(db: Session, ids: list[uuid.UUID], now: datetime) -> list[dict[str, Any]]:
    if not ids:
        return []
    rows = db.execute(
        select(FleetSession, Account)
        .join(Account, Account.id == FleetSession.account_id)
        .where(FleetSession.id.in_(ids))
    ).all()
    return [card(s, acc, now) for s, acc in rows]


def dm_slugs(db: Session, viewer_id: uuid.UUID) -> dict[str, str]:
    """handle -> slug of the two-person DM channel the viewer shares with that account."""
    mine = select(ChannelMembership.channel_id).where(ChannelMembership.account_id == viewer_id)
    rows = db.execute(
        select(Channel.id, Channel.slug, Account.id, Account.handle)
        .join(ChannelMembership, ChannelMembership.channel_id == Channel.id)
        .join(Account, Account.id == ChannelMembership.account_id)
        .where(Channel.kind == "dm", Channel.archived_at.is_(None), Channel.id.in_(mine))
    ).all()
    members: dict[uuid.UUID, list[tuple[uuid.UUID, str]]] = {}
    slugs: dict[uuid.UUID, str] = {}
    for cid, slug, aid, handle in rows:
        members.setdefault(cid, []).append((aid, handle))
        slugs[cid] = slug
    out: dict[str, str] = {}
    for cid, mem in members.items():
        others = [h for aid, h in mem if aid != viewer_id]
        if len(mem) == 2 and len(others) == 1:
            out.setdefault(others[0], slugs[cid])
    return out


# --- Rate limit (contract section 2) ----------------------------------------


class RateLimiter:
    """Sliding one-second window per token. In-process, like the hub; it runs
    on the event loop only, so it needs no lock."""

    def __init__(self, per_second: int = RATE_LIMIT_PER_SECOND) -> None:
        self.per_second = per_second
        self._hits: dict[object, deque[float]] = {}

    def allow(self, key: object, t: float) -> bool:
        q = self._hits.setdefault(key, deque())
        while q and t - q[0] >= 1.0:
            q.popleft()
        if len(q) >= self.per_second:
            return False
        q.append(t)
        if len(self._hits) > 10_000:
            for k in [k for k, v in self._hits.items() if not v or t - v[-1] >= 1.0]:
                del self._hits[k]
        return True
