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

import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import delete, select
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


# --- Ingest -------------------------------------------------------------------


def record(db: Session, account_id: uuid.UUID, s: FleetSession, ev: CleanEvent) -> list[Any]:
    """Store what this event adds to the activity layer. Returns the rows to
    publish. Runs inside ingest's transaction and lock."""
    p, t = ev.payload, ev.type
    if t in ("tool.started", "tool.finished") and p.get("tool_use_id"):
        return [_call(db, account_id, ev)]
    if t == "message" and p.get("message_id") and p.get("text"):
        row = _message(db, account_id, ev)
        return [row] if row is not None else []
    if t in ("subagent.started", "subagent.stopped") and ev.agent_id:
        return [_subagent(db, account_id, ev, started=t == "subagent.started")]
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
            sub.running, sub.stopped_at, sub.at = False, ev.ts, ev.ts
        return list(running)
    return []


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
        row.finished_at = ev.ts
        row.ok = p.get("ok", row.ok if row.ok is not None else p.get("error") is None)
        row.error = p.get("error")
        row.duration_ms = p.get("duration_ms")
        if p.get("output_preview"):
            row.output_preview = p["output_preview"]
            row.output_truncated = _truncated(p.get("output_truncated"), row.output_preview)
        if row.started_at is None:
            row.at = ev.ts  # the start may still arrive; it will move `at` back
    db.flush()
    return row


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
    if started:
        row.started_at = ev.ts
        # A stop that overtook this start already ended it.
        row.running = row.stopped_at is None or aware(row.stopped_at) < ev.ts
    else:
        row.stopped_at = ev.ts
        row.running = False
    row.at = max(aware(row.at), ev.ts)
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
        "has_output": bool(c.output_preview),
        "status": status,
        "error": _head(c.error),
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


def timeline(
    db: Session, s: FleetSession, agent_id: str | None, before: datetime | None, limit: int
) -> dict[str, Any]:
    """Calls and replies for one session, newest first, merged by time."""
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
            q = q.where(model.at < before)
        return q.order_by(model.at.desc()).limit(limit)

    calls = db.execute(scoped(FleetCall)).scalars().all()
    msgs = db.execute(scoped(FleetMessage)).scalars().all()
    items = [{"kind": "call", **call_summary(c)} for c in calls]
    items += [{"kind": "message", **message_summary(m)} for m in msgs]
    items.sort(key=lambda x: x["at"] or "", reverse=True)
    items = items[:limit]
    return {"items": items, "next_before": items[-1]["at"] if len(items) == limit else None}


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


def audit_expand(db: Session, actor_id: uuid.UUID, kind: str, target_id: uuid.UUID,
                 meta: dict[str, Any]) -> None:
    db.add(AuditLog(actor_account_id=actor_id, action=f"fleet.{kind}.expand",
                    target_type=f"fleet_{kind}", target_id=target_id, audit_metadata=meta))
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
    return n
