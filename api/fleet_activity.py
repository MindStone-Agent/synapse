"""Fleet activity layer (synapse#31 scope change, Clint 2026-11-03): what each
agent and subagent is running and saying, on top of the status board.

- tool.started / tool.finished upsert a FleetCall (either order: hooks race).
- message stores the agent's own reply (never the human's prompt).
- subagent.started / subagent.stopped keep the FleetSubagent tree.

Access: activity is read only by the humans in SYNAPSE_FLEET_VIEWERS (falls
back to SYNAPSE_ADMIN_HANDLES). Live frames carry summaries; the full input
and output come only from GET /v1/fleet/calls/{id}, and every such read is
written to audit_log. Ingest is off unless SYNAPSE_FLEET_ACTIVITY is set, and
even then only over TLS or from loopback (see routes/fleet.py).
"""

from __future__ import annotations

import threading
import uuid
from collections import deque
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, delete, or_, select, text, true
from sqlalchemy.orm import Session

from api.config import get_settings
from api.fleet import TRUNCATED, CleanEvent, aware, iso, now_utc
from api.models import AuditLog, FleetCall, FleetMessage, FleetSession, FleetSubagent

SUMMARY_CHARS = 240
FLEET_ACTIVITY_HUB_KEY = uuid.uuid5(uuid.NAMESPACE_URL, "synapse:fleet:activity")


def retention() -> timedelta:
    return timedelta(hours=get_settings().fleet_activity_hours)


def viewer_handles() -> set[str]:
    s = get_settings()
    named = {h.strip().lower() for h in s.fleet_viewers.split(",") if h.strip()}
    return named or s.admin_handle_set()


def can_view(account: Any) -> bool:
    return account.kind == "human" and account.handle.lower() in viewer_handles()


def _head(text: str | None) -> str | None:
    if not text:
        return None
    return text if len(text) <= SUMMARY_CHARS else text[:SUMMARY_CHARS] + "…"


def _truncated(flag: Any, text: str | None) -> bool:
    return bool(flag) or bool(text and TRUNCATED in text)


def _first_line(text: str | None, limit: int = 120) -> str | None:
    """A summary's view of a failure: its first line ("Exit code 1"). The rest
    is output, and output is only shown through the audited expand."""
    if not text:
        return None
    line = text.split("\n", 1)[0]
    return line if len(line) <= limit else line[:limit] + "…"


PREVIEW_KEYS = ("input_preview", "output_preview", "error", "text", "description")


BUDGET_EXCEEDED = "activity budget exceeded for this agent this hour"


def raw_preview_bytes(raw: Any) -> int:
    """The preview text an event carries, as received: what redaction will
    have to read, so the budget bounds that work, not just storage."""
    p = raw.get("payload") if isinstance(raw, dict) else None
    if not isinstance(p, dict):
        return 0
    return sum(len(v) for k in PREVIEW_KEYS if isinstance(v := p.get(k), str))


class Budget:
    """Preview bytes per account per rolling hour (SYNAPSE_FLEET_ACTIVITY_MB_PER_HOUR),
    counted as received, before redaction, so it also caps the redaction work
    one agent can cause. In-process, like the rate limiter. Called from the
    threadpool, so it locks, and it keeps a running total per account rather
    than summing the window on every event."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._spent: dict[object, tuple[deque[tuple[float, int]], list[int]]] = {}

    def charge(self, account_id: object, size: int, t: float) -> bool:
        if size <= 0:
            return True
        cap = get_settings().fleet_activity_mb_per_hour * 1024 * 1024
        with self._lock:
            q, total = self._spent.setdefault(account_id, (deque(), [0]))
            while q and t - q[0][0] >= 3600:
                total[0] -= q.popleft()[1]
            if total[0] + size > cap:
                return False
            q.append((t, size))
            total[0] += size
            return True


budget = Budget()


# --- Ingest -------------------------------------------------------------------


def record(db: Session, account_id: uuid.UUID, s: FleetSession, ev: CleanEvent) -> list[Any]:
    """Store what this event adds to the activity layer. Returns the rows to
    publish. Runs inside ingest's transaction and lock."""
    p, t = ev.payload, ev.type
    if s.state == "ended" and ev.ts > aware(s.state_at):
        return []  # after the session ended: nothing more to show for it
    if t in ("tool.started", "tool.finished") and p.get("tool_use_id"):
        rows: list[Any] = [_call(db, account_id, ev)]
        sub = _revive(db, account_id, ev)
        return rows + ([sub] if sub is not None else [])
    if t == "message" and p.get("message_id") and p.get("text"):
        row = _message(db, account_id, ev)
        return [row] if row is not None else []
    if t in ("subagent.started", "subagent.stopped") and ev.agent_id:
        sub = _subagent(db, account_id, ev, started=t == "subagent.started")
        if t == "subagent.stopped":
            return [*_close_unfinished(db, account_id, ev.session_id, ev.agent_id, ev.ts), sub]
        return [sub]
    if t == "turn.ended":
        closed = _close_unfinished(db, account_id, ev.session_id, None, ev.ts)
    elif t == "session.ended":
        closed = _close_unfinished(db, account_id, ev.session_id, "*", ev.ts)
    else:
        closed = []
    if t == "turn.ended" and s.state == "idle" and aware(s.state_at) == ev.ts:
        # The status count reset on this turn's end (Hearth's call on #31);
        # mark the tree's still-running subagents stopped to match.
        running = db.execute(
            select(FleetSubagent).where(
                FleetSubagent.account_id == account_id,
                FleetSubagent.session_id == ev.session_id,
                FleetSubagent.running.is_(True),
            )
        ).scalars().all()
        for sub in running:
            sub.running, sub.stopped_at = False, ev.ts
            sub.stopped_by_turn = True
        return closed + list(running)
    return closed


