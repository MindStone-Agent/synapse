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
import threading
import uuid
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta, timezone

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
        fleet_routes.limiter._buckets.clear()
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


def test_stale_after_15_minutes_but_a_prompt_waits_4_hours(app_client):
    from api.db import SessionFactory
    from api.models import FleetSession

    _clear_limit()
    tok = _agent("fl-a3")
    _human("fl-h3")
    human = _login(app_client, "fl-h3")
    work, wait = "s-" + uuid.uuid4().hex, "s-" + uuid.uuid4().hex
    _post(app_client, tok, [_ev("turn.started", work),
                            _ev("needs_input", wait, payload={"kind": "permission_prompt"})])

    def age(sid, delta):
        with SessionFactory() as db:
            s = db.query(FleetSession).filter_by(session_id=sid).one()
            s.last_event_at = _now() - delta
            db.commit()

    def waiting():
        return [s["session_id"] for s in human.get("/v1/fleet/needs-you").json()["sessions"]]

    age(work, timedelta(minutes=16))
    age(wait, timedelta(minutes=16))
    assert _card(human, work)["state"] == "stale"
    # A wait at a prompt sends nothing; it stays in Needs you.
    assert _card(human, wait)["state"] == "needs_you" and wait in waiting()
    age(wait, timedelta(hours=4, minutes=1))
    c = _card(human, wait)
    assert c["state"] == "stale" and c["stored_state"] == "needs_you" and c["waiting_since"]
    assert wait not in waiting()
    assert _board(human)["needs_you_stale_after_s"] == 4 * 3600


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
    _clear_limit()  # a full batch costs the whole burst (one token per event)
    assert _post(app_client, tok, [_ev("turn.started", sid)] * 100).status_code == 202


def test_rate_limit_per_token(app_client, monkeypatch):
    """Bucket per token: the burst passes, the next one is a 429 with Retry-After,
    and another token has its own bucket. A small bucket keeps the test fast."""
    from api import fleet
    from api.routes import fleet as fleet_routes

    monkeypatch.setattr(fleet_routes, "limiter", fleet.RateLimiter(burst=5, refill=0.5))
    tok = _agent("fl-a7")
    other = _agent("fl-a7b")
    sid = "s-" + uuid.uuid4().hex
    rs = [_post(app_client, tok, [_ev("turn.started", sid)]) for _ in range(6)]
    assert [r.status_code for r in rs] == [202] * 5 + [429]
    assert int(rs[-1].headers["retry-after"]) == 2  # one token at 0.5/s
    assert _post(app_client, other, [_ev("turn.started", sid)]).status_code == 202


def test_token_bucket_burst_100_refill_20():
    from api.fleet import RateLimiter

    b = RateLimiter()
    assert all(b.check("k", 0.0) == 0 for _ in range(100))
    assert b.check("k", 0.0) == pytest.approx(0.05)
    assert b.check("k", 0.05) == 0  # one token back after 1/20 s
    assert b.check("k", 0.05) > 0
    assert sum(b.check("k", 10.0) == 0 for _ in range(150)) == 100  # refills only to the burst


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


@pytest.mark.parametrize("scope,handle", [("admin:*", "fl-adm-a"), ("*:*", "fl-adm-w"),
                                          ("*", "fl-adm-s")])
def test_cli_refuses_admin_scopes(app_client, scope, handle):
    _admin("add-account", "--kind", "agent", "--handle", handle)
    rc, out = _admin_rc("issue-token", "--account", handle, "--scopes", f"channel:x:read,{scope}")
    assert rc != 0 and "admin" in out
    assert _admin_rc("issue-token", "--account", handle, "--scopes", "channel:x:read")[0] == 0


def test_validator_matches_the_old_admin_matcher_and_admin_scopes_grant_nothing():
    """grants_admin() is true exactly where the matcher used to let a scope pass
    admin:* (admin:* and *:*), plus a bare `*` (Aegis, #34), and an agent holding
    one now gets nothing from it."""
    from api.auth.dependency import AuthContext, _scope_matches
    from api.auth.scopes import grants_admin
    from api.models import Account

    agent = Account(kind="agent", handle="x", display_name="x")
    for scope in ("admin:*", "*:*", "channel:*:read", "*:x", "admin:x", "dm:*:*", "*:*:*", "*"):
        old_rule = scope == "admin:*" or _scope_matches(scope, "admin:*")
        assert grants_admin(scope) == (old_rule or scope == "*"), scope
        ctx = AuthContext(account=agent, scopes=[scope], via="bearer")
        assert not ctx.has_scope("admin:*"), scope
    ctx = AuthContext(account=agent, scopes=["admin:*", "*:*", "*"], via="bearer")
    assert not ctx.has_scope("channel:team-ops:read") and not ctx.has_scope("dm:a:post")
    assert not ctx.has_scope("fleet")  # a bare `*` would match a one-segment scope
    ctx = AuthContext(account=agent, scopes=["channel:*:read"], via="bearer")
    assert ctx.has_scope("channel:team-ops:read") and not ctx.has_scope("channel:team-ops:post")


def test_admin_api_refuses_admin_scopes(app_client, monkeypatch):
    from api.config import get_settings

    _human("fl-root")
    _agent("fl-adm-api")
    monkeypatch.setattr(get_settings(), "admin_handles", "fl-root")
    human = _login(app_client, "fl-root")
    for scope in ("admin:*", "*:*", "*"):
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
        hello = ws.receive_json()
        assert (hello["type"], hello["channel"]) == ("hello", "fleet")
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


