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
RATE_BURST = 100  # per-token bucket: a burst of parallel subagents fits
RATE_REFILL_PER_SECOND = 20
TS_CLAMP = timedelta(minutes=5)
STALE_AFTER = timedelta(minutes=15)
# A session waiting at a prompt sends nothing while it waits, so needs_you
# gets longer before it counts as stale (Hearth's call on #31): it stays in
# Needs you, and only a wait this long with no event moves it to stale.
NEEDS_YOU_STALE_AFTER = timedelta(hours=4)
ENDED_VISIBLE_FOR = timedelta(hours=24)
BOARD_WINDOW = timedelta(hours=24)  # non-ended sessions silent longer than this leave the board
EVENT_RETENTION = timedelta(days=7)  # raw events, and session rows silent this long
MAX_OPEN_TASKS = 20
MAX_LIVE_SESSIONS_PER_ACCOUNT = 50  # a reporter minting a new id per hook can't flood the board
MAX_TOMBSTONES = 64
BOARD_LIMIT = 500
NEEDS_YOU_LIMIT = 200
CARDS_PER_ACCOUNT = 50  # no one agent can fill the board or Needs you

# Hub key for the fleet stream. Channel ids are random uuid4s, so a fixed
# uuid5 can't collide with one.
FLEET_HUB_KEY = uuid.uuid5(uuid.NAMESPACE_URL, "synapse:fleet")

# One worker process (scripts/entrypoint.sh runs a single uvicorn), so a
# process lock serialises ingest: each batch's read-modify-write of a session
# row happens alone, and the late-event guard and the counters hold when the
# reporter's forked hooks post at the same moment. The SELECT also takes
# FOR UPDATE on a batch's existing rows, in sorted order, for Postgres with
# more workers. That doesn't cover two batches creating the same new rows in
# opposite orders, or the live count; more than one worker needs more work.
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


# Defence in depth for free text (task subjects, cwd names, and the activity
# previews): the reporter redacts first, this catches the obvious shapes it
# might miss. The generic rule needs a 32-character run of letters and digits
# (base64 or hex, no - / _), with both, so kebab-case names, paths, UUIDs and
# test_names_like_this survive. "pass:" needs an 8-character value, so "make
# tests pass: fix" survives too. Every pattern is linear (bounded repeats, a
# left guard where a rule could restart inside a long run), because redaction
# runs over the whole value before it's cut, up to the 64 KB body cap.
_SECRETISH = re.compile(
    r"(?i)(sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
    r"|AKIA[0-9A-Z]{16}|xox[abprs]-[A-Za-z0-9-]{10,}"
    r"|(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{8,4096}\.[A-Za-z0-9_-]{8,4096}\.[A-Za-z0-9_-]{8,4096}"
    r"|sk_(?:live|test)_[A-Za-z0-9]{8,}|\b[a-z][a-z0-9+.-]{0,15}://[^\s:/@]{1,256}:[^\s@]{1,256}@"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"
    r"|\bauthorization\s*:\s*\S+(?:[ \t]+\S+)?"
    r"|bearer\s+\S{16,}"
    r"|\b(?:password|passwd|pwd|secret|token|api[_-]?key)\s*=\s*\S+"
    r"|\b(?:password|passwd|pwd|pass|secret|token|api[_-]?key)\s*:\s*\S{8,}"
    r"|\b(?-i:[A-Z0-9_]{0,64}(?:SECRET|TOKEN|KEY|PASS)[A-Z0-9_]{0,64})\s*=\s*\S+)"
)
_LONG_RUN = re.compile(r"[A-Za-z0-9+=]{32,}")
_HAS_DIGIT = re.compile(r"[0-9]")
_HAS_ALPHA = re.compile(r"[A-Za-z]")


def redact(v: str) -> str:
    v = _SECRETISH.sub("[redacted]", v)
    return _LONG_RUN.sub(
        lambda m: "[redacted]" if _HAS_DIGIT.search(m[0]) and _HAS_ALPHA.search(m[0]) else m[0],
        v,
    )