NOT_FINISHED = "not finished (denied, blocked or interrupted)"


def _close_unfinished(db: Session, account_id: uuid.UUID, session_id: str,
                      agent_id: str | None, at: datetime) -> list[FleetCall]:
    """A call denied at the permission prompt or blocked by a hook fires
    PreToolUse and never PostToolUse (Plumb, Claude Code 2.1.317), so its row
    would show running for ever. The main agent's calls close at the turn's
    end; a subagent's at its own subagent.stopped, since its work can outlive
    the parent's turn (round 5). Only calls started before that point. A
    real finish arriving later still wins (_call)."""
    if agent_id is None:
        # the main agent's, and any caller that isn't a subagent still
        # running (one whose stop was lost, or an id with no subagent row):
        # those would otherwise stay open for ever (round 6). Runs before
        # the turn's end marks the running ones stopped.
        # running, or marked stopped by an earlier turn's end (background
        # work that can outlive the parent's turn): those close at their own
        # stop, or at the session's end if that stop is lost (final pass).
        running = select(FleetSubagent.agent_id).where(
            FleetSubagent.account_id == account_id,
            FleetSubagent.session_id == session_id,
            or_(FleetSubagent.running.is_(True), FleetSubagent.stopped_by_turn.is_(True)),
        )
        who = or_(FleetCall.agent_id.is_(None), FleetCall.agent_id.not_in(running))
    elif agent_id == "*":  # the session ended: everything still open
        who = true()
    else:
        who = FleetCall.agent_id == agent_id
    open_calls = db.execute(
        select(FleetCall).where(
            FleetCall.account_id == account_id,
            FleetCall.session_id == session_id,
            who,
            FleetCall.finished_at.is_(None),
            FleetCall.started_at.is_not(None),
            FleetCall.started_at <= at,
        )
    ).scalars().all()
    for c in open_calls:
        c.finished_at, c.ok, c.error = at, False, NOT_FINISHED
    if open_calls:
        db.flush()
    return list(open_calls)


# `at` on the three activity tables is when the row was first seen: it only
# ever moves back (a late start), never forward, so retention counts from the
# first event and a reporter can't keep a row alive past it by re-sending
# (round-2 security review).


def _get(db, model, account_id, session_id, **key):  # type: ignore[no-untyped-def]
    q = select(model).where(model.account_id == account_id, model.session_id == session_id)
    for k, v in key.items():
        q = q.where(getattr(model, k) == v)
    return db.execute(q).scalar_one_or_none()


def _call(db: Session, account_id: uuid.UUID, ev: CleanEvent) -> FleetCall:
    p = ev.payload
    row = _get(db, FleetCall, account_id, ev.session_id, tool_use_id=p["tool_use_id"])
    if row is None:
        row = FleetCall(account_id=account_id, session_id=ev.session_id,
                        tool_use_id=p["tool_use_id"], at=ev.ts)
        db.add(row)
    row.agent_id = row.agent_id or ev.agent_id
    row.tool_name = p.get("tool_name") or row.tool_name
    if p.get("input_preview") and not row.input_preview:
        row.input_preview = p["input_preview"]
        row.input_truncated = _truncated(p.get("input_truncated"), row.input_preview)
    if ev.type == "tool.started":
        row.started_at = ev.ts
        row.at = min(aware(row.at), ev.ts)
    else:
        # A repeated finish only fills in what it carries; it never wipes.
        # A real finish after the turn-end backstop replaces its placeholder.
        if row.error == NOT_FINISHED:
            row.error, row.ok = None, None
        row.finished_at = ev.ts
        if "ok" in p:
            row.ok = p["ok"]
        elif row.ok is None:
            row.ok = "error" not in p
        if "error" in p:
            row.error = p["error"]
        if "duration_ms" in p:
            row.duration_ms = p["duration_ms"]
        if p.get("output_preview"):
            row.output_preview = p["output_preview"]
            row.output_truncated = _truncated(p.get("output_truncated"), row.output_preview)
    db.flush()
    return row