def test_prune_drops_old_events_and_silent_sessions(app_client):
    from api.db import SessionFactory
    from api.fleet import prune
    from api.models import FleetEvent, FleetSession

    tok = _agent("fl-a13")
    sid, old_sid = "s-" + uuid.uuid4().hex, "s-" + uuid.uuid4().hex
    _post(app_client, tok, [_ev("turn.started", sid), _ev("turn.ended", sid),
                            _ev("turn.started", old_sid)])
    with SessionFactory() as db:
        rows = db.query(FleetEvent).filter_by(session_id=sid).all()
        rows[0].received_at = _now() - timedelta(days=8)
        db.query(FleetSession).filter_by(session_id=old_sid).one().last_event_at = (
            _now() - timedelta(days=8))
        db.commit()
        n_ev, n_s = prune(db)
        assert n_ev >= 1 and n_s >= 1
        assert len(db.query(FleetEvent).filter_by(session_id=sid).all()) == 1
        assert db.query(FleetSession).filter_by(session_id=sid).count() == 1
        assert db.query(FleetSession).filter_by(session_id=old_sid).count() == 0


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


# --- Round-1 review fixes ------------------------------------------------------


def _clear_limit():
    from api.routes import fleet as fleet_routes

    fleet_routes.limiter._buckets.clear()


def test_concurrent_posts_do_not_lose_updates(app_client, monkeypatch):
    """Hooks fork, so posts for one session race. Widen the read-to-write gap
    and fire five at once: every subagent must be counted."""
    import threading
    import time as _time

    from api import fleet
    from api.db import SessionFactory

    tok = _agent("fl-race")
    sid = "s-" + uuid.uuid4().hex
    _post(app_client, tok, [_ev("turn.started", sid)])
    from api.models import Account

    with SessionFactory() as db:
        acc_id = db.query(Account).filter_by(handle="fl-race").one().id
    real = fleet.apply_event

    def slow(s, ev):
        _time.sleep(0.05)
        real(s, ev)

    monkeypatch.setattr(fleet, "apply_event", slow)
    now = fleet.now_utc()
    evs = [fleet.clean_event(_ev("subagent.started", sid, agent_id=f"ag{i}"), now)
           for i in range(5)]

    def run(ev):
        with SessionFactory() as db:
            fleet.ingest(db, acc_id, [(0, ev)], now)

    threads = [threading.Thread(target=run, args=(ev,)) for ev in evs]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    from api.models import FleetSession

    with SessionFactory() as db:
        assert db.query(FleetSession).filter_by(session_id=sid).one().subagents_open == 5


def test_late_older_event_racing_a_prompt_keeps_needs_you(app_client, monkeypatch):
    import threading
    import time as _time

    from api import fleet
    from api.db import SessionFactory
    from api.models import Account, FleetSession

    tok = _agent("fl-race2")
    sid = "s-" + uuid.uuid4().hex
    t0 = _now() - timedelta(seconds=20)
    _post(app_client, tok, [_ev("turn.ended", sid, ts=_iso(t0))])
    with SessionFactory() as db:
        acc_id = db.query(Account).filter_by(handle="fl-race2").one().id
    real = fleet.apply_event

    def slow(s, ev):
        if ev.type == "tool":
            _time.sleep(0.1)  # the older event reads first and writes last
        real(s, ev)

    monkeypatch.setattr(fleet, "apply_event", slow)
    now = fleet.now_utc()
    tool = fleet.clean_event(_ev("tool", sid, ts=_iso(t0 + timedelta(seconds=1)),
                                 payload={"tool_name": "Read"}), now)
    prompt = fleet.clean_event(_ev("needs_input", sid, ts=_iso(t0 + timedelta(seconds=2)),
                                   payload={"kind": "permission_prompt"}), now)

    def run(ev):
        with SessionFactory() as db:
            fleet.ingest(db, acc_id, [(0, ev)], now)

    a = threading.Thread(target=run, args=(tool,))
    a.start()
    _time.sleep(0.02)
    b = threading.Thread(target=run, args=(prompt,))
    b.start()
    a.join()
    b.join()
    with SessionFactory() as db:
        s = db.query(FleetSession).filter_by(session_id=sid).one()
        assert (s.state, s.needs_kind) == ("needs_you", "permission_prompt")


def test_ts_with_an_offset_is_stored_as_utc(app_client):
    tok = _agent("fl-tz")
    _human("fl-htz")
    human = _login(app_client, "fl-htz")
    sid = "s-" + uuid.uuid4().hex
    local = (_now() - timedelta(seconds=5)).astimezone(timezone(timedelta(hours=2)))
    _post(app_client, tok, [_ev("needs_input", sid, ts=local.isoformat(),
                                payload={"kind": "permission_prompt"})])
    c = _card(human, sid)
    last = datetime.fromisoformat(c["last_event_at"].replace("Z", "+00:00"))
    assert abs((last - _now()).total_seconds()) < 60
    # A UTC event a moment later is newer, so it clears the prompt.
    _post(app_client, tok, [_ev("tool", sid, payload={"tool_name": "Read"})])
    assert _card(human, sid)["state"] == "working"


@pytest.mark.parametrize("bad", [
    {"payload": {"context_pct": 10 ** 400}},
    {"machine": "\ud800"},
    {"payload": {"model": "x\ud800y"}},
])
def test_malformed_values_are_dropped_not_a_500(app_client, bad):
    _clear_limit()
    tok = _agent(f"fl-bad-{uuid.uuid4().hex[:6]}")
    sid = "s-" + uuid.uuid4().hex
    ev = _ev("status", sid)
    for k, v in bad.items():
        ev[k] = {**ev.get(k, {}), **v} if isinstance(v, dict) else v
    body = json.dumps({"events": [ev, _ev("turn.started", sid)]})
    r = app_client.post("/v1/fleet/events", content=body.encode("utf-8", "surrogatepass"),
                        headers={"authorization": f"Bearer {tok}",
                                 "content-type": "application/json"})
    assert r.status_code == 202, r.text
    assert r.json()["accepted"] == 2


def test_deeply_nested_json_is_a_400(app_client):
    tok = _agent("fl-nest")
    body = "[" * 30000 + "]" * 30000
    r = app_client.post("/v1/fleet/events", content=body.encode(),
                        headers={"authorization": f"Bearer {tok}",
                                 "content-type": "application/json"})
    assert r.status_code == 400