def _cut(v: str, limit: int) -> str:
    """Cut to `limit`, dropping a word the cut would split: the fragment of a
    secret too long to have matched whole must not survive."""
    if len(v) <= limit:
        return v
    head = v[:limit]
    if not v[limit].isspace():
        head = re.sub(r"\S+$", "", head)
    return head.rstrip()


SHORT_TEXT_RAW_FACTOR = 4


def _redacted(limit: int) -> Callable[[Any], str | None]:
    """Short free text (task subjects, cwd names, subagent descriptions): the
    full preview redaction plus the rules above, over the whole value (bounded
    by the body cap), then the cut. One redactor for every free-text field, so
    none is weaker than the previews (round-2 review: descriptions leaked 18
    of the 32 fixture secrets through the short rules alone)."""

    def clean(v: Any) -> str | None:
        from api.fleet_redact import redact_preview

        if not isinstance(v, str) or len(v) > SHORT_TEXT_RAW_FACTOR * limit:
            # Far over its cap: dropped whole, unread, so a 64 KB "subject"
            # costs no redaction (round-3 security review: these fields
            # aren't rate-charged like previews) and no half secret is kept.
            return None
        # Redact while the line breaks are still there (some rules are
        # line-based: a YAML Secret's data block, .netrc), then flatten.
        v = _plain(redact_preview(_plain_keep_lines(v))).strip()
        return _cut(redact(v), limit) or None

    return clean


TRUNCATED = "\n… [truncated] …\n"


def _plain_keep_lines(v: str) -> str:
    """Like _plain, but keeps newlines and tabs: previews are multi-line.
    CRLF and lone CR become a newline, not a space, so line-anchored rules
    still see the line's end."""
    v = v.replace("\r\n", "\n").replace("\r", "\n")
    return "".join(
        ch if ch in "\n\t" or unicodedata.category(ch) != "Cc" else " "
        for ch in v
        if unicodedata.category(ch) not in ("Cf", "Cs", "Co", "Cn")
    )


def _preview(limit: int) -> Callable[[Any], str | None]:
    """Activity text (a command, tool output, a failure, a reply): redacted with
    the reporter's own pass (api/fleet_redact.py), then cut to `limit` as head
    and tail with a marker. Redaction runs over the whole value before the cut,
    so a cut can't leave half a secret behind; the 64 KB body cap bounds it."""

    def clean(v: Any) -> str | None:
        from api.fleet_redact import redact_preview

        if not isinstance(v, str) or not v:
            return None
        v = redact_preview(_plain_keep_lines(v))
        if len(v) > limit:
            keep = limit - len(TRUNCATED)
            v = v[: keep * 3 // 4] + TRUNCATED + v[-(keep - keep * 3 // 4):]
        return v or None

    return clean


def _flag(v: Any) -> bool | None:
    return v if isinstance(v, bool) else None


PREVIEW_FIELDS = frozenset({"input_preview", "output_preview", "text", "error", "description"})
ACTIVITY_TYPES = frozenset({"tool.started", "tool.finished", "message"})


def _basename(limit: int) -> Callable[[Any], str | None]:
    redact_cut = _redacted(limit)

    def clean(v: Any) -> str | None:
        if not isinstance(v, str):
            return None
        return redact_cut(re.split(r"[\\/]", _plain(v).strip().rstrip("/\\"))[-1])

    return clean


_pct = _number(0, 100)
# Tool, model and agent-type names. 128, not 64: MCP tool names run past 70
# (mcp__plugin_<plugin>_<server>__<tool>), and a name over the limit is dropped whole.
_name = _token(128)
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
    # Activity layer (#31 scope change). Previews are free text, redacted here
    # and by the reporter; they never go into fleet_events.
    "tool.started": {
        "tool_use_id": _id,
        "tool_name": _name,
        "input_preview": _preview(4096),
        "input_truncated": _flag,
    },
    "tool.finished": {
        "tool_use_id": _id,
        "tool_name": _name,
        "ok": _flag,
        # PostToolUseFailure carries the failure's output here, so it's a
        # preview like output_preview, not a one-line message.
        "error": _preview(16384),
        "duration_ms": _integer(0, 86_400_000),
        "input_preview": _preview(4096),
        "input_truncated": _flag,
        "output_preview": _preview(16384),
        "output_truncated": _flag,
    },
    "message": {"message_id": _id, "text": _preview(8192), "truncated": _flag},
    "subagent.started": {
        "agent_type": _name,
        "description": _redacted(240),
        # The Agent tool call that launched it, so the tree can nest it there.
        "parent_tool_use_id": _id,
    },
    "subagent.stopped": {"agent_type": _name},
    "task.created": {"task_id": _id, "subject": _redacted(120)},
    "task.completed": {"task_id": _id, "subject": _redacted(120)},
    "needs_input": {"kind": _word, "tool_name": _name},
    "compact": {"phase": _choice("pre", "post")},
}
EVENT_TYPES = frozenset(PAYLOAD_FIELDS)
# needs_input kinds that mean "waiting at the prompt", not "a person is needed".
IDLE_KINDS = frozenset({"idle_prompt"})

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
        # astimezone overflows at the ends of the date range (year 1 at +14:00).
        dt = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    except (ValueError, OverflowError):
        return None
    return min(now + TS_CLAMP, max(now - TS_CLAMP, dt))


