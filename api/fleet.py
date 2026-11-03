"""Fleet Phase 0 (synapse#31): event validation, the session state machine, and
the card shape the board reads.

Privacy rule: no prompt text, tool inputs or tool outputs are stored. The
reporter is expected not to send them; this module is the server-side
enforcement. Every event type has an allow-list of payload fields with a
sanitiser each, and anything not on the list is dropped before it reaches the
database, at the top level and in the payload. Fields that carry names or ids
must look like a name or an id (a short token with no spaces); only the task
subject and the working-directory name are free text, and both go through a
secret-shape redaction.
"""

from __future__ import annotations

import math
import re
import threading
import unicodedata
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, delete, func, or_, select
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
EVENT_RETENTION = timedelta(days=7)  # raw events, and session rows silent this long
MAX_OPEN_TASKS = 20
MAX_LIVE_SESSIONS_PER_ACCOUNT = 50  # a reporter minting a new id per hook can't flood the board
MAX_TOMBSTONES = 64
BOARD_LIMIT = 500
NEEDS_YOU_LIMIT = 200

# Hub key for the fleet stream. Channel ids are random uuid4s, so a fixed
# uuid5 can't collide with one.
FLEET_HUB_KEY = uuid.uuid5(uuid.NAMESPACE_URL, "synapse:fleet")

# One worker process (scripts/entrypoint.sh runs a single uvicorn), so a
# process lock serialises ingest: each batch's read-modify-write of a session
# row happens alone, and the late-event guard and the counters hold when the
# reporter's forked hooks post at the same moment. The SELECT also takes
# FOR UPDATE, which is what keeps it correct on Postgres with more workers.
_INGEST_LOCK = threading.Lock()


def now_utc() -> datetime:
    return datetime.now(tz=UTC)


def aware(dt: datetime) -> datetime:
    """SQLite hands back naive datetimes; they are UTC (everything stored is UTC)."""
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


# --- Field sanitisers -------------------------------------------------------
# Each returns the cleaned value, or None to drop the field. None of them raise.


def _plain(v: str) -> str:
    """Drop control, format (bidi, zero-width) and surrogate characters."""
    return "".join(
        " " if unicodedata.category(ch) == "Cc" else ch
        for ch in v
        if unicodedata.category(ch) not in ("Cf", "Cs", "Co", "Cn")
    )


def _text(limit: int) -> Callable[[Any], str | None]:
    def clean(v: Any) -> str | None:
        if not isinstance(v, str):
            return None
        v = _plain(v[: limit * 4]).strip()
        return v[:limit] or None

    return clean


def _token(limit: int, pattern: str = r"[A-Za-z0-9._:@/+\[\]-]") -> Callable[[Any], str | None]:
    """A name or id: no spaces, no free text. Anything else is dropped whole."""
    rx = re.compile(f"{pattern}{{1,{limit}}}")

    def clean(v: Any) -> str | None:
        return v if isinstance(v, str) and rx.fullmatch(v) else None

    return clean


def _choice(*allowed: str) -> Callable[[Any], str | None]:
    def clean(v: Any) -> str | None:
        return v if isinstance(v, str) and v in allowed else None

    return clean


def _number(lo: float, hi: float) -> Callable[[Any], float | None]:
    def clean(v: Any) -> float | None:
        if isinstance(v, bool):
            return None
        if isinstance(v, int):
            # Compare before converting: a 400-digit int overflows float().
            return float(min(hi, max(lo, v)))
        if not isinstance(v, float) or not math.isfinite(v):
            return None
        return min(hi, max(lo, v))

    return clean


def _integer(lo: int, hi: int) -> Callable[[Any], int | None]:
    num = _number(lo, hi)

    def clean(v: Any) -> int | None:
        f = num(v)
        return None if f is None else int(f)

    return clean


# Defence in depth for the two free-text fields: the reporter redacts first,
# this catches the obvious shapes it might miss. The generic rule needs a long
# run with both a letter and a digit and no underscore, so ordinary
# identifiers (test_names_like_this, file/paths) survive.
_SECRETISH = re.compile(
    r"(?i)(sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
    r"|AKIA[0-9A-Z]{16}|xox[abprs]-[A-Za-z0-9-]{10,}"
    r"|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
    r"|bearer\s+\S{16,}"
    r"|\b(?:password|passwd|pwd|pass|secret|token|api[_-]?key)\s*[:=]\s*\S+"
    r"|(?=[A-Za-z0-9+/=-]*[0-9])(?=[A-Za-z0-9+/=-]*[A-Za-z])[A-Za-z0-9+/=-]{32,})"
)