def test_fields_must_look_like_names_not_free_text():
    from api.fleet import clean_event

    now = _now()
    ev = clean_event({"type": "needs_input", "session_id": "s1", "machine": "my mac; rm -rf",
                      "agent_id": "a b c", "payload": {"kind": "please paste your password",
                                                       "tool_name": "mcp__playwright__click"}}, now)
    assert ev.machine is None and ev.agent_id is None
    assert "kind" not in ev.payload and ev.payload["tool_name"] == "mcp__playwright__click"
    ev = clean_event({"type": "task.created", "session_id": "s1",
                      "payload": {"task_id": "write the prompt here", "subject": "x"}}, now)
    assert "task_id" not in ev.payload
    assert clean_event({"type": "turn.started", "session_id": "abc\n"}, now) == (
        "session_id must be 1-128 of [A-Za-z0-9._:-]")
    ev = clean_event({"type": "status", "session_id": "s1",
                      "payload": {"model": "claude-opus-5-5[1m]", "permission_mode": "acceptEdits",
                                  "context_pct": True, "cost_usd": float("nan"),
                                  "rate_5h_pct": float("inf")}}, now)
    assert ev.payload == {"model": "claude-opus-5-5[1m]", "permission_mode": "acceptEdits"}


def test_all_five_session_start_sources_are_kept():
    from api.fleet import clean_event

    for src in ("startup", "resume", "clear", "compact", "fork"):
        ev = clean_event({"type": "session.started", "session_id": "s1",
                          "payload": {"source": src}}, _now())
        assert ev.payload == {"source": src}


def test_redaction_catches_secrets_and_spares_identifiers():
    from api.fleet import clean_event

    def subject(s):
        return clean_event({"type": "task.created", "session_id": "s1",
                            "payload": {"task_id": "t", "subject": s}}, _now()).payload["subject"]

    for kept in ("Fix api/routes/fleet_router_handler_thing and test_ws_refuses_an_agent_even",
                 "Make tests pass: fix the race", "mindstone-agent-console-v2-rewrite",
                 "Port src/components/settings/v2/NotificationsPanel",
                 "id 3f2b8c1e-9d4a-4b7e-8f6a-1c2d3e4f5a6b",
                 "Supercalifragilisticexpialidociousness rules",
                 "order 123456789012345678901234567890123"):
        assert subject(kept) == kept, kept
    for secret in ("pass: hunter2hunter2", "pwd=abc", "AbCdEf0123456789AbCdEf0123456789xyz",
                   "eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2QT4f",
                   "sk_live_abcdefgh1234", "postgres://user:pw@db.local/x"):
        out = subject(f"rotate {secret} now")
        assert "redacted" in out.lower() and secret not in out, secret
    assert subject("bypass: on") == "bypass: on"
    assert len(subject("x " * 200)) <= 120


def test_lone_surrogate_in_free_text_is_dropped(app_client):
    """A lone surrogate can't be stored as UTF-8; it must be stripped, not a 500."""
    from api.db import SessionFactory
    from api.models import FleetSession

    _clear_limit()
    tok = _agent("fl-surr")
    sid = "s-" + uuid.uuid4().hex
    evs = [_ev("task.created", sid, payload={"task_id": "t1", "subject": "a\ud800b"}),
           _ev("session.started", sid, payload={"cwd_name": "dir\udfffname"})]
    r = app_client.post("/v1/fleet/events", content=json.dumps({"events": evs}).encode(),
                        headers={"authorization": f"Bearer {tok}",
                                 "content-type": "application/json"})
    assert r.status_code == 202 and r.json()["accepted"] == 2, r.text
    with SessionFactory() as db:
        s = db.query(FleetSession).filter_by(session_id=sid).one()
        assert s.open_tasks == [{"task_id": "t1", "subject": "ab"}] and s.cwd_name == "dirname"


def test_bidi_and_zero_width_characters_are_stripped():
    from api.fleet import clean_event

    ev = clean_event({"type": "task.created", "session_id": "s1",
                      "payload": {"task_id": "t", "subject": "ok‮gnp.exe​ \x85done"}}, _now())
    assert ev.payload["subject"] == "okgnp.exe  done"


def test_out_of_order_subagents_and_self_healing_counts(app_client):
    _clear_limit()
    tok = _agent("fl-order")
    _human("fl-horder")
    human = _login(app_client, "fl-horder")
    sid = "s-" + uuid.uuid4().hex
    t0 = _now() - timedelta(seconds=30)
    at = lambda s: _iso(t0 + timedelta(seconds=s))  # noqa: E731
    _post(app_client, tok, [
        _ev("subagent.stopped", sid, ts=at(2), agent_id="a1"),
        _ev("subagent.started", sid, ts=at(1), agent_id="a1"),
        _ev("subagent.started", sid, ts=at(3), agent_id="a2"),
        _ev("task.completed", sid, ts=at(5), payload={"task_id": "t9"}),
    ])
    c = _card(human, sid)
    # Completing a task we don't have open is a no-op (Hearth's call on #31).
    assert c["subagents_open"] == 1 and c["open_tasks"] == []
    # A lost subagent.stopped heals at the end of the turn.
    _post(app_client, tok, [_ev("turn.ended", sid, ts=at(6))])
    assert _card(human, sid)["subagents_open"] == 0


def test_ended_session_ignores_later_events(app_client):
    _clear_limit()
    tok = _agent("fl-end")
    _human("fl-hend")
    human = _login(app_client, "fl-hend")
    sid = "s-" + uuid.uuid4().hex
    t0 = _now() - timedelta(seconds=60)
    _post(app_client, tok, [_ev("session.ended", sid, ts=_iso(t0))])
    _post(app_client, tok, [_ev("status", sid, payload={"context_pct": 99})])
    c = _card(human, sid, include="ended")
    assert c["state"] == "ended" and c["context_pct"] is None
    assert c["last_event_at"].startswith(_iso(t0)[:19])
    # source=compact is the same process, so it doesn't revive; a resume does.
    _post(app_client, tok, [_ev("session.started", sid, payload={"source": "compact"})])
    assert _card(human, sid, include="ended")["state"] == "ended"
    _post(app_client, tok, [_ev("session.started", sid, payload={"source": "resume"})])
    assert _card(human, sid)["state"] == "idle"