# Free-text fields that only the activity layer carries. With activity refused
# they're never sanitised (or stored); see clean_event.
ACTIVITY_ONLY_FIELDS = frozenset({"description"})


def clean_event(raw: Any, now: datetime, activity_refused: str | None = None) -> CleanEvent | str:
    """The allow-listed event, or a rejection reason. Never raises.

    With `activity_refused` set (the switch is off, or the request didn't come
    over TLS), activity events are rejected with that reason before any of
    their text is looked at, and activity-only fields are dropped unread."""
    if not isinstance(raw, dict):
        return "event must be an object"
    etype = raw.get("type")
    if not isinstance(etype, str) or etype not in EVENT_TYPES:
        return "unknown type"
    if activity_refused is not None and etype in ACTIVITY_TYPES:
        return activity_refused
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
            if activity_refused is not None and name in ACTIVITY_ONLY_FIELDS:
                continue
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
            if key in (s.tombstones or []):
                # The late start of a stop we already saw: skip it, and spend
                # the tombstone so a later reuse of the id (a resume) counts.
                s.tombstones = [x for x in s.tombstones if x != key]
            elif ev.agent_id not in ids:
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
        if "model" in p and _newer(ev.ts, s.status_at):
            # A late start can't undo a newer /model, and a status older than
            # this start can't undo it either.
            s.model, s.status_at = p["model"], ev.ts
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
        if _set_state(s, "idle", ev.ts) and s.subagents_open:
            # Self-healing (Hearth's call on #31): a subagent.stopped lost to a
            # 429 or a crash leaves a count that a turn's end clears.
            s.open_subagents, s.subagents_anon, s.subagents_open = [], 0, 0
    elif t in ("tool", "tool.started", "tool.finished"):
        if "tool_name" in p and _newer(ev.ts, s.tool_at):
            s.last_tool, s.tool_at = p["tool_name"], ev.ts
        # PreToolUse and the permission prompt's Notification are separate
        # async hooks, so a tool.started can be stamped at or after the
        # needs_input it precedes. Only a finish clears needs_you (Hearth, #31).
        if not (t == "tool.started" and s.state == "needs_you"):
            _set_state(s, "working", ev.ts)
    elif t in ("subagent.started", "subagent.stopped"):
        _subagent(s, ev, started=t == "subagent.started")
        # needs_you clears only on the next turn.* or tool event.
        if s.state != "needs_you":
            _set_state(s, "working", ev.ts)
    elif t == "task.created":
        tid = p.get("task_id")
        if tid:
            tasks = [x for x in (s.open_tasks or []) if x.get("task_id") != tid]
            tasks.append({"task_id": tid, "subject": p.get("subject")})
            s.open_tasks = tasks[-MAX_OPEN_TASKS:]
    elif t == "task.completed":
        # Completing an id we don't have open is a no-op (Hearth's call on #31).
        tid = p.get("task_id")
        if tid:
            s.open_tasks = [x for x in (s.open_tasks or []) if x.get("task_id") != tid]
    elif t == "needs_input":
        if p.get("kind") in IDLE_KINDS:
            # Claude Code's idle_prompt fires after ~60 s waiting at the
            # prompt: an always-on agent's normal idle, not a person needed
            # (Hearth, from Clint's first look at the board). A real prompt
            # already pending stays.
            if s.state != "needs_you":
                _set_state(s, "idle", ev.ts)
        elif _set_state(s, "needs_you", ev.ts):
            s.needs_kind = p.get("kind")
            s.needs_tool = p.get("tool_name")
    elif t == "status":
        if _newer(ev.ts, s.status_at):
            for name in ("model", "context_pct", "cost_usd", "rate_5h_pct", "permission_mode"):
                if name in p:
                    setattr(s, name, p[name])
            s.status_at = ev.ts
    # "compact" and "message" only refresh last_event_at.