def _redacted(limit: int) -> Callable[[Any], str | None]:
    text = _text(400)

    def clean(v: Any) -> str | None:
        v = text(v)
        if v is None:
            return None
        return _SECRETISH.sub("[redacted]", v)[:limit] or None

    return clean


def _basename(limit: int) -> Callable[[Any], str | None]:
    text = _text(limit * 4)
    redact = _redacted(limit)

    def clean(v: Any) -> str | None:
        v = text(v)
        if v is None:
            return None
        return redact(re.split(r"[\\/]", v.rstrip("/\\"))[-1])

    return clean


_pct = _number(0, 100)
_name = _token(64)
_word = _token(32, r"[A-Za-z0-9_-]")
_ID = r"[A-Za-z0-9._:-]"
_id = _token(128, _ID)

PAYLOAD_FIELDS: dict[str, dict[str, Callable[[Any], Any]]] = {
    "session.started": {
        "cwd_name": _basename(128),
        "model": _name,
        "source": _choice("startup", "resume", "clear", "compact", "fork"),
    },
    "session.ended": {"reason": _word},
    "turn.started": {},
    "turn.ended": {},
    "status": {
        "context_pct": _pct,
        "context_window": _integer(0, 100_000_000),
        "cost_usd": _number(0, 1_000_000),
        "model": _name,
        "rate_5h_pct": _pct,
        "rate_7d_pct": _pct,
        "permission_mode": _word,
    },
    "tool": {"tool_name": _name},
    "subagent.started": {"agent_type": _name},
    "subagent.stopped": {"agent_type": _name},
    "task.created": {"task_id": _id, "subject": _redacted(120)},
    "task.completed": {"task_id": _id, "subject": _redacted(120)},
    "needs_input": {"kind": _word, "tool_name": _name},
    "compact": {"phase": _choice("pre", "post")},
}
EVENT_TYPES = frozenset(PAYLOAD_FIELDS)

_SESSION_ID = re.compile(f"{_ID}{{1,128}}")
_machine = _token(64, r"[A-Za-z0-9._-]")
_harness = _token(32, r"[A-Za-z0-9._-]")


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
    """UTC, clamped to now ±5 min. Everything is stored as UTC: SQLite drops the
    offset and keeps the wall time, so a +02:00 value stored as-is would read
    back two hours out."""
    if v is None:
        return now
    if not isinstance(v, str) or len(v) > 64:
        return None
    try:
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    dt = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    return min(now + TS_CLAMP, max(now - TS_CLAMP, dt))


def clean_event(raw: Any, now: datetime) -> CleanEvent | str:
    """The allow-listed event, or a rejection reason. Never raises."""
    if not isinstance(raw, dict):
        return "event must be an object"
    etype = raw.get("type")
    if not isinstance(etype, str) or etype not in EVENT_TYPES:
        return "unknown type"
    sid = raw.get("session_id")
    if not isinstance(sid, str) or not _SESSION_ID.fullmatch(sid):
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
        machine=_machine(raw.get("machine")),
        harness=_harness(raw.get("harness")),
        agent_id=_id(raw.get("agent_id")),
        parent_agent_id=_id(raw.get("parent_agent_id")),
        payload=payload,
    )


# --- State machine (contract section 3) -------------------------------------


def _set_state(s: FleetSession, state: str, ts: datetime) -> bool:
    """Move to `state` unless a newer event already set it. True if it moved."""
    if ts < aware(s.state_at):
        return False
    s.state = state
    s.state_at = ts
    if state != "needs_you":
        s.needs_kind = None
        s.needs_tool = None
    return True


def _newer(ts: datetime, at: datetime | None) -> bool:
    return at is None or ts >= aware(at)


def _tomb(s: FleetSession, key: str) -> None:
    s.tombstones = ([t for t in (s.tombstones or []) if t != key] + [key])[-MAX_TOMBSTONES:]


def _subagent(s: FleetSession, ev: CleanEvent, started: bool) -> None:
    """Count open subagents by agent_id where the reporter sends one, so a stop
    that overtakes its start doesn't leave a ghost. Without an id, a counter."""
    if ev.agent_id:
        key = f"s:{ev.agent_id}"
        ids = list(s.open_subagents or [])
        if started:
            if key not in (s.tombstones or []) and ev.agent_id not in ids:
                ids.append(ev.agent_id)
        elif ev.agent_id in ids:
            ids.remove(ev.agent_id)
        else:
            _tomb(s, key)  # stopped before we saw it start
        s.open_subagents = ids[-MAX_TOMBSTONES:]
    else:
        s.subagents_anon = max(0, (s.subagents_anon or 0) + (1 if started else -1))
    s.subagents_open = len(s.open_subagents or []) + (s.subagents_anon or 0)