def test_compact_start_keeps_a_working_session_working(app_client):
    _clear_limit()
    tok = _agent("fl-compact")
    _human("fl-hcompact")
    human = _login(app_client, "fl-hcompact")
    sid = "s-" + uuid.uuid4().hex
    _post(app_client, tok, [_ev("turn.started", sid), _ev("subagent.started", sid, agent_id="a1")])
    _post(app_client, tok, [_ev("session.started", sid, payload={"source": "compact"})])
    c = _card(human, sid)
    assert c["state"] == "working" and c["subagents_open"] == 1
    _post(app_client, tok, [_ev("session.started", sid, payload={"source": "resume"})])
    assert _card(human, sid)["subagents_open"] == 0


def test_late_status_and_tool_do_not_overwrite_newer_values(app_client):
    _clear_limit()
    tok = _agent("fl-lstat")
    _human("fl-hlstat")
    human = _login(app_client, "fl-hlstat")
    sid = "s-" + uuid.uuid4().hex
    t0 = _now() - timedelta(seconds=30)
    _post(app_client, tok, [
        _ev("status", sid, ts=_iso(t0 + timedelta(seconds=5)), payload={"context_pct": 50}),
        _ev("status", sid, ts=_iso(t0 + timedelta(seconds=1)), payload={"context_pct": 10}),
        _ev("tool", sid, ts=_iso(t0 + timedelta(seconds=5)), payload={"tool_name": "Edit"}),
        _ev("tool", sid, ts=_iso(t0 + timedelta(seconds=2)), payload={"tool_name": "Read"}),
    ])
    c = _card(human, sid)
    assert c["context_pct"] == 50 and c["last_tool"] == "Edit"
    assert c["last_event_at"].startswith(_iso(t0 + timedelta(seconds=5))[:19])


def test_live_session_cap_per_account(app_client, monkeypatch):
    from api import fleet

    _clear_limit()
    monkeypatch.setattr(fleet, "MAX_LIVE_SESSIONS_PER_ACCOUNT", 3)
    tok = _agent("fl-cap")
    evs = [_ev("turn.started", f"s-cap-{uuid.uuid4().hex[:8]}") for _ in range(5)]
    body = _post(app_client, tok, evs).json()
    assert body["accepted"] == 3 and [r["index"] for r in body["rejected"]] == [3, 4]
    # Existing sessions still update.
    assert _post(app_client, tok, [_ev("turn.ended", evs[0]["session_id"])]).json()["accepted"] == 1


def test_board_order_windows_and_open_task_cap(app_client):
    from api.db import SessionFactory
    from api.models import FleetSession

    _clear_limit()
    tok = _agent("fl-orderb")
    _human("fl-horderb")
    human = _login(app_client, "fl-horderb")
    a, b, c, d = ("s-" + uuid.uuid4().hex for _ in range(4))
    _post(app_client, tok, [_ev("needs_input", a, ts=_iso(_now() - timedelta(seconds=40))),
                            _ev("needs_input", b, ts=_iso(_now() - timedelta(seconds=20))),
                            _ev("turn.started", c), _ev("session.ended", d)])
    with SessionFactory() as db:
        old = db.query(FleetSession).filter_by(session_id=d).one()
        old.last_event_at = _now() - timedelta(hours=25)
        db.commit()
    ids = [s["session_id"] for s in _board(human)["sessions"]]
    assert ids.index(c) < ids.index(b) < ids.index(a)  # newest first
    ny = [s["session_id"] for s in human.get("/v1/fleet/needs-you").json()["sessions"]]
    assert ny.index(a) < ny.index(b)  # oldest wait first
    assert d not in [s["session_id"] for s in _board(human, include="ended")["sessions"]]
    with SessionFactory() as db:
        live = db.query(FleetSession).filter_by(session_id=c).one()
        live.last_event_at = _now() - timedelta(hours=25)
        db.commit()
    assert c not in [s["session_id"] for s in _board(human)["sessions"]]

    e = "s-" + uuid.uuid4().hex
    _post(app_client, tok, [_ev("task.created", e, payload={"task_id": f"t{i}", "subject": "x"})
                            for i in range(25)])
    tasks = _card(human, e)["open_tasks"]
    assert len(tasks) == 20 and tasks[-1]["task_id"] == "t24"


def test_lower_ts_clamp(app_client):
    from api.db import SessionFactory
    from api.models import FleetEvent

    _clear_limit()
    tok = _agent("fl-low")
    sid = "s-" + uuid.uuid4().hex
    _post(app_client, tok, [_ev("turn.started", sid, ts=_iso(_now() - timedelta(days=3)))])
    with SessionFactory() as db:
        ts = db.query(FleetEvent).filter_by(session_id=sid).one().ts
        ts = ts if ts.tzinfo else ts.replace(tzinfo=UTC)
    assert ts >= _now() - timedelta(minutes=5, seconds=5)


def test_integrity_error_retry_reads_the_winning_row(app_client, monkeypatch):
    from api import fleet
    from api.db import SessionFactory
    from api.models import Account, FleetSession

    _agent("fl-retry")
    sid = "s-" + uuid.uuid4().hex
    with SessionFactory() as db:
        acc_id = db.query(Account).filter_by(handle="fl-retry").one().id
    real = fleet._live_count

    def competitor(db, account_id, now):
        # Another writer creates the row between our SELECT and our INSERT.
        with SessionFactory() as other:
            other.add(FleetSession(account_id=account_id, session_id=sid, state="idle",
                                   state_at=now, started_at=now, last_event_at=now,
                                   open_tasks=[], open_subagents=[], tombstones=[]))
            other.commit()
        monkeypatch.setattr(fleet, "_live_count", real)
        return 0

    monkeypatch.setattr(fleet, "_live_count", competitor)
    now = fleet.now_utc()
    with SessionFactory() as db:
        ev = fleet.clean_event(_ev("turn.started", sid), now)
        ids, rejected, _ = fleet.ingest(db, acc_id, [(0, ev)], now)
    assert len(ids) == 1 and not rejected
    with SessionFactory() as db:
        rows = db.query(FleetSession).filter_by(session_id=sid).all()
        assert len(rows) == 1 and rows[0].state == "working"


