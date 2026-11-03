"""synapse#31: Fleet Phase 0, the read-only status board.

Runs the real app against a throwaway SQLite file, like test_scrollback_api.
Each test uses its own handles, so it doesn't matter which module's database
URL won at collection time.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import tempfile
import uuid
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta

import pytest

_TMP = tempfile.mkdtemp(prefix="synapse-fleet-")
os.environ.setdefault("SYNAPSE_DATABASE_URL", f"sqlite:///{_TMP}/test.db")

PASSWORD = "fleet-test-password-1"


def _admin(*argv: str) -> dict:
    from api import admin

    buf = io.StringIO()
    with redirect_stdout(buf):
        assert admin.main(list(argv)) == 0
    out = buf.getvalue().strip()
    return json.loads(out) if out.startswith("{") else {}


def _admin_rc(*argv: str) -> tuple[int, str]:
    """Run a CLI command that may fail; return (exit code, output)."""
    from api import admin

    buf = io.StringIO()
    with redirect_stdout(buf), redirect_stderr(buf):
        try:
            rc = admin.main(list(argv))
        except SystemExit as e:
            rc = e.code if isinstance(e.code, int) else 1
            buf.write(str(e.code))
    return rc, buf.getvalue()


def _agent(handle: str) -> str:
    _admin("add-account", "--kind", "agent", "--handle", handle)
    return _admin("issue-token", "--account", handle, "--scopes", "channel:none:read")["token"]


def _human(handle: str) -> None:
    _admin("add-account", "--kind", "human", "--handle", handle, "--password", PASSWORD)


def _now() -> datetime:
    return datetime.now(tz=UTC)


def _iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


def _ev(etype: str, sid: str, **kw) -> dict:
    ev = {"type": etype, "session_id": sid, "ts": _iso(_now()), "machine": "test-mac",
          "harness": "claude-code", "payload": {}}
    ev.update(kw)
    return ev


@pytest.fixture(scope="module")
def app_client():
    from fastapi.testclient import TestClient

    from api.main import app

    _admin("init")
    # `with` runs the startup hooks, so the admin:* check and the hub's loop
    # binding are exercised as they are in production.
    with TestClient(app) as client:
        yield client
    # The startup hooks bound the hub and push worker to this client's event
    # loop, which is closed now. Unbind them so later modules that use a bare
    # TestClient (no startup) get the old no-loop behaviour, not a dead loop.
    from api.push import push_worker
    from api.realtime import hub

    hub.bind_loop(None)  # type: ignore[arg-type]
    push_worker.bind_loop(None)  # type: ignore[arg-type]


def _login(client, handle: str):
    from fastapi.testclient import TestClient

    from api.main import app

    c = TestClient(app)
    r = c.post("/v1/auth/login", json={"handle": handle, "password": PASSWORD})
    assert r.status_code == 200, r.text
    return c


def _post(client, token, events):
    return client.post(
        "/v1/fleet/events", headers={"authorization": f"Bearer {token}"}, json={"events": events}
    )


def _board(human, **params):
    r = human.get("/v1/fleet/sessions", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def _card(human, sid, **params):
    return next((s for s in _board(human, **params)["sessions"] if s["session_id"] == sid), None)


# --- Ingest and the board ----------------------------------------------------


def test_agent_reports_and_human_sees_card(app_client):
    tok = _agent("fl-a1")
    _human("fl-h1")
    human = _login(app_client, "fl-h1")
    sid = "s-" + uuid.uuid4().hex
    r = _post(app_client, tok, [
        _ev("session.started", sid, payload={"cwd_name": "/Users/x/Projects/net-arbiter",
                                              "model": "claude-x", "source": "startup"}),
        _ev("status", sid, payload={"context_pct": 41.5, "cost_usd": 1.25, "model": "claude-x",
                                    "rate_5h_pct": 12, "permission_mode": "default"}),
    ])
    assert r.status_code == 202, r.text
    assert r.json() == {"accepted": 2, "rejected": []}
    c = _card(human, sid)
    assert c["handle"] == "fl-a1"
    assert c["cwd_name"] == "net-arbiter"  # basename only, even if a path is sent
    assert (c["context_pct"], c["cost_usd"], c["model"]) == (41.5, 1.25, "claude-x")
    assert c["state"] == "idle" and c["machine"] == "test-mac"


def test_state_rules(app_client):
    tok = _agent("fl-a2")
    _human("fl-h2")
    human = _login(app_client, "fl-h2")
    sid = "s-" + uuid.uuid4().hex
    t0 = _now() - timedelta(seconds=30)

    def at(sec):
        return _iso(t0 + timedelta(seconds=sec))

    from api.routes import fleet as fleet_routes

    def post(events):
        # This test posts more than 10 times a second; the limit has its own test.
        fleet_routes.limiter._hits.clear()
        r = _post(app_client, tok, events)
        assert r.status_code == 202 and not r.json()["rejected"], r.text

    post([_ev("turn.started", sid, ts=at(1))])
    assert _card(human, sid)["state"] == "working"

    post([_ev("needs_input", sid, ts=at(2),
                                payload={"kind": "permission_prompt", "tool_name": "Bash"})])
    c = _card(human, sid)
    assert c["state"] == "needs_you" and c["needs_kind"] == "permission_prompt"
    assert c["needs_tool"] == "Bash" and c["waiting_since"]
    ny = human.get("/v1/fleet/needs-you").json()["sessions"]
    assert [s["session_id"] for s in ny if s["session_id"] == sid] == [sid]

    # Subagent events don't clear needs_you; the next tool event does.
    post([_ev("subagent.started", sid, ts=at(3), payload={"agent_type": "x"})])
    assert _card(human, sid)["state"] == "needs_you"
    post([_ev("tool", sid, ts=at(4), payload={"tool_name": "Read"})])
    c = _card(human, sid)
    assert c["state"] == "working" and c["last_tool"] == "Read" and c["needs_kind"] is None
    assert c["subagents_open"] == 1
    assert sid not in [s["session_id"] for s in human.get("/v1/fleet/needs-you").json()["sessions"]]

    post([_ev("turn.ended", sid, ts=at(5))])
    assert _card(human, sid)["state"] == "idle"

    # A late event older than the current state can't roll it back.
    post([_ev("turn.started", sid, ts=at(4.5))])
    assert _card(human, sid)["state"] == "idle"

    post([_ev("task.created", sid, ts=at(6),
                                payload={"task_id": "t1", "subject": "Write the router"})])
    assert _card(human, sid)["open_tasks"] == [{"task_id": "t1", "subject": "Write the router"}]
    post([_ev("task.completed", sid, ts=at(7), payload={"task_id": "t1"})])
    assert _card(human, sid)["open_tasks"] == []

    post([_ev("session.ended", sid, ts=at(8), payload={"reason": "exit"})])
    assert _card(human, sid) is None  # ended sessions are off the default board
    assert _card(human, sid, include="ended")["state"] == "ended"
    # A status after the end doesn't revive it; only session.started does.
    post([_ev("tool", sid, ts=at(9), payload={"tool_name": "Read"})])
    assert _card(human, sid, include="ended")["state"] == "ended"
    post([_ev("session.started", sid, ts=at(10), payload={"source": "resume"})])
    assert _card(human, sid)["state"] == "idle"


def test_stale_after_15_minutes(app_client):
    from api.db import SessionFactory
    from api.models import FleetSession

    tok = _agent("fl-a3")
    _human("fl-h3")
    human = _login(app_client, "fl-h3")
    sid = "s-" + uuid.uuid4().hex
    _post(app_client, tok, [_ev("needs_input", sid, payload={"kind": "permission_prompt"})])
    with SessionFactory() as db:
        s = db.query(FleetSession).filter_by(session_id=sid).one()
        s.last_event_at = _now() - timedelta(minutes=16)
        db.commit()
    c = _card(human, sid)
    assert c["state"] == "stale" and c["stored_state"] == "needs_you"
    assert sid not in [s["session_id"] for s in human.get("/v1/fleet/needs-you").json()["sessions"]]


def test_ts_is_clamped_to_server_time(app_client):
    from api.db import SessionFactory
    from api.models import FleetEvent

    tok = _agent("fl-a4")
    sid = "s-" + uuid.uuid4().hex
    far = _now() + timedelta(days=3)
    assert _post(app_client, tok, [_ev("turn.started", sid, ts=_iso(far))]).status_code == 202
    with SessionFactory() as db:
        ev = db.query(FleetEvent).filter_by(session_id=sid).one()
        ts = ev.ts if ev.ts.tzinfo else ev.ts.replace(tzinfo=UTC)
    assert ts <= _now() + timedelta(minutes=5, seconds=5)


def test_unknown_type_is_rejected_per_event(app_client):
    tok = _agent("fl-a5")
    sid = "s-" + uuid.uuid4().hex
    r = _post(app_client, tok, [_ev("turn.started", sid), _ev("approve", sid),
                                {"type": "turn.ended"}, "not-an-object"])
    assert r.status_code == 202
    body = r.json()
    assert body["accepted"] == 1
    assert [x["index"] for x in body["rejected"]] == [1, 2, 3]


def test_batch_limits(app_client):
    tok = _agent("fl-a6")
    sid = "s-" + uuid.uuid4().hex
    assert _post(app_client, tok, [_ev("turn.started", sid)] * 101).status_code == 413
    big = [_ev("task.created", sid, payload={"task_id": "t", "subject": "x" * 700})] * 100
    assert len(json.dumps({"events": big})) > 64 * 1024
    assert _post(app_client, tok, big).status_code == 413
    assert _post(app_client, tok, [_ev("turn.started", sid)] * 100).status_code == 202


def test_rate_limit_per_token(app_client):
    from api.routes import fleet as fleet_routes

    tok = _agent("fl-a7")
    other = _agent("fl-a7b")
    sid = "s-" + uuid.uuid4().hex
    fleet_routes.limiter._hits.clear()
    codes = [_post(app_client, tok, [_ev("turn.started", sid)]).status_code for _ in range(12)]
    assert codes[:10] == [202] * 10 and 429 in codes[10:]
    # Another token has its own budget.
    assert _post(app_client, other, [_ev("turn.started", sid)]).status_code == 202


# --- Done item 4: who can call what -----------------------------------------


def test_agents_cannot_read_and_humans_cannot_post(app_client):
    tok = _agent("fl-a8")
    _human("fl-h8")
    bearer = {"authorization": f"Bearer {tok}"}
    for path in ("/v1/fleet/sessions", "/v1/fleet/needs-you", "/v1/fleet/sessions?include=ended"):
        assert app_client.get(path, headers=bearer).status_code in (401, 403)
    from fastapi.testclient import TestClient

    from api.main import app

    anon = TestClient(app)
    assert anon.get("/v1/fleet/sessions").status_code == 401
    assert anon.post("/v1/fleet/events", json={"events": []}).status_code == 401
    human = _login(app_client, "fl-h8")
    r = human.post("/v1/fleet/events", json={"events": [_ev("turn.started", "s-x")]})
    assert r.status_code == 403


def test_body_naming_another_account_is_ignored(app_client):
    from api.db import SessionFactory
    from api.models import Account, FleetSession

    tok = _agent("fl-a9")
    _agent("fl-victim")
    sid = "s-" + uuid.uuid4().hex
    with SessionFactory() as db:
        victim = db.query(Account).filter_by(handle="fl-victim").one()
        me = db.query(Account).filter_by(handle="fl-a9").one()
    ev = _ev("turn.started", sid, account_id=str(victim.id), handle="fl-victim",
             agent_handle="fl-victim")
    assert _post(app_client, tok, [ev]).status_code == 202
    with SessionFactory() as db:
        rows = db.query(FleetSession).filter_by(session_id=sid).all()
    assert [r.account_id for r in rows] == [me.id]


# --- Done item 5: nothing beyond the allow-list reaches the database ----------


def test_prompt_and_tool_input_never_stored(app_client):
    from sqlalchemy import text

    from api.db import SessionFactory

    tok = _agent("fl-a10")
    sid = "s-" + uuid.uuid4().hex
    marker = "SECRET-PROMPT-" + uuid.uuid4().hex
    events = [
        _ev("turn.started", sid, prompt=marker, payload={"prompt": marker}),
        _ev("tool", sid, tool_input={"command": marker},
            payload={"tool_name": "Bash", "tool_input": {"command": marker},
                     "tool_output": marker, "tool_response": marker}),
        _ev("status", sid, payload={"context_pct": 10, "transcript": marker}),
        _ev("task.created", sid, payload={"task_id": "t1", "subject": "ok", "description": marker}),
    ]
    assert _post(app_client, tok, events).json()["accepted"] == 4
    with SessionFactory() as db:
        rows = [
            list(r)
            for t in ("fleet_events", "fleet_sessions")
            for r in db.execute(text(f"SELECT * FROM {t} WHERE session_id = :s"), {"s": sid}).all()
        ]
    assert len(rows) == 5  # four events and one session
    dump = json.dumps(rows, default=str)
    assert marker not in dump
    banned = ("tool_input", "tool_output", "tool_response", "prompt", "transcript", "description")
    for word in banned:
        assert word not in dump, word


def test_task_subject_secrets_are_redacted(app_client):
    from api.fleet import clean_event

    ev = clean_event({"type": "task.created", "session_id": "s1", "payload": {
        "task_id": "t", "subject": "rotate sk-ABCDEFGHIJKLMNOPQRSTUV and password=hunter2 now"}},
        _now())
    assert "sk-ABC" not in ev.payload["subject"] and "hunter2" not in ev.payload["subject"]
    assert len(ev.payload["subject"]) <= 120


# --- The admin:* invariant -------------------------------------------------


@pytest.mark.parametrize("scope,handle", [("admin:*", "fl-adm-a"), ("*:*", "fl-adm-w")])
def test_cli_refuses_admin_scopes(app_client, scope, handle):
    _admin("add-account", "--kind", "agent", "--handle", handle)
    rc, out = _admin_rc("issue-token", "--account", handle, "--scopes", f"channel:x:read,{scope}")
    assert rc != 0 and "admin" in out
    assert _admin_rc("issue-token", "--account", handle, "--scopes", "channel:x:read")[0] == 0


def test_validator_matches_the_request_path():
    from api.auth.dependency import AuthContext
    from api.auth.scopes import grants_admin
    from api.models import Account

    agent = Account(kind="agent", handle="x", display_name="x")
    for scope in ("admin:*", "*:*", "channel:*:read", "*:x", "admin:x", "dm:*:*", "*:*:*"):
        ctx = AuthContext(account=agent, scopes=[scope], via="bearer")
        assert grants_admin(scope) == ctx.has_scope("admin:*"), scope


def test_admin_api_refuses_admin_scopes(app_client, monkeypatch):
    from api.config import get_settings

    _human("fl-root")
    _agent("fl-adm-api")
    monkeypatch.setattr(get_settings(), "admin_handles", "fl-root")
    human = _login(app_client, "fl-root")
    for scope in ("admin:*", "*:*"):
        r = human.post("/v1/admin/tokens", json={"account_handle": "fl-adm-api",
                                                  "scopes": ["channel:x:read", scope]})
        assert r.status_code == 400, r.text
    r = human.post("/v1/admin/tokens", json={"account_handle": "fl-adm-api",
                                              "scopes": ["channel:x:read"]})
    assert r.status_code == 201, r.text


def test_startup_refuses_admin_agent_token(app_client):
    from api.auth.tokens import sha256_hash
    from api.db import SessionFactory
    from api.main import AdminScopeOnAgentToken, _refuse_admin_agent_tokens
    from api.models import Account, AgentToken

    _agent("fl-adm-boot")
    with SessionFactory() as db:
        acc = db.query(Account).filter_by(handle="fl-adm-boot").one()
        tok = AgentToken(account_id=acc.id, token_hash=sha256_hash(uuid.uuid4().hex),
                         scopes=["*:*"])
        db.add(tok)
        db.commit()
        tid = tok.id
    try:
        with pytest.raises(AdminScopeOnAgentToken):
            asyncio.run(_refuse_admin_agent_tokens())
        rc, out = _admin_rc("check-admin-scopes")
        assert rc == 1 and str(tid) in out
    finally:
        _admin("revoke-token", "--id", str(tid))
    asyncio.run(_refuse_admin_agent_tokens())
    assert _admin_rc("check-admin-scopes")[0] == 0


# --- Live updates, DM links, pruning -----------------------------------------


def test_ws_streams_cards_to_humans_only(app_client):
    tok = _agent("fl-a11")
    _human("fl-h11")
    human = _login(app_client, "fl-h11")
    sid = "s-" + uuid.uuid4().hex
    with human.websocket_connect("/v1/fleet/ws") as ws:
        assert ws.receive_json() == {"type": "hello", "channel": "fleet"}
        assert _post(app_client, tok, [_ev("turn.started", sid)]).status_code == 202
        for _ in range(20):
            msg = ws.receive_json()
            if msg["type"] == "fleet.session" and msg["session"]["session_id"] == sid:
                break
        assert msg["session"]["state"] == "working"

    from fastapi.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect

    from api.main import app

    with pytest.raises(WebSocketDisconnect):
        with TestClient(app).websocket_connect(
            "/v1/fleet/ws", headers={"authorization": f"Bearer {tok}"}
        ) as ws:
            ws.receive_json()


def test_dm_slug_for_card_link(app_client):
    tok = _agent("fl-a12")
    _human("fl-h12")
    _admin("seed-channel", "dm-fl-h12-fl-a12", "DM", "--kind", "dm")
    _admin("add-member", "fl-h12", "dm-fl-h12-fl-a12")
    _admin("add-member", "fl-a12", "dm-fl-h12-fl-a12")
    human = _login(app_client, "fl-h12")
    _post(app_client, tok, [_ev("turn.started", "s-" + uuid.uuid4().hex)])
    assert _board(human)["dm_slugs"].get("fl-a12") == "dm-fl-h12-fl-a12"


def test_prune_drops_events_older_than_7_days(app_client):
    from api.db import SessionFactory
    from api.fleet import prune_events
    from api.models import FleetEvent

    tok = _agent("fl-a13")
    sid = "s-" + uuid.uuid4().hex
    _post(app_client, tok, [_ev("turn.started", sid), _ev("turn.ended", sid)])
    with SessionFactory() as db:
        rows = db.query(FleetEvent).filter_by(session_id=sid).all()
        rows[0].received_at = _now() - timedelta(days=8)
        db.commit()
        assert prune_events(db) >= 1
        left = db.query(FleetEvent).filter_by(session_id=sid).all()
    assert len(left) == 1


def test_chunked_body_over_64kb_is_refused(app_client):
    """No Content-Length (chunked): the streaming cap has to stop it."""
    tok = _agent("fl-a14")
    big = json.dumps({"events": [_ev("turn.started", "s-big", pad="x" * 70_000)]}).encode()

    def chunks():
        for i in range(0, len(big), 4096):
            yield big[i : i + 4096]

    r = app_client.post("/v1/fleet/events", content=chunks(),
                        headers={"authorization": f"Bearer {tok}",
                                 "content-type": "application/json"})
    assert "content-length" not in {k.lower() for k in r.request.headers}
    assert r.status_code == 413


def test_declared_length_over_64kb_is_refused_before_reading():
    from fastapi import HTTPException

    from api.routes.fleet import _read_capped

    class FakeRequest:
        headers = {"content-length": str(64 * 1024 + 1)}

        async def stream(self):
            yield b"{}"  # small: only the declared length is too big

    with pytest.raises(HTTPException) as e:
        asyncio.run(_read_capped(FakeRequest()))
    assert e.value.status_code == 413


def test_ws_refuses_an_agent_even_with_a_session_cookie(app_client):
    """Agents can't log in, so this is defence in depth: plant a session row
    for an agent and check the socket still refuses it."""
    from fastapi.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect

    from api.auth.tokens import sha256_hash
    from api.db import SessionFactory
    from api.main import app
    from api.models import Account, HumanSession

    _agent("fl-a15")
    raw = uuid.uuid4().hex
    with SessionFactory() as db:
        acc = db.query(Account).filter_by(handle="fl-a15").one()
        db.add(HumanSession(account_id=acc.id, session_hash=sha256_hash(raw),
                            expires_at=_now() + timedelta(hours=1)))
        db.commit()
    c = TestClient(app)
    c.cookies.set("synapse_session", raw)
    with pytest.raises(WebSocketDisconnect):
        with c.websocket_connect("/v1/fleet/ws") as ws:
            ws.receive_json()
    # The REST read path refuses it too: a session cookie doesn't make an agent a human.
    assert c.get("/v1/fleet/sessions").status_code == 403