def _revive(db: Session, account_id: uuid.UUID, ev: CleanEvent) -> FleetSubagent | None:
    """A call from a subagent the turn's end marked stopped (background work
    that outlived the turn) shows it's still running."""
    if not ev.agent_id:
        return None
    sub = _get(db, FleetSubagent, account_id, ev.session_id, agent_id=ev.agent_id)
    if sub is None or sub.running or not sub.stopped_by_turn:
        return None
    sub.running, sub.stopped_by_turn, sub.stopped_at = True, False, None
    db.flush()
    return sub


def _message(db: Session, account_id: uuid.UUID, ev: CleanEvent) -> FleetMessage | None:
    p = ev.payload
    if _get(db, FleetMessage, account_id, ev.session_id, message_id=p["message_id"]):
        return None  # the reporter re-sent a reply it had already sent
    row = FleetMessage(account_id=account_id, session_id=ev.session_id,
                       message_id=p["message_id"], agent_id=ev.agent_id, text=p["text"],
                       truncated=_truncated(p.get("truncated"), p["text"]), at=ev.ts)
    db.add(row)
    db.flush()
    return row


def _subagent(db: Session, account_id: uuid.UUID, ev: CleanEvent, started: bool) -> FleetSubagent:
    p = ev.payload
    row = _get(db, FleetSubagent, account_id, ev.session_id, agent_id=ev.agent_id)
    if row is None:
        row = FleetSubagent(account_id=account_id, session_id=ev.session_id,
                            agent_id=ev.agent_id, running=started, at=ev.ts)
        db.add(row)
    row.agent_type = p.get("agent_type") or row.agent_type
    row.description = p.get("description") or row.description
    row.parent_agent_id = row.parent_agent_id or ev.parent_agent_id
    row.parent_tool_use_id = row.parent_tool_use_id or p.get("parent_tool_use_id")
    if started:
        row.started_at = ev.ts
        # A stop that overtook this start already ended it.
        row.running = row.stopped_at is None or aware(row.stopped_at) < ev.ts
    else:
        row.stopped_at = ev.ts
        row.running = False
        row.stopped_by_turn = False
    row.at = min(aware(row.at), ev.ts)
    db.flush()
    return row


# --- Summaries and frames -----------------------------------------------------


def call_summary(c: FleetCall) -> dict[str, Any]:
    status = "running" if c.finished_at is None else ("ok" if c.ok else "error")
    return {
        "id": str(c.id),
        "session_id": c.session_id,
        "tool_use_id": c.tool_use_id,
        "agent_id": c.agent_id,
        "tool_name": c.tool_name,
        "input_head": _head(c.input_preview),
        "has_output": bool(c.output_preview or c.error),
        "status": status,
        "error_line": _first_line(c.error),
        "duration_ms": c.duration_ms,
        "started_at": iso(c.started_at),
        "finished_at": iso(c.finished_at),
        "at": iso(c.at),
    }


def call_full(c: FleetCall) -> dict[str, Any]:
    return {
        **call_summary(c),
        "input": c.input_preview,
        "input_truncated": c.input_truncated,
        "output": c.output_preview,
        "output_truncated": c.output_truncated,
        "error": c.error,
    }


def message_summary(m: FleetMessage) -> dict[str, Any]:
    return {
        "id": str(m.id),
        "session_id": m.session_id,
        "agent_id": m.agent_id,
        "text_head": _head(m.text),
        "long": len(m.text) > SUMMARY_CHARS,
        "at": iso(m.at),
    }


def subagent_summary(sa: FleetSubagent) -> dict[str, Any]:
    return {
        "agent_id": sa.agent_id,
        "session_id": sa.session_id,
        "agent_type": sa.agent_type,
        "description": sa.description,
        "parent_agent_id": sa.parent_agent_id,
        "parent_tool_use_id": sa.parent_tool_use_id,
        "running": sa.running,
        "started_at": iso(sa.started_at),
        "stopped_at": iso(sa.stopped_at),
    }