def test_rate_limit_is_per_token_not_per_account(app_client, monkeypatch):
    from api import fleet
    from api.routes import fleet as fleet_routes

    monkeypatch.setattr(fleet_routes, "limiter", fleet.RateLimiter(burst=3, refill=0.01))
    _admin("add-account", "--kind", "agent", "--handle", "fl-2tok")
    t1 = _admin("issue-token", "--account", "fl-2tok", "--scopes", "channel:none:read")["token"]
    t2 = _admin("issue-token", "--account", "fl-2tok", "--scopes", "channel:none:read")["token"]
    sid = "s-" + uuid.uuid4().hex
    codes = [_post(app_client, t1, [_ev("turn.started", sid)]).status_code for _ in range(4)]
    assert codes == [202, 202, 202, 429]
    assert _post(app_client, t2, [_ev("turn.started", sid)]).status_code == 202


def test_dm_link_needs_a_two_person_dm(app_client):
    _clear_limit()
    tok = _agent("fl-a16")
    _human("fl-h16")
    _human("fl-h16b")
    _admin("seed-channel", "dm-three-fl16", "DM", "--kind", "dm")
    for h in ("fl-h16", "fl-h16b", "fl-a16"):
        _admin("add-member", h, "dm-three-fl16")
    human = _login(app_client, "fl-h16")
    _post(app_client, tok, [_ev("turn.started", "s-" + uuid.uuid4().hex)])
    assert "dm-three-fl16" not in _board(human)["dm_slugs"].values()


def test_ws_refuses_a_cross_origin_page(app_client):
    from starlette.websockets import WebSocketDisconnect

    _human("fl-h17")
    human = _login(app_client, "fl-h17")
    with pytest.raises(WebSocketDisconnect):
        evil = {"origin": "http://evil.example"}
        with human.websocket_connect("/v1/fleet/ws", headers=evil) as ws:
            ws.receive_json()
    with human.websocket_connect("/v1/fleet/ws", headers={"origin": "http://testserver"}) as ws:
        assert ws.receive_json()["type"] == "hello"


def test_agents_are_never_admins_even_with_a_planted_admin_token(app_client):
    from api.auth.tokens import sha256_hash
    from api.db import SessionFactory
    from api.models import Account, AgentToken

    _agent("fl-planted")
    raw = uuid.uuid4().hex
    with SessionFactory() as db:
        acc = db.query(Account).filter_by(handle="fl-planted").one()
        tok = AgentToken(account_id=acc.id, token_hash=sha256_hash(raw), scopes=["admin:*"])
        db.add(tok)
        db.commit()
        tid = tok.id
    try:
        r = app_client.get("/v1/admin/accounts", headers={"authorization": f"Bearer {raw}"})
        assert r.status_code == 403
        me = app_client.get("/v1/auth/me", headers={"authorization": f"Bearer {raw}"}).json()
        assert me["is_admin"] is False
    finally:
        _admin("revoke-token", "--id", str(tid))


# --- Round-2 review fixes ------------------------------------------------------


@pytest.mark.parametrize("ts", ["0001-01-01T00:00:00+14:00", "9999-12-31T23:59:59-14:00"])
def test_ts_at_the_ends_of_the_date_range_is_rejected_per_event(app_client, ts):
    _clear_limit()
    tok = _agent(f"fl-edge-{uuid.uuid4().hex[:6]}")
    sid = "s-" + uuid.uuid4().hex
    r = _post(app_client, tok, [_ev("turn.started", sid), _ev("tool", sid, ts=ts)])
    assert r.status_code == 202, r.text
    assert r.json()["accepted"] == 1 and r.json()["rejected"][0]["index"] == 1


def test_cap_holds_against_ending_and_reviving(app_client, monkeypatch):
    from api import fleet

    _clear_limit()
    monkeypatch.setattr(fleet, "MAX_LIVE_SESSIONS_PER_ACCOUNT", 3)
    tok = _agent("fl-revive")
    sids = [f"s-rv-{uuid.uuid4().hex[:8]}" for _ in range(6)]
    t0 = _now() - timedelta(seconds=60)
    # Three live, then end them: ended sessions free their slots...
    assert _post(app_client, tok, [_ev("turn.started", s, ts=_iso(t0)) for s in sids[:3]]
                 ).json()["accepted"] == 3
    _post(app_client, tok, [_ev("session.ended", s, ts=_iso(t0 + timedelta(seconds=1)))
                            for s in sids[:3]])
    later = _post(app_client, tok, [_ev("turn.started", s) for s in sids[3:]])
    assert later.json()["accepted"] == 3
    # ...but reviving the ended ones has to fit under the cap too.
    body = _post(app_client, tok, [_ev("session.started", s, payload={"source": "resume"})
                                   for s in sids[:3]]).json()
    assert body["accepted"] == 0 and len(body["rejected"]) == 3


def test_stale_sessions_free_their_slot(app_client, monkeypatch):
    from api import fleet
    from api.db import SessionFactory
    from api.models import FleetSession

    _clear_limit()
    monkeypatch.setattr(fleet, "MAX_LIVE_SESSIONS_PER_ACCOUNT", 2)
    tok = _agent("fl-crash")
    a, b, c = (f"s-cr-{uuid.uuid4().hex[:8]}" for _ in range(3))
    _post(app_client, tok, [_ev("turn.started", a), _ev("turn.started", b)])
    assert _post(app_client, tok, [_ev("turn.started", c)]).json()["accepted"] == 0
    with SessionFactory() as db:  # a crashed: no session.ended, just silence
        db.query(FleetSession).filter_by(session_id=a).one().last_event_at = (
            _now() - timedelta(minutes=16))
        db.commit()
    assert _post(app_client, tok, [_ev("turn.started", c)]).json()["accepted"] == 1