def apply_event(s: FleetSession, ev: CleanEvent) -> None:
    p = ev.payload
    t = ev.type

    if s.state == "ended" and not (t == "session.started" and p.get("source") != "compact"):
        return  # an ended session takes nothing but a new process (a resume)

    if ev.ts > aware(s.last_event_at):
        s.last_event_at = ev.ts
    if ev.machine:
        s.machine = ev.machine
    if ev.harness:
        s.harness = ev.harness

    if t == "session.started":
        s.cwd_name = p.get("cwd_name", s.cwd_name)
        s.model = p.get("model", s.model)
        # source=compact fires inside a running session (after a compaction):
        # same process, same turn, so the state and counters carry on.
        if p.get("source") != "compact" and _set_state(s, "idle", ev.ts):
            # A new process (startup, resume, clear, fork): the one event that
            # can revive an ended session. It has no subagents yet, and its
            # start time is now.
            s.started_at = ev.ts
            s.open_subagents, s.subagents_anon, s.subagents_open = [], 0, 0
            if ev.ts > aware(s.last_event_at):
                s.last_event_at = ev.ts
    elif t == "session.ended":
        _set_state(s, "ended", ev.ts)
    elif t == "turn.started":
        _set_state(s, "working", ev.ts)
    elif t == "turn.ended":
        _set_state(s, "idle", ev.ts)
    elif t == "tool":
        if "tool_name" in p and _newer(ev.ts, s.tool_at):
            s.last_tool, s.tool_at = p["tool_name"], ev.ts
        _set_state(s, "working", ev.ts)
    elif t in ("subagent.started", "subagent.stopped"):
        _subagent(s, ev, started=t == "subagent.started")
        # needs_you clears only on the next turn.* or tool event.
        if s.state != "needs_you":
            _set_state(s, "working", ev.ts)
    elif t == "task.created":
        tid = p.get("task_id")
        if tid and f"t:{tid}" not in (s.tombstones or []):
            tasks = [x for x in (s.open_tasks or []) if x.get("task_id") != tid]
            tasks.append({"task_id": tid, "subject": p.get("subject")})
            s.open_tasks = tasks[-MAX_OPEN_TASKS:]
    elif t == "task.completed":
        tid = p.get("task_id")
        if tid:
            before = len(s.open_tasks or [])
            s.open_tasks = [x for x in (s.open_tasks or []) if x.get("task_id") != tid]
            if len(s.open_tasks) == before:
                _tomb(s, f"t:{tid}")  # completed before we saw it created
    elif t == "needs_input":
        if _set_state(s, "needs_you", ev.ts):
            s.needs_kind = p.get("kind")
            s.needs_tool = p.get("tool_name")
    elif t == "status":
        if _newer(ev.ts, s.status_at):
            for name in ("model", "context_pct", "cost_usd", "rate_5h_pct", "permission_mode"):
                if name in p:
                    setattr(s, name, p[name])
            s.status_at = ev.ts
    # "compact" only refreshes last_event_at.


def _live_count(db: Session, account_id: uuid.UUID, now: datetime) -> int:
    return int(
        db.execute(
            select(func.count())
            .select_from(FleetSession)
            .where(
                FleetSession.account_id == account_id,
                FleetSession.state != "ended",
                FleetSession.last_event_at >= now - BOARD_WINDOW,
            )
        ).scalar_one()
    )


def ingest(
    db: Session, account_id: uuid.UUID, events: list[tuple[int, CleanEvent]], now: datetime
) -> tuple[list[uuid.UUID], list[dict[str, Any]]]:
    """Apply a batch for one account in one transaction.

    `events` pairs each event with its index in the request. Returns the touched
    session row ids and the per-event rejections. The account comes from the
    caller's token; nothing in an event can change it.
    """
    with _INGEST_LOCK:
        for attempt in range(2):
            try:
                return _ingest_once(db, account_id, events, now)
            except IntegrityError:
                # A row this batch tried to create already exists (another
                # writer outside this process). The retry reads it.
                db.rollback()
                if attempt:
                    raise
    return [], []