def _live_clause(now: datetime):  # type: ignore[no-untyped-def]
    """A session holds a slot while it's not ended and not stale. Crashed or
    killed sessions free theirs once they go stale."""
    return and_(
        FleetSession.state != "ended",
        or_(
            and_(FleetSession.state == "needs_you",
                 FleetSession.last_event_at >= now - NEEDS_YOU_STALE_AFTER),
            and_(FleetSession.state != "needs_you",
                 FleetSession.last_event_at >= now - STALE_AFTER),
        ),
    )


def _is_live(s: FleetSession, now: datetime) -> bool:
    return s.state != "ended" and now - aware(s.last_event_at) <= stale_after(s.state)


def _revives(s: FleetSession, ev: CleanEvent) -> bool:
    """Would this event make a not-live row live? An ended row comes back only
    on a new process's session.started; a stale one on anything but its end."""
    if s.state == "ended":
        return ev.type == "session.started" and ev.payload.get("source") != "compact"
    return ev.type != "session.ended"


def _live_count(db: Session, account_id: uuid.UUID, now: datetime) -> int:
    return int(
        db.execute(
            select(func.count())
            .select_from(FleetSession)
            .where(FleetSession.account_id == account_id, _live_clause(now))
        ).scalar_one()
    )


def ingest(
    db: Session, account_id: uuid.UUID, events: list[tuple[int, CleanEvent]], now: datetime
) -> tuple[list[uuid.UUID], list[dict[str, Any]], list[dict[str, Any]]]:
    """Apply a batch for one account in one transaction.

    `events` pairs each event with its index in the request. Returns the touched
    session row ids, the per-event rejections, and the activity frames to
    publish (summaries only). The account comes from the caller's token;
    nothing in an event can change it.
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
    return [], [], []


TOO_MANY = "too many live sessions for this agent"


def _ingest_once(db, account_id, events, now):  # type: ignore[no-untyped-def]
    from api import fleet_activity

    rejected: list[dict[str, Any]] = []
    recorded: list[Any] = []
    # Lock every row this batch touches up front, in one sorted query, so two
    # batches can't take the same rows in opposite orders (a Postgres deadlock
    # once there's more than one worker).
    sids = sorted({ev.session_id for _, ev in events})
    rows: dict[str, FleetSession] = {
        s.session_id: s
        for s in db.execute(
            select(FleetSession)
            .where(FleetSession.account_id == account_id, FleetSession.session_id.in_(sids))
            .order_by(FleetSession.session_id)
            .with_for_update()
        ).scalars()
    }
    touched: dict[str, FleetSession] = {}
    live = _live_count(db, account_id, now)
    cap = MAX_LIVE_SESSIONS_PER_ACCOUNT
    for index, ev in events:
        s = rows.get(ev.session_id)
        if s is not None:
            was = _is_live(s, now)
            if not was and _revives(s, ev) and live >= cap:
                # Ended or stale, and this event would bring it back: it has to
                # fit under the cap, the same as a new session.
                rejected.append({"index": index, "reason": TOO_MANY})
                continue
            touched[ev.session_id] = s
            apply_event(s, ev)
            # Count the change, not the state: a no-op on a row that was never
            # live must not lower the count.
            live += int(_is_live(s, now)) - int(was)
            recorded.extend(fleet_activity.record(db, account_id, s, ev))
        else:
            if live >= cap:
                rejected.append({"index": index, "reason": TOO_MANY})
                continue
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
            rows[ev.session_id] = touched[ev.session_id] = s
            apply_event(s, ev)
            live += 1 if _is_live(s, now) else 0
            recorded.extend(fleet_activity.record(db, account_id, s, ev))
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
                # The raw log keeps ids and flags; previews live only in the
                # 72 h activity tables.
                payload={k: v for k, v in ev.payload.items() if k not in PREVIEW_FIELDS},
            )
        )
    db.commit()
    return [s.id for s in touched.values()], rejected, fleet_activity.frames(recorded)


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


def stale_after(state: str) -> timedelta:
    return NEEDS_YOU_STALE_AFTER if state == "needs_you" else STALE_AFTER


def display_state(s: FleetSession, now: datetime) -> str:
    if s.state != "ended" and now - aware(s.last_event_at) > stale_after(s.state):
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
    return _capped_cards(
        db, now, or_(live, ended) if include_ended else live,
        FleetSession.last_event_at.desc(), BOARD_LIMIT,
    )


def _capped_cards(db, now, where, order, limit):  # type: ignore[no-untyped-def]
    """At most CARDS_PER_ACCOUNT rows per agent (a window rank), then `limit` overall."""
    ranked = (
        select(
            FleetSession.id.label("sid"),
            func.row_number()
            .over(partition_by=FleetSession.account_id, order_by=order)
            .label("rank"),
        )
        .join(Account, Account.id == FleetSession.account_id)
        .where(Account.archived_at.is_(None), where)
        .subquery()
    )
    rows = db.execute(
        select(FleetSession, Account)
        .join(Account, Account.id == FleetSession.account_id)
        .join(ranked, ranked.c.sid == FleetSession.id)
        .where(ranked.c.rank <= CARDS_PER_ACCOUNT)
        .order_by(order)
        .limit(limit)
    ).all()
    return [card(s, acc, now) for s, acc in rows]


def needs_you(db: Session, now: datetime) -> list[dict[str, Any]]:
    """Waiting on a human, oldest wait first. A wait with no event for 4 hours
    counts as stale and leaves the list (NEEDS_YOU_STALE_AFTER)."""
    where = and_(
        FleetSession.state == "needs_you",
        FleetSession.last_event_at >= now - NEEDS_YOU_STALE_AFTER,
    )
    cards = _capped_cards(db, now, where, FleetSession.state_at.asc(), NEEDS_YOU_LIMIT)
    return [c for c in cards if c["state"] == "needs_you"]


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
    """Token bucket per token (Hearth's call on #31): a burst of 100 events,
    refilled at 20 a second; a request costs one per event (#34). In-process,
    like the hub; it runs on the event loop only, so it needs no lock.

    `check` returns 0 when the request may go ahead, or the seconds until
    `cost` tokens are free (for Retry-After)."""

    def __init__(self, burst: int = RATE_BURST, refill: float = RATE_REFILL_PER_SECOND) -> None:
        self.burst = burst
        self.refill = refill
        self._buckets: dict[object, tuple[float, float]] = {}  # key -> (tokens, at)

    def check(self, key: object, t: float, cost: float = 1.0) -> float:
        """Spend `cost` tokens (one per event, so a 100-event batch costs what
        it does to ingest), or return the seconds until that many are free."""
        tokens, at = self._buckets.get(key, (float(self.burst), t))
        tokens = min(float(self.burst), tokens + (t - at) * self.refill)
        cost = min(cost, float(self.burst))
        if tokens < cost:
            self._buckets[key] = (tokens, t)
            return (cost - tokens) / self.refill
        self._buckets[key] = (tokens - cost, t)
        if len(self._buckets) > 10_000:
            # A full bucket is the same as no entry; drop those.
            full = [k for k, (n, a) in self._buckets.items()
                    if n + (t - a) * self.refill >= self.burst]
            for k in full:
                del self._buckets[k]
        return 0.0