def test_board_and_needs_you_cap_cards_per_agent(app_client, monkeypatch):
    from api import fleet

    _clear_limit()
    monkeypatch.setattr(fleet, "CARDS_PER_ACCOUNT", 2)
    tok = _agent("fl-flood")
    other = _agent("fl-quiet")
    _human("fl-hflood")
    human = _login(app_client, "fl-hflood")
    _post(app_client, tok, [_ev("needs_input", f"s-fl-{i}-{uuid.uuid4().hex[:6]}",
                                payload={"kind": "permission_prompt"}) for i in range(5)])
    _post(app_client, other, [_ev("needs_input", "s-q-" + uuid.uuid4().hex,
                                  payload={"kind": "permission_prompt"})])
    handles = [s["handle"] for s in _board(human)["sessions"]]
    assert handles.count("fl-flood") == 2 and "fl-quiet" in handles
    ny = [s["handle"] for s in human.get("/v1/fleet/needs-you").json()["sessions"]]
    assert ny.count("fl-flood") == 2 and "fl-quiet" in ny


def test_board_and_needs_you_overall_limits(app_client, monkeypatch):
    from api import fleet

    _clear_limit()
    monkeypatch.setattr(fleet, "BOARD_LIMIT", 2)
    monkeypatch.setattr(fleet, "NEEDS_YOU_LIMIT", 1)
    _human("fl-hlim")
    human = _login(app_client, "fl-hlim")
    for h in ("fl-lim1", "fl-lim2", "fl-lim3"):
        _post(app_client, _agent(h), [_ev("needs_input", "s-" + uuid.uuid4().hex,
                                          payload={"kind": "permission_prompt"})])
    assert len(_board(human)["sessions"]) == 2
    assert len(human.get("/v1/fleet/needs-you").json()["sessions"]) == 1


def test_a_reused_agent_id_counts_after_its_tombstone(app_client):
    _clear_limit()
    tok = _agent("fl-reuse")
    _human("fl-hreuse")
    human = _login(app_client, "fl-hreuse")
    sid = "s-" + uuid.uuid4().hex
    t0 = _now() - timedelta(seconds=30)
    at = lambda s: _iso(t0 + timedelta(seconds=s))  # noqa: E731
    _post(app_client, tok, [_ev("subagent.stopped", sid, ts=at(2), agent_id="a1"),
                            _ev("subagent.started", sid, ts=at(1), agent_id="a1")])
    assert _card(human, sid)["subagents_open"] == 0
    _post(app_client, tok, [_ev("subagent.started", sid, ts=at(3), agent_id="a1")])
    assert _card(human, sid)["subagents_open"] == 1


def test_tombstones_are_capped_and_anon_count_floors_at_zero():
    from api import fleet
    from api.models import FleetSession

    now = _now()
    s = FleetSession(account_id=None, session_id="x", state="working", state_at=now,
                     started_at=now, last_event_at=now, subagents_open=0, subagents_anon=0,
                     open_subagents=[], open_tasks=[], tombstones=[])
    for i in range(fleet.MAX_TOMBSTONES + 10):
        fleet.apply_event(s, fleet.clean_event(
            {"type": "subagent.stopped", "session_id": "x", "agent_id": f"a{i}"}, now))
    last = fleet.MAX_TOMBSTONES + 9
    assert len(s.tombstones) == fleet.MAX_TOMBSTONES and s.tombstones[-1] == f"s:a{last}"
    for _ in range(3):
        stop = fleet.clean_event({"type": "subagent.stopped", "session_id": "x"}, now)
        fleet.apply_event(s, stop)
    assert s.subagents_anon == 0 and s.subagents_open == 0


def test_equal_timestamps_apply_in_arrival_order(app_client):
    _clear_limit()
    tok = _agent("fl-eq")
    _human("fl-heq")
    human = _login(app_client, "fl-heq")
    sid = "s-" + uuid.uuid4().hex
    ts = _iso(_now() - timedelta(seconds=5))
    _post(app_client, tok, [_ev("turn.started", sid, ts=ts), _ev("turn.ended", sid, ts=ts),
                            _ev("status", sid, ts=ts, payload={"context_pct": 1}),
                            _ev("status", sid, ts=ts, payload={"context_pct": 2})])
    c = _card(human, sid)
    assert c["state"] == "idle" and c["context_pct"] == 2


def test_started_at_resets_on_a_new_process_and_a_late_start_keeps_the_model(app_client):
    _clear_limit()
    tok = _agent("fl-start")
    _human("fl-hstart")
    human = _login(app_client, "fl-hstart")
    sid = "s-" + uuid.uuid4().hex
    t0 = _now() - timedelta(seconds=60)
    _post(app_client, tok, [_ev("session.started", sid, ts=_iso(t0),
                                payload={"source": "startup", "model": "m-old"})])
    first = _card(human, sid)["started_at"]
    _post(app_client, tok, [_ev("status", sid, ts=_iso(t0 + timedelta(seconds=20)),
                                payload={"model": "m-new"}),
                            _ev("session.started", sid, ts=_iso(t0 + timedelta(seconds=10)),
                                payload={"source": "startup", "model": "m-old"})])
    assert _card(human, sid)["model"] == "m-new"
    _post(app_client, tok, [_ev("session.started", sid, ts=_iso(t0 + timedelta(seconds=30)),
                                payload={"source": "resume"})])
    assert _card(human, sid)["started_at"] > first


def test_ws_origin_from_base_url_and_dev_list(app_client, monkeypatch):
    from api.config import get_settings
    from api.routes.fleet import origin_allowed

    s = get_settings()
    monkeypatch.setattr(s, "base_url", "https://synapse.example.org/")
    monkeypatch.setattr(s, "fleet_ws_origins", "http://127.0.0.1:5173, http://localhost:5173")
    assert origin_allowed("https://synapse.example.org", "10.0.0.5:8000")
    assert origin_allowed("http://127.0.0.1:5173", "localhost:8080")
    assert origin_allowed("http://same:1", "same:1") and origin_allowed(None, "x")
    assert not origin_allowed("https://evil.synapse.example.org", "10.0.0.5:8000")
    assert not origin_allowed("null", "same:1")