def frames(rows: list[Any]) -> list[dict[str, Any]]:
    """Socket frames for the rows an ingest touched: summaries only, never the
    full input or output. The handle is filled in by the route."""
    seen: dict[tuple[str, str], dict[str, Any]] = {}
    for r in rows:
        if isinstance(r, FleetCall):
            seen[("call", str(r.id))] = {"type": "fleet.call", "call": call_summary(r)}
        elif isinstance(r, FleetMessage):
            seen[("msg", str(r.id))] = {"type": "fleet.message", "message": message_summary(r)}
        elif isinstance(r, FleetSubagent):
            seen[("sub", str(r.id))] = {"type": "fleet.subagent", "subagent": subagent_summary(r)}
    return list(seen.values())


# --- Read side ----------------------------------------------------------------


def session_row(db: Session, row_id: uuid.UUID) -> FleetSession | None:
    return db.get(FleetSession, row_id)


def encode_cursor(item: dict[str, Any]) -> str:
    return f"{item['at']}|{item['id']}"


def decode_cursor(v: str) -> tuple[datetime, uuid.UUID]:
    at, _, rid = v.partition("|")
    return aware(datetime.fromisoformat(at.replace("Z", "+00:00"))), uuid.UUID(rid)


def timeline(
    db: Session,
    s: FleetSession,
    agent_id: str | None,
    before: tuple[datetime, uuid.UUID] | None,
    limit: int,
) -> dict[str, Any]:
    """Calls and replies for one session, newest first, merged by (at, id).

    The cursor is the last item's (at, id), so rows sharing a timestamp (the
    ±5 min clamp gives a whole backlog the same one) are never skipped."""
    cutoff = now_utc() - retention()

    def scoped(model):  # type: ignore[no-untyped-def]
        q = select(model).where(
            model.account_id == s.account_id, model.session_id == s.session_id, model.at >= cutoff
        )
        if agent_id == "main":
            q = q.where(model.agent_id.is_(None))
        elif agent_id:
            q = q.where(model.agent_id == agent_id)
        if before is not None:
            at, rid = before
            q = q.where(or_(model.at < at, and_(model.at == at, model.id < rid)))
        return q.order_by(model.at.desc(), model.id.desc()).limit(limit)

    calls = db.execute(scoped(FleetCall)).scalars().all()
    msgs = db.execute(scoped(FleetMessage)).scalars().all()
    rows = [(aware(c.at), c.id, {"kind": "call", **call_summary(c)}) for c in calls]
    rows += [(aware(m.at), m.id, {"kind": "message", **message_summary(m)}) for m in msgs]
    rows.sort(key=lambda r: (r[0], r[1]), reverse=True)
    items = [r[2] for r in rows[:limit]]
    nxt = encode_cursor(items[-1]) if len(rows) > limit or len(items) == limit else None
    return {"items": items, "next_before": nxt}


def subagents(db: Session, s: FleetSession) -> list[dict[str, Any]]:
    rows = db.execute(
        select(FleetSubagent)
        .where(
            FleetSubagent.account_id == s.account_id,
            FleetSubagent.session_id == s.session_id,
            FleetSubagent.at >= now_utc() - retention(),
        )
        .order_by(FleetSubagent.running.desc(), FleetSubagent.at.desc())
        .limit(100)
    ).scalars().all()
    return [subagent_summary(r) for r in rows]


def audit_expand(db: Session, actor_id: uuid.UUID, kind: str, row: FleetCall | FleetMessage,
                 via: str, **extra: Any) -> None:
    """One audit row per expand. It names whose data was read (the owning
    account and its FleetSession row, since session ids are the reporter's
    and can repeat across accounts) and keeps that after the 72 h prune.
    `via` is what the client said ("click", or "follow" for follow mode
    keeping the newest call open), so it's recorded as client-reported."""
    s = db.execute(
        select(FleetSession.id).where(FleetSession.account_id == row.account_id,
                                      FleetSession.session_id == row.session_id)
    ).scalar_one_or_none()
    meta = {"owner_account_id": str(row.account_id), "session_id": row.session_id,
            "session_row_id": str(s) if s else None, "via_client_reported": via, **extra}
    db.add(AuditLog(actor_account_id=actor_id, action=f"fleet.{kind}.expand",
                    target_type=f"fleet_{kind}", target_id=row.id, audit_metadata=meta))
    db.commit()


def prune(db: Session, now: datetime | None = None) -> int:
    cutoff = (now or now_utc()) - retention()
    n = 0
    for model in (FleetCall, FleetMessage, FleetSubagent):
        n += int(
            db.execute(
                delete(model).where(model.at < cutoff).execution_options(synchronize_session=False)
            ).rowcount
            or 0
        )
    db.commit()
    if n and db.get_bind().dialect.name == "sqlite":
        # Give the space back (needs auto_vacuum=INCREMENTAL, set once at
        # deploy; a no-op otherwise). Postgres reclaims space itself.
        db.execute(text("PRAGMA incremental_vacuum"))
        db.commit()
    return n