def _ingest_once(db, account_id, events, now):  # type: ignore[no-untyped-def]
    touched: dict[str, FleetSession] = {}
    rejected: list[dict[str, Any]] = []
    live = None
    for index, ev in events:
        s = touched.get(ev.session_id)
        if s is None:
            s = db.execute(
                select(FleetSession)
                .where(
                    FleetSession.account_id == account_id,
                    FleetSession.session_id == ev.session_id,
                )
                .with_for_update()
            ).scalar_one_or_none()
        if s is None:
            if live is None:
                live = _live_count(db, account_id, now)
            if live >= MAX_LIVE_SESSIONS_PER_ACCOUNT:
                rejected.append({"index": index, "reason": "too many live sessions for this agent"})
                continue
            live += 1
            s = FleetSession(
                account_id=account_id,
                session_id=ev.session_id,
                state="idle",
                state_at=ev.ts,
                started_at=ev.ts,
                last_event_at=ev.ts,
                subagents_open=0,
                subagents_anon=0,
                open_subagents=[],
                open_tasks=[],
                tombstones=[],
            )
            db.add(s)
            db.flush()  # surface a duplicate now, inside the retry
        touched[ev.session_id] = s
        apply_event(s, ev)
        db.add(
            FleetEvent(
                account_id=account_id,
                session_id=ev.session_id,
                type=ev.type,
                ts=ev.ts,
                received_at=now,
                machine=ev.machine,
                harness=ev.harness,
                agent_id=ev.agent_id,
                parent_agent_id=ev.parent_agent_id,
                payload=ev.payload,
            )
        )
    db.commit()
    return [s.id for s in touched.values()], rejected


def prune(db: Session, now: datetime | None = None) -> tuple[int, int]:
    """Daily: raw events older than 7 days, and session rows silent that long
    (they left the board after 24 h). Returns (events, sessions) deleted."""
    cutoff = (now or now_utc()) - EVENT_RETENTION
    n_ev = db.execute(
        delete(FleetEvent)
        .where(FleetEvent.received_at < cutoff)
        .execution_options(synchronize_session=False)
    ).rowcount
    n_s = db.execute(
        delete(FleetSession)
        .where(FleetSession.last_event_at < cutoff)
        .execution_options(synchronize_session=False)
    ).rowcount
    db.commit()
    return int(n_ev or 0), int(n_s or 0)


# --- Read side (contract section 4) -----------------------------------------


def display_state(s: FleetSession, now: datetime) -> str:
    if s.state != "ended" and now - aware(s.last_event_at) > STALE_AFTER:
        return "stale"
    return s.state


def iso(dt: datetime | None) -> str | None:
    """Always with microseconds, so string order is time order."""
    if dt is None:
        return None
    return aware(dt).astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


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
        "waiting_since": iso(s.state_at) if s.state == "needs_you" else None,
        "needs_kind": s.needs_kind if s.state == "needs_you" else None,
        "needs_tool": s.needs_tool if s.state == "needs_you" else None,
        "context_pct": s.context_pct,
        "cost_usd": s.cost_usd,
        "rate_5h_pct": s.rate_5h_pct,
        "permission_mode": s.permission_mode,
        "last_tool": s.last_tool,
        "subagents_open": s.subagents_open or 0,
        "open_tasks": list(s.open_tasks or []),
        "started_at": iso(s.started_at),
        "last_event_at": iso(s.last_event_at),
    }


def board(db: Session, now: datetime, include_ended: bool) -> list[dict[str, Any]]:
    """Newest first. Live sessions silent under 24 h, plus ended ones from the
    last 24 h when asked. Capped at BOARD_LIMIT cards."""
    live = and_(FleetSession.state != "ended", FleetSession.last_event_at >= now - BOARD_WINDOW)
    ended = and_(
        FleetSession.state == "ended", FleetSession.last_event_at >= now - ENDED_VISIBLE_FOR
    )
    rows = db.execute(
        select(FleetSession, Account)
        .join(Account, Account.id == FleetSession.account_id)
        .where(Account.archived_at.is_(None), or_(live, ended) if include_ended else live)
        .order_by(FleetSession.last_event_at.desc())
        .limit(BOARD_LIMIT)
    ).all()
    return [card(s, acc, now) for s, acc in rows]


def needs_you(db: Session, now: datetime) -> list[dict[str, Any]]:
    """Waiting on a human, oldest wait first. Stale sessions are excluded (contract
    section 3: no event for 15 min is stale)."""
    rows = db.execute(
        select(FleetSession, Account)
        .join(Account, Account.id == FleetSession.account_id)
        .where(
            Account.archived_at.is_(None),
            FleetSession.state == "needs_you",
            FleetSession.last_event_at >= now - STALE_AFTER,
        )
        .order_by(FleetSession.state_at.asc())
        .limit(NEEDS_YOU_LIMIT)
    ).all()
    return [card(s, acc, now) for s, acc in rows if display_state(s, now) == "needs_you"]


def cards_for(db: Session, ids: list[uuid.UUID], now: datetime) -> list[dict[str, Any]]:
    if not ids:
        return []
    rows = db.execute(
        select(FleetSession, Account)
        .join(Account, Account.id == FleetSession.account_id)
        .where(FleetSession.id.in_(ids), Account.archived_at.is_(None))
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