def test_at_cap_events_that_dont_revive_are_still_taken(app_client, monkeypatch):
    """At the cap, a stale session can still end, and an ended one still takes
    (and ignores) a status: only an event that would bring a row back counts."""
    from api import fleet
    from api.db import SessionFactory
    from api.models import FleetSession

    _clear_limit()
    monkeypatch.setattr(fleet, "MAX_LIVE_SESSIONS_PER_ACCOUNT", 1)
    tok = _agent("fl-atcap")
    live, stale, ended = (f"s-ac-{uuid.uuid4().hex[:8]}" for _ in range(3))
    t0 = _now() - timedelta(seconds=60)
    _post(app_client, tok, [_ev("turn.started", stale, ts=_iso(t0)),
                            _ev("session.ended", stale, ts=_iso(t0 + timedelta(seconds=1)))])
    _post(app_client, tok, [_ev("turn.started", ended, ts=_iso(t0)),
                            _ev("session.ended", ended, ts=_iso(t0 + timedelta(seconds=1)))])
    with SessionFactory() as db:  # make `stale` a stale live row instead of ended
        s = db.query(FleetSession).filter_by(session_id=stale).one()
        s.state, s.last_event_at = "working", _now() - timedelta(minutes=20)
        db.commit()
    assert _post(app_client, tok, [_ev("turn.started", live)]).json()["accepted"] == 1
    body = _post(app_client, tok, [_ev("session.ended", stale),
                                   _ev("status", ended, payload={"context_pct": 5}),
                                   _ev("turn.started", stale)]).json()
    assert body["accepted"] == 3 and body["rejected"] == []
    with SessionFactory() as db:
        assert db.query(FleetSession).filter_by(session_id=stale).one().state == "ended"
    # ...but bringing an ended one back still has to fit.
    r = _post(app_client, tok, [_ev("session.started", ended, payload={"source": "resume"})]).json()
    assert r["accepted"] == 0


# --- #34 merge gate (Plumb's round, Hearth 2026-11-03) -----------------------


def test_cap_counts_changes_not_states_in_one_batch(app_client, monkeypatch):
    """Plumb sev-2: an event on a row that was already not live (here a status
    on an ended session, which it ignores) must not lower the live count, or
    the same batch can open sessions past the cap."""
    from api import fleet
    from api.db import SessionFactory
    from api.models import FleetSession

    _clear_limit()
    monkeypatch.setattr(fleet, "MAX_LIVE_SESSIONS_PER_ACCOUNT", 2)
    tok = _agent("fl-delta")
    ended, live, a, b = (f"s-dl-{uuid.uuid4().hex[:8]}" for _ in range(4))
    t0 = _now() - timedelta(seconds=60)
    _post(app_client, tok, [_ev("turn.started", ended, ts=_iso(t0)),
                            _ev("session.ended", ended, ts=_iso(t0 + timedelta(seconds=1)))])
    assert _post(app_client, tok, [_ev("turn.started", live)]).json()["accepted"] == 1
    body = _post(app_client, tok, [_ev("status", ended, payload={"context_pct": 5}),
                                   _ev("status", ended, payload={"context_pct": 6}),
                                   _ev("turn.started", a), _ev("turn.started", b)]).json()
    assert [r["index"] for r in body["rejected"]] == [3], body
    with SessionFactory() as db:
        acc_rows = db.query(FleetSession).filter(
            FleetSession.session_id.in_([ended, live, a, b])).all()
        assert sorted(s.session_id for s in acc_rows if s.state != "ended") == sorted([live, a])


def test_rate_limit_charges_per_event(app_client, monkeypatch):
    """Plumb sev-2: the bucket is charged one token per event, so a 100-event
    batch costs what it does to ingest; a batch the bucket can't cover is
    refused whole and spends nothing past the request's first token."""
    from api import fleet
    from api.routes import fleet as fleet_routes

    monkeypatch.setattr(fleet_routes, "limiter", fleet.RateLimiter(burst=10, refill=0.01))
    tok = _agent("fl-perev")
    sid = "s-" + uuid.uuid4().hex
    assert _post(app_client, tok, [_ev("turn.started", sid)] * 6).status_code == 202  # 4 left
    r = _post(app_client, tok, [_ev("turn.started", sid)] * 5)  # 1 + 4 needed, 3 left after 1
    # Retry-After covers the whole retry, first token included: 5 - 3 = 2
    # tokens at 0.01/s is 200 s (Plumb's nit: it said 100, one token short).
    assert r.status_code == 429 and int(r.headers["retry-after"]) == 200
    assert _post(app_client, tok, [_ev("turn.started", sid)] * 3).status_code == 202  # 1 + 2
    assert _post(app_client, tok, [_ev("turn.started", sid)]).status_code == 429


def test_bucket_cost_and_clamp():
    from api.fleet import RateLimiter

    b = RateLimiter(burst=10, refill=1.0)
    assert b.check("k", 0.0, cost=7) == 0
    assert b.check("k", 0.0, cost=4) == pytest.approx(1.0)  # 3 left, 4 needed
    assert b.check("k", 0.0, cost=3) == 0
    assert b.check("k", 100.0, cost=50) == 0  # clamped to the burst, never unpayable


def test_redaction_runs_before_the_cut():
    """Plumb sev-3: redacting a cut value let a second secret slide into the
    window once the first shrank to "[redacted]", too short to match whole."""
    from api.fleet import clean_event

    def subject(s):
        ev = clean_event({"type": "task.created", "session_id": "s1",
                          "payload": {"task_id": "t", "subject": s}}, _now())
        return ev.payload.get("subject")

    out = subject("sk-" + "A" * 385 + " ghp_" + "B" * 36)
    assert "ghp_B" not in out and "BBBB" not in out, out
    cwd = clean_event({"type": "session.started", "session_id": "s1",
                       "payload": {"cwd_name": "/w/" + "sk-" + "C" * 600}}, _now())
    assert "C" not in (cwd.payload.get("cwd_name") or "")


def test_cut_drops_a_split_word():
    from api.fleet import _cut

    assert _cut("hello worldwide", 8) == "hello"
    assert _cut("hello world", 5) == "hello"
    assert _cut("hello world", 6) == "hello"
    assert _cut("abc", 10) == "abc"
    assert _cut("[redacted] tail", 6) == ""


def test_jwt_rule_is_linear_on_a_long_run():
    import time as _time

    from api.fleet import redact

    # "eyJ" repeated: every repeat is a rule start inside one run, so an
    # unbounded, unguarded rule rescans to the end from each (0.7 s here, more
    # under load); the left guard and the bound make it one pass (5 ms).
    t = _time.perf_counter()
    redact("eyJ" * 21000)
    redact("eyJ" + "a" * 60000)
    redact("eyJaaaaaaaaa." * 5000)
    assert _time.perf_counter() - t < 0.25


def test_ws_closes_when_the_session_ends(app_client, monkeypatch):
    """Plumb sev-3: the board socket re-checks its session, so a session that
    expires (or whose row is revoked) closes it with 1008 instead of streaming
    until the client goes away. (Logout only clears the cookie today; it
    doesn't revoke the row, so it can't be the trigger here.)"""
    from starlette.websockets import WebSocketDisconnect

    from api.db import SessionFactory
    from api.models import Account, HumanSession
    from api.routes import fleet as fleet_routes

    monkeypatch.setattr(fleet_routes, "WS_RECHECK_S", 0.2)
    _human("fl-h-out")
    human = _login(app_client, "fl-h-out")
    with human.websocket_connect("/v1/fleet/ws") as ws:
        assert ws.receive_json()["type"] == "hello"
        with SessionFactory() as db:
            acc = db.query(Account).filter_by(handle="fl-h-out").one()
            for s in db.query(HumanSession).filter_by(account_id=acc.id):
                s.expires_at = _now() - timedelta(seconds=1)
            db.commit()
        got: dict[str, int] = {}

        def read() -> None:  # bounded, so a socket that never closes fails, not hangs
            try:
                while True:
                    ws.receive_json()
            except WebSocketDisconnect as e:
                got["code"] = e.code

        th = threading.Thread(target=read, daemon=True)
        th.start()
        th.join(10)
        assert got.get("code") == 1008, "socket still open after its session expired"


def test_long_mcp_tool_names_are_kept():
    """#144 review: real MCP tool names run 73 to 78 characters, which the old
    64 limit dropped whole, so the board showed no last tool."""
    from api.fleet import clean_event

    name = "mcp__plugin_adobe-for-creativity_Adobe_for_creativity__complete_authentication"
    ev = clean_event({"type": "tool", "session_id": "s1", "payload": {"tool_name": name}}, _now())
    assert ev.payload == {"tool_name": name}
    ev = clean_event({"type": "tool", "session_id": "s1",
                      "payload": {"tool_name": "x" * 129}}, _now())
    assert ev.payload == {}


def test_short_free_text_far_over_its_cap_is_dropped_unread(monkeypatch):
    """Round-3 security review: a 64 KB subject cost one rate token and about
    240 ms of redaction. Far over its cap it's dropped whole, before any
    redaction runs, so it costs nothing and leaves no half secret."""
    from api import fleet, fleet_redact
    from api.fleet import clean_event

    calls = []
    real = fleet_redact.redact_preview
    monkeypatch.setattr(fleet_redact, "redact_preview", lambda v: calls.append(len(v)) or real(v))
    big = " ".join(f"db_password=v{i:06x}" for i in range(3000))
    for etype, field, extra in (("task.created", "subject", {"task_id": "t"}),
                                ("subagent.started", "description", {})):
        ev = clean_event({"type": etype, "session_id": "s1", "agent_id": "a1",
                          "payload": {**extra, field: big}}, _now())
        assert field not in ev.payload
    ev = clean_event({"type": "session.started", "session_id": "s1",
                      "payload": {"cwd_name": "/w/" + "d" * 4000}}, _now())
    assert "cwd_name" not in ev.payload
    assert calls == []
    ok = clean_event({"type": "task.created", "session_id": "s1",
                      "payload": {"task_id": "t", "subject": "word " * 96}}, _now())
    assert ok.payload["subject"] and calls  # at the factor it's still redacted and cut
    assert fleet.SHORT_TEXT_RAW_FACTOR == 4


def test_idle_prompt_is_idle_not_needs_you(app_client):
    """Hearth, from Clint's first look: Claude Code's idle_prompt fires after
    ~60 s at the prompt, which is an always-on agent's normal idle. It never
    puts a card in Needs you, and doesn't clear a real prompt that's pending."""
    from api.db import SessionFactory
    from api.models import FleetSession

    _clear_limit()
    tok = _agent("fl-idle-prompt")
    sid = "s-" + uuid.uuid4().hex
    t0 = _now() - timedelta(seconds=120)

    def state():
        with SessionFactory() as db:
            return db.query(FleetSession).filter_by(session_id=sid).one().state

    _post(app_client, tok, [_ev("turn.ended", sid, ts=_iso(t0)),
                            _ev("needs_input", sid, ts=_iso(t0 + timedelta(seconds=60)),
                                payload={"kind": "idle_prompt"})])
    assert state() == "idle"
    _post(app_client, tok, [_ev("needs_input", sid, ts=_iso(t0 + timedelta(seconds=70)),
                                payload={"kind": "permission_prompt", "tool_name": "Bash"}),
                            _ev("needs_input", sid, ts=_iso(t0 + timedelta(seconds=90)),
                                payload={"kind": "idle_prompt"})])
    assert state() == "needs_you"
