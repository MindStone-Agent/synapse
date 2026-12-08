"""synapse#31 scope change: the Fleet activity layer (tool calls, their output,
the agents' replies, the subagent tree). Same harness as test_fleet."""

# ruff: noqa: F811  (pytest injects the imported app_client fixture by name)

from __future__ import annotations

import json
import uuid
from datetime import timedelta

import pytest

from tests.test_fleet import (  # noqa: F401  (app_client is a fixture)
    _admin,
    _agent,
    _clear_limit,
    _ev,
    _human,
    _iso,
    _login,
    _now,
    app_client,
)


@pytest.fixture
def activity_on(monkeypatch):
    from api.config import get_settings

    s = get_settings()
    monkeypatch.setattr(s, "fleet_activity", True)
    monkeypatch.setattr(s, "fleet_viewers", "")
    return s


def _tls():
    from fastapi.testclient import TestClient

    from api.main import app

    return TestClient(app, base_url="https://testserver")


def _post(client, token, events):
    _clear_limit()
    return client.post("/v1/fleet/events", headers={"authorization": f"Bearer {token}"},
                       json={"events": events})


def _login_tls(handle):
    """Signed in over the TLS listener: activity reads are TLS-only (Hearth, #31)."""
    from tests.test_fleet import PASSWORD

    from fastapi.testclient import TestClient

    from api.main import app

    class TLSClient(TestClient):
        # TestClient joins socket paths onto ws://; a viewer's socket is wss,
        # which is also what lets the jar send the Secure session cookie.
        def websocket_connect(self, url, *a, **kw):  # type: ignore[no-untyped-def]
            return super().websocket_connect(
                "wss://testserver" + url if url.startswith("/") else url, *a, **kw)

    c = TLSClient(app, base_url="https://testserver")
    r = c.post("/v1/auth/login", json={"handle": handle, "password": PASSWORD})
    assert r.status_code == 200, r.text
    return c


def _viewer(app_client, handle, monkeypatch):
    from api.config import get_settings

    _human(handle)
    monkeypatch.setattr(get_settings(), "admin_handles", handle)
    return _login_tls(handle)


def _session_row(sid):
    from api.db import SessionFactory
    from api.models import FleetSession

    with SessionFactory() as db:
        return str(db.query(FleetSession).filter_by(session_id=sid).one().id)


def _calls(sid):
    from api.db import SessionFactory
    from api.models import FleetCall

    with SessionFactory() as db:
        return db.query(FleetCall).filter_by(session_id=sid).all()


def _start(sid, use, cmd, **kw):
    return _ev("tool.started", sid, payload={"tool_use_id": use, "tool_name": "Bash",
                                             "input_preview": cmd}, **kw)


def _finish(sid, use, out, ok=True, **kw):
    return _ev("tool.finished", sid, payload={"tool_use_id": use, "tool_name": "Bash", "ok": ok,
                                              "duration_ms": 1234, "output_preview": out}, **kw)


# --- The switch and the transport ---------------------------------------------


def test_activity_is_off_by_default(app_client):
    from api.config import get_settings

    assert get_settings().fleet_activity is False
    tok = _agent("fa-off")
    sid = "s-" + uuid.uuid4().hex
    r = _post(_tls(), tok, [_start(sid, "u1", "ls"), _finish(sid, "u1", "a\nb"),
                            _ev("message", sid, payload={"message_id": "m1", "text": "hi"}),
                            _ev("subagent.started", sid, agent_id="a1",
                                payload={"agent_type": "x", "description": "secret plan"})])
    body = r.json()
    # Hearth's ruling on #31: all three activity types are rejected per event.
    assert [x["index"] for x in body["rejected"]] == [0, 1, 2]
    assert {x["reason"] for x in body["rejected"]} == {"activity disabled"}
    assert _calls(sid) == []
    from api.db import SessionFactory
    from api.models import FleetEvent, FleetSubagent

    with SessionFactory() as db:
        sub = db.query(FleetSubagent).filter_by(session_id=sid).one()
        assert sub.description is None
        assert "secret plan" not in json.dumps(
            [e.payload for e in db.query(FleetEvent).filter_by(session_id=sid)])


def test_activity_needs_tls_or_loopback(app_client, activity_on):
    tok = _agent("fa-tls")
    sid = "s-" + uuid.uuid4().hex
    # TestClient's peer is "testclient", not loopback, and this is plain http.
    r = _post(app_client, tok, [_start(sid, "u1", "ls")])
    assert r.json()["rejected"][0]["reason"] == "activity needs TLS"
    assert _post(_tls(), tok, [_start(sid, "u1", "ls")]).json()["accepted"] == 1


def test_loopback_without_tls_is_allowed(app_client, activity_on):
    from types import SimpleNamespace

    from api.routes.fleet import activity_transport

    req = SimpleNamespace(url=SimpleNamespace(scheme="http"), headers={},
                          client=SimpleNamespace(host="127.0.0.1"))
    assert activity_transport(req) is None
    req.client.host = "::1"
    assert activity_transport(req) is None
    for host in ("10.1.2.3", "testclient", "", "127.0.0.1.evil"):
        req.client.host = host
        assert activity_transport(req) == "activity needs TLS", host
    # Through a proxy, client.host is what X-Forwarded-For said: a forwarded
    # 127.0.0.1 is not a loopback client (round-2 security review).
    req.client.host = "127.0.0.1"
    for h in ({"x-forwarded-for": "127.0.0.1"}, {"x-forwarded-proto": "http"}):
        req.headers = h
        assert activity_transport(req) == "activity needs TLS", h


# --- Calls ----------------------------------------------------------------------


def test_call_start_and_finish_in_either_order_make_one_row(app_client, activity_on):
    tok = _agent("fa-call")
    a, b = "s-" + uuid.uuid4().hex, "s-" + uuid.uuid4().hex
    t0 = _now() - timedelta(seconds=30)
    _post(_tls(), tok, [_start(a, "u1", "pytest -q", ts=_iso(t0)),
                        _finish(a, "u1", "5 passed", ts=_iso(t0 + timedelta(seconds=2)))])
    _post(_tls(), tok, [_finish(b, "u1", "done", ts=_iso(t0 + timedelta(seconds=2))),
                        _start(b, "u1", "make", ts=_iso(t0))])
    for sid, cmd in ((a, "pytest -q"), (b, "make")):
        (c,) = _calls(sid)
        assert (c.input_preview, c.ok, c.duration_ms) == (cmd, True, 1234)
        assert c.started_at is not None and c.finished_at is not None
        at = c.at if c.at.tzinfo else c.at.replace(tzinfo=t0.tzinfo)
        assert abs((at - t0).total_seconds()) < 1  # sorted by when it started


def test_previews_are_redacted_capped_and_kept_out_of_the_raw_log(app_client, activity_on):
    from api.db import SessionFactory
    from api.fleet import TRUNCATED
    from api.models import FleetEvent

    tok = _agent("fa-redact")
    sid = "s-" + uuid.uuid4().hex
    cmd = "export OPENAI_API_KEY=sk-abcdefghijklmnopqrstuv\ncurl -H 'Authorization: Bearer xyz123'"
    out = "-----BEGIN RSA PRIVATE KEY-----\nMIIEow\n-----END RSA PRIVATE KEY-----\n" + "x" * 40_000
    _post(_tls(), tok, [_start(sid, "u1", cmd), _finish(sid, "u1", out)])
    (c,) = _calls(sid)
    assert "sk-abc" not in c.input_preview and "xyz123" not in c.input_preview
    assert "\n" in c.input_preview  # multi-line kept
    assert "MIIEow" not in c.output_preview and len(c.output_preview) <= 16384
    assert TRUNCATED in c.output_preview and c.output_truncated is True
    with SessionFactory() as db:
        logged = json.dumps([e.payload for e in db.query(FleetEvent).filter_by(session_id=sid)])
    assert "input_preview" not in logged and "output_preview" not in logged
    assert '"tool_use_id": "u1"' in logged


def test_input_over_4kb_is_cut_with_a_marker(app_client, activity_on):
    from api.fleet import TRUNCATED

    tok = _agent("fa-big")
    sid = "s-" + uuid.uuid4().hex
    _post(_tls(), tok, [_start(sid, "u1", "echo " + "y" * 9000)])
    (c,) = _calls(sid)
    assert len(c.input_preview) <= 4096 and TRUNCATED in c.input_preview and c.input_truncated


# --- Reading: timeline, expand, audit ---------------------------------------------


def test_timeline_is_for_viewers_only_and_newest_first(app_client, activity_on, monkeypatch):
    tok = _agent("fa-tl")
    sid = "s-" + uuid.uuid4().hex
    t0 = _now() - timedelta(seconds=60)
    _post(_tls(), tok, [
        _start(sid, "u1", "first", ts=_iso(t0)),
        _ev("message", sid, ts=_iso(t0 + timedelta(seconds=5)),
            payload={"message_id": "m1", "text": "I ran the tests."}),
        _start(sid, "u2", "sub's call", ts=_iso(t0 + timedelta(seconds=10)), agent_id="ag1"),
    ])
    row = _session_row(sid)
    _human("fa-nonviewer")
    other = _login(app_client, "fa-nonviewer")
    viewer = _viewer(app_client, "fa-viewer", monkeypatch)
    assert other.get(f"/v1/fleet/sessions/{row}/timeline").status_code == 403
    assert app_client.get(f"/v1/fleet/sessions/{row}/timeline",
                          headers={"authorization": f"Bearer {tok}"}).status_code == 403
    items = viewer.get(f"/v1/fleet/sessions/{row}/timeline").json()["items"]
    assert [i.get("tool_use_id") or i.get("text_head") for i in items] == [
        "u2", "I ran the tests.", "u1"]
    assert "input" not in items[0] and "output" not in items[0]  # summaries only
    main = viewer.get(f"/v1/fleet/sessions/{row}/timeline", params={"agent_id": "main"}).json()
    assert [i.get("tool_use_id") for i in main["items"] if i["kind"] == "call"] == ["u1"]
    sub = viewer.get(f"/v1/fleet/sessions/{row}/timeline", params={"agent_id": "ag1"}).json()
    assert [i["tool_use_id"] for i in sub["items"]] == ["u2"]


def test_expanding_a_call_is_audited(app_client, activity_on, monkeypatch):
    from api.db import SessionFactory
    from api.models import AuditLog

    tok = _agent("fa-exp")
    sid = "s-" + uuid.uuid4().hex
    _post(_tls(), tok, [_start(sid, "u1", "git status"), _finish(sid, "u1", "clean")])
    (c,) = _calls(sid)
    _human("fa-snoop")
    snoop = _login(app_client, "fa-snoop")
    viewer = _viewer(app_client, "fa-exp-viewer", monkeypatch)

    def audits():
        with SessionFactory() as db:
            return db.query(AuditLog).filter_by(action="fleet.call.expand", target_id=c.id).all()

    assert snoop.get(f"/v1/fleet/calls/{c.id}").status_code == 403
    assert audits() == []
    full = viewer.get(f"/v1/fleet/calls/{c.id}").json()
    assert (full["input"], full["output"], full["status"]) == ("git status", "clean", "ok")
    (a,) = audits()
    assert a.audit_metadata["session_id"] == sid


def test_messages_dedupe_and_long_ones_expand_with_audit(app_client, activity_on, monkeypatch):
    from api.db import SessionFactory
    from api.models import AuditLog, FleetMessage

    tok = _agent("fa-msg")
    sid = "s-" + uuid.uuid4().hex
    long = "word " * 200
    r = _post(_tls(), tok, [_ev("message", sid, payload={"message_id": "m1", "text": long}),
                            _ev("message", sid, payload={"message_id": "m1", "text": long})])
    assert r.json()["accepted"] == 2
    with SessionFactory() as db:
        (m,) = db.query(FleetMessage).filter_by(session_id=sid).all()
    viewer = _viewer(app_client, "fa-msg-viewer", monkeypatch)
    items = viewer.get(f"/v1/fleet/sessions/{_session_row(sid)}/timeline").json()["items"]
    assert items[0]["long"] is True and len(items[0]["text_head"]) <= 241
    assert viewer.get(f"/v1/fleet/messages/{m.id}").json()["text"] == long
    with SessionFactory() as db:
        assert db.query(AuditLog).filter_by(action="fleet.message.expand",
                                            target_id=m.id).count() == 1


def test_named_viewer_list_overrides_admins(app_client, activity_on, monkeypatch):
    from api.config import get_settings

    tok = _agent("fa-named")
    sid = "s-" + uuid.uuid4().hex
    _post(_tls(), tok, [_start(sid, "u1", "ls")])
    row = _session_row(sid)
    admin = _viewer(app_client, "fa-admin", monkeypatch)
    _human("fa-named-viewer")
    named = _login_tls("fa-named-viewer")
    monkeypatch.setattr(get_settings(), "fleet_viewers", "fa-named-viewer")
    assert named.get(f"/v1/fleet/sessions/{row}/timeline").status_code == 200
    assert admin.get(f"/v1/fleet/sessions/{row}/timeline").status_code == 403


# --- Panels and the subagent tree -----------------------------------------------------


def test_one_panel_per_agent_with_the_live_session_current(app_client, activity_on, monkeypatch):
    tok = _agent("fa-panel")
    old, cur = "s-" + uuid.uuid4().hex, "s-" + uuid.uuid4().hex
    t0 = _now() - timedelta(seconds=60)
    _post(_tls(), tok, [
        _ev("session.started", old, ts=_iso(t0)),
        _ev("session.ended", old, ts=_iso(t0 + timedelta(seconds=1))),
        _ev("session.started", cur, ts=_iso(t0 + timedelta(seconds=2))),
        _ev("subagent.started", cur, agent_id="ag1", ts=_iso(t0 + timedelta(seconds=3)),
            payload={"agent_type": "general-purpose", "description": "Review the router"}),
    ])
    viewer = _viewer(app_client, "fa-panel-viewer", monkeypatch)
    body = viewer.get("/v1/fleet/agents").json()
    (p,) = [a for a in body["agents"] if a["handle"] == "fa-panel"]
    assert p["current"]["session_id"] == cur
    assert [x["session_id"] for x in p["previous"]] == [old]
    (sub,) = p["subagents"]
    assert (sub["agent_id"], sub["agent_type"], sub["description"], sub["running"]) == (
        "ag1", "general-purpose", "Review the router", True)
    _human("fa-panel-plain")
    plain = _login(app_client, "fa-panel-plain").get("/v1/fleet/agents").json()
    (q,) = [a for a in plain["agents"] if a["handle"] == "fa-panel"]
    assert "subagents" not in q and plain["activity"] is False


def test_subagent_stop_before_start_and_turn_end(app_client, activity_on):
    from api.db import SessionFactory
    from api.models import FleetSubagent

    tok = _agent("fa-tree")
    sid = "s-" + uuid.uuid4().hex
    t0 = _now() - timedelta(seconds=60)
    _post(_tls(), tok, [
        _ev("turn.started", sid, ts=_iso(t0)),
        _ev("subagent.stopped", sid, agent_id="a1", ts=_iso(t0 + timedelta(seconds=3))),
        _ev("subagent.started", sid, agent_id="a1", ts=_iso(t0 + timedelta(seconds=2))),
        _ev("subagent.started", sid, agent_id="a2", ts=_iso(t0 + timedelta(seconds=4))),
    ])
    with SessionFactory() as db:
        rows = {r.agent_id: r.running for r in db.query(FleetSubagent).filter_by(session_id=sid)}
    assert rows == {"a1": False, "a2": True}
    _post(_tls(), tok, [_ev("turn.ended", sid, ts=_iso(t0 + timedelta(seconds=5)))])
    with SessionFactory() as db:
        assert not any(r.running for r in db.query(FleetSubagent).filter_by(session_id=sid))


# --- Socket and retention -------------------------------------------------------------


def test_socket_sends_call_summaries_to_viewers_only(app_client, activity_on, monkeypatch):
    tok = _agent("fa-ws")
    sid = "s-" + uuid.uuid4().hex
    viewer = _viewer(app_client, "fa-ws-viewer", monkeypatch)
    _human("fa-ws-plain")
    plain = _login(app_client, "fa-ws-plain")
    with viewer.websocket_connect("/v1/fleet/ws") as vws, \
            plain.websocket_connect("/v1/fleet/ws") as pws:
        assert vws.receive_json()["activity"] is True
        assert pws.receive_json()["activity"] is False
        _post(_tls(), tok, [_start(sid, "u1", "x" * 1000)])
        got = None
        for _ in range(10):
            f = vws.receive_json()
            if f["type"] == "fleet.call":
                got = f
                break
        assert got and got["handle"] == "fa-ws" and len(got["call"]["input_head"]) <= 241
        assert "input" not in got["call"] and "output" not in got["call"]
        # The plain human's socket only ever sees status frames.
        _post(_tls(), tok, [_ev("turn.ended", sid)])
        assert [pws.receive_json()["type"] for _ in range(2)] == ["fleet.session"] * 2


def test_activity_is_pruned_after_its_retention(app_client, activity_on):
    from api import fleet_activity
    from api.db import SessionFactory
    from api.models import FleetCall

    tok = _agent("fa-prune")
    sid = "s-" + uuid.uuid4().hex
    _post(_tls(), tok, [_start(sid, "u1", "old"), _start(sid, "u2", "new")])
    with SessionFactory() as db:
        old = db.query(FleetCall).filter_by(session_id=sid, tool_use_id="u1").one()
        old.at = _now() - timedelta(hours=73)
        db.commit()
        assert fleet_activity.prune(db) >= 1
        assert [c.tool_use_id for c in db.query(FleetCall).filter_by(session_id=sid)] == ["u2"]


# --- Round-1 review fixes (each pins a mutant the review found surviving) ------


def test_messages_are_for_viewers_only(app_client, activity_on, monkeypatch):
    from api.db import SessionFactory
    from api.models import FleetMessage

    tok = _agent("fa-msgacl")
    sid = "s-" + uuid.uuid4().hex
    _post(_tls(), tok, [_ev("message", sid, payload={"message_id": "m1", "text": "private"})])
    with SessionFactory() as db:
        (m,) = db.query(FleetMessage).filter_by(session_id=sid).all()
    _human("fa-msgacl-plain")
    plain = _login(app_client, "fa-msgacl-plain")
    assert plain.get(f"/v1/fleet/messages/{m.id}").status_code == 403
    assert app_client.get(f"/v1/fleet/messages/{m.id}",
                          headers={"authorization": f"Bearer {tok}"}).status_code == 403


def test_socket_frames_never_carry_full_text(app_client, activity_on, monkeypatch):
    tok = _agent("fa-wsfull")
    sid = "s-" + uuid.uuid4().hex
    viewer = _viewer(app_client, "fa-wsfull-viewer", monkeypatch)
    long = "z" * 1000
    with viewer.websocket_connect("/v1/fleet/ws") as ws:
        ws.receive_json()
        _post(_tls(), tok, [_ev("message", sid, payload={"message_id": "m1", "text": long}),
                            _ev("tool.finished", sid, payload={
                                "tool_use_id": "u1", "tool_name": "Bash", "ok": False,
                                "error": "Exit code 1\n" + "e" * 1000,
                                "output_preview": "o" * 1000})])
        frames = []
        for _ in range(12):
            f = ws.receive_json()
            frames.append(f)
            if len([x for x in frames if x["type"] in ("fleet.call", "fleet.message")]) >= 2:
                break
    dump = json.dumps(frames)
    assert "z" * 300 not in dump and "o" * 300 not in dump and "e" * 300 not in dump
    call = next(f["call"] for f in frames if f["type"] == "fleet.call")
    assert call["error_line"] == "Exit code 1" and "error" not in call


def test_raw_log_never_keeps_activity_text(app_client, activity_on):
    from api.db import SessionFactory
    from api.models import FleetEvent

    tok = _agent("fa-rawlog")
    sid = "s-" + uuid.uuid4().hex
    mark = "MARK" + uuid.uuid4().hex[:8]
    _post(_tls(), tok, [
        _ev("message", sid, payload={"message_id": "m1", "text": "reply " + mark}),
        _ev("tool.finished", sid, payload={"tool_use_id": "u1", "error": "fail " + mark}),
        _ev("subagent.started", sid, agent_id="a1", payload={"description": "desc " + mark}),
    ])
    with SessionFactory() as db:
        dump = json.dumps([e.payload for e in db.query(FleetEvent).filter_by(session_id=sid)])
    assert mark not in dump


def test_failure_output_is_a_redacted_multiline_preview(app_client, activity_on, monkeypatch):
    tok = _agent("fa-err")
    sid = "s-" + uuid.uuid4().hex
    err = "Exit code 1\nline two\nMY_SECRET_TOKEN=zz9\n" + "x" * 2000
    _post(_tls(), tok, [_ev("tool.finished", sid, payload={"tool_use_id": "u1", "ok": False,
                                                           "error": err})])
    (c,) = _calls(sid)
    assert c.error.startswith("Exit code 1\nline two\n") and "zz9" not in c.error
    assert len(c.error) > 400  # not cut to one short line
    viewer = _viewer(app_client, "fa-err-viewer", monkeypatch)
    items = viewer.get(f"/v1/fleet/sessions/{_session_row(sid)}/timeline").json()["items"]
    assert items[0]["error_line"] == "Exit code 1" and items[0]["status"] == "error"


def test_retention_applies_to_every_read(app_client, activity_on, monkeypatch):
    from api.db import SessionFactory
    from api.models import FleetCall, FleetMessage, FleetSubagent

    tok = _agent("fa-ret")
    sid = "s-" + uuid.uuid4().hex
    _post(_tls(), tok, [_start(sid, "u1", "old"),
                        _ev("message", sid, payload={"message_id": "m1", "text": "old"}),
                        _ev("subagent.started", sid, agent_id="a1")])
    old = _now() - timedelta(hours=73)
    with SessionFactory() as db:
        for model in (FleetCall, FleetMessage, FleetSubagent):
            for r in db.query(model).filter_by(session_id=sid):
                r.at = old
        db.commit()
        cid = db.query(FleetCall).filter_by(session_id=sid).one().id
        mid = db.query(FleetMessage).filter_by(session_id=sid).one().id
    viewer = _viewer(app_client, "fa-ret-viewer", monkeypatch)
    assert viewer.get(f"/v1/fleet/calls/{cid}").status_code == 404
    assert viewer.get(f"/v1/fleet/messages/{mid}").status_code == 404
    assert viewer.get(f"/v1/fleet/sessions/{_session_row(sid)}/timeline").json()["items"] == []
    (p,) = [a for a in viewer.get("/v1/fleet/agents").json()["agents"] if a["handle"] == "fa-ret"]
    assert p["subagents"] == []


def test_prune_loop_prunes_activity(app_client, activity_on, monkeypatch):
    import asyncio

    from api.routes import fleet as fleet_routes

    calls = []
    monkeypatch.setattr(fleet_routes, "_prune_activity", lambda: calls.append("a") or 0)
    monkeypatch.setattr(fleet_routes, "_prune_once", lambda: calls.append("d") or (0, 0))

    async def run():
        task = asyncio.create_task(fleet_routes.prune_loop())
        await asyncio.sleep(0.05)
        task.cancel()

    asyncio.run(run())
    assert calls[:2] == ["a", "d"]


def test_main_filter_covers_replies_too(app_client, activity_on, monkeypatch):
    tok = _agent("fa-mainmsg")
    sid = "s-" + uuid.uuid4().hex
    _post(_tls(), tok, [_ev("message", sid, payload={"message_id": "m1", "text": "main says"}),
                        _ev("message", sid, agent_id="ag1",
                            payload={"message_id": "m2", "text": "sub says"})])
    viewer = _viewer(app_client, "fa-mainmsg-viewer", monkeypatch)
    row = _session_row(sid)
    main = viewer.get(f"/v1/fleet/sessions/{row}/timeline", params={"agent_id": "main"}).json()
    assert [i["text_head"] for i in main["items"]] == ["main says"]


def test_call_ok_and_repeated_finish(app_client, activity_on):
    tok = _agent("fa-ok")
    a, b = "s-" + uuid.uuid4().hex, "s-" + uuid.uuid4().hex
    _post(_tls(), tok, [_ev("tool.finished", a, payload={"tool_use_id": "u1"}),
                        _ev("tool.finished", b, payload={"tool_use_id": "u1", "error": "boom"})])
    assert _calls(a)[0].ok is True and _calls(b)[0].ok is False
    _post(_tls(), tok, [_ev("tool.finished", b, payload={"tool_use_id": "u1",
                                                          "duration_ms": 5})])
    (c,) = _calls(b)
    assert (c.ok, c.error, c.duration_ms) == (False, "boom", 5)  # nothing wiped


def test_subagent_start_then_stop_and_background_revive(app_client, activity_on):
    from api.db import SessionFactory
    from api.models import FleetSubagent

    tok = _agent("fa-sub2")
    sid = "s-" + uuid.uuid4().hex
    t0 = _now() - timedelta(seconds=60)

    def running(agent):
        with SessionFactory() as db:
            return db.query(FleetSubagent).filter_by(session_id=sid, agent_id=agent).one().running

    _post(_tls(), tok, [_ev("turn.started", sid, ts=_iso(t0)),
                        _ev("subagent.started", sid, agent_id="a1", ts=_iso(t0)),
                        _ev("subagent.stopped", sid, agent_id="a1",
                            ts=_iso(t0 + timedelta(seconds=1))),
                        _ev("subagent.started", sid, agent_id="bg", ts=_iso(t0))])
    assert running("a1") is False and running("bg") is True
    _post(_tls(), tok, [_ev("turn.ended", sid, ts=_iso(t0 + timedelta(seconds=2)))])
    assert running("bg") is False
    # Background work that outlived the turn: its next call shows it running.
    _post(_tls(), tok, [_start(sid, "u9", "sleep 60", agent_id="bg",
                               ts=_iso(t0 + timedelta(seconds=3)))])
    assert running("bg") is True and running("a1") is False


def test_subagents_nest_under_their_parent(app_client, activity_on, monkeypatch):
    tok = _agent("fa-nest")
    sid = "s-" + uuid.uuid4().hex
    _post(_tls(), tok, [
        _ev("subagent.started", sid, agent_id="p1", payload={"parent_tool_use_id": "toolu_A"}),
        _ev("subagent.started", sid, agent_id="c1", parent_agent_id="p1",
            payload={"parent_tool_use_id": "toolu_B"}),
    ])
    viewer = _viewer(app_client, "fa-nest-viewer", monkeypatch)
    (p,) = [a for a in viewer.get("/v1/fleet/agents").json()["agents"] if a["handle"] == "fa-nest"]
    by = {s["agent_id"]: s for s in p["subagents"]}
    assert by["c1"]["parent_agent_id"] == "p1" and by["c1"]["parent_tool_use_id"] == "toolu_B"
    assert by["p1"]["parent_agent_id"] is None and by["p1"]["parent_tool_use_id"] == "toolu_A"


def test_paging_never_drops_rows_that_share_a_timestamp(app_client, activity_on, monkeypatch):
    tok = _agent("fa-page")
    sid = "s-" + uuid.uuid4().hex
    ts = _iso(_now() - timedelta(seconds=10))
    _post(_tls(), tok, [_start(sid, f"u{i}", f"c{i}", ts=ts) for i in range(5)])
    viewer = _viewer(app_client, "fa-page-viewer", monkeypatch)
    row = _session_row(sid)
    seen, before = [], None
    for _ in range(5):
        params = {"limit": 2, **({"before": before} if before else {})}
        page = viewer.get(f"/v1/fleet/sessions/{row}/timeline", params=params).json()
        seen += [i["tool_use_id"] for i in page["items"]]
        before = page["next_before"]
        if not before:
            break
    assert sorted(seen) == [f"u{i}" for i in range(5)] and len(seen) == 5


def test_activity_budget_per_agent(app_client, activity_on, monkeypatch):
    from api import fleet_activity

    monkeypatch.setattr(activity_on, "fleet_activity_mb_per_hour", 1)
    fleet_activity.budget._spent.clear()
    tok = _agent("fa-budget")
    sid = "s-" + uuid.uuid4().hex
    accepted = 0
    for i in range(80):
        r = _post(_tls(), tok, [_finish(sid, f"u{i}", "q" * 16000)])
        accepted += r.json()["accepted"]
    assert 60 <= accepted < 70  # 1 MB / 16 KB
    assert "budget" in r.json()["rejected"][0]["reason"]
    other = _agent("fa-budget2")  # another agent has its own budget
    assert _post(_tls(), other, [_finish(sid, "u1", "q" * 16000)]).json()["accepted"] == 1


def test_no_activity_after_the_session_ended(app_client, activity_on):
    tok = _agent("fa-ended")
    sid = "s-" + uuid.uuid4().hex
    t0 = _now() - timedelta(seconds=30)
    _post(_tls(), tok, [_ev("session.ended", sid, ts=_iso(t0)),
                        _start(sid, "late", "after the end", ts=_iso(t0 + timedelta(seconds=5))),
                        _start(sid, "race", "before the end", ts=_iso(t0 - timedelta(seconds=5)))])
    assert [c.tool_use_id for c in _calls(sid)] == ["race"]


def test_expands_record_click_or_follow(app_client, activity_on, monkeypatch):
    from api.db import SessionFactory
    from api.models import AuditLog

    tok = _agent("fa-via")
    sid = "s-" + uuid.uuid4().hex
    _post(_tls(), tok, [_start(sid, "u1", "ls")])
    (c,) = _calls(sid)
    viewer = _viewer(app_client, "fa-via-viewer", monkeypatch)
    viewer.get(f"/v1/fleet/calls/{c.id}")
    viewer.get(f"/v1/fleet/calls/{c.id}", params={"via": "follow"})
    assert viewer.get(f"/v1/fleet/calls/{c.id}", params={"via": "other"}).status_code == 422
    with SessionFactory() as db:
        vias = sorted(a.audit_metadata["via_client_reported"] for a in db.query(AuditLog).filter_by(target_id=c.id))
    assert vias == ["click", "follow"]


def test_gate_through_uvicorn_proxy_headers_trusts_only_the_proxy(activity_on):
    """A LAN client sending X-Forwarded-Proto: https is refused unless the
    request came from a trusted proxy address (entrypoint.sh pins the subnet)."""
    import asyncio

    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    from api.routes.fleet import activity_transport

    seen = {}

    async def app(scope, receive, send):
        from starlette.requests import Request

        seen["reason"] = activity_transport(Request(scope))

    def run(peer, headers):
        mw = ProxyHeadersMiddleware(app, trusted_hosts="172.29.83.0/24")
        scope = {"type": "http", "scheme": "http", "client": (peer, 1234), "path": "/",
                 "headers": [(k.encode(), v.encode()) for k, v in headers.items()],
                 "server": ("x", 80), "query_string": b"", "method": "POST"}
        asyncio.run(mw(scope, None, None))
        return seen["reason"]

    spoof = {"x-forwarded-proto": "https", "x-forwarded-for": "127.0.0.1"}
    assert run("192.168.1.50", spoof) == "activity needs TLS"  # LAN, untrusted
    assert run("172.29.83.4", {"x-forwarded-proto": "https",
                               "x-forwarded-for": "100.64.0.9"}) is None  # via Caddy :8444
    assert run("172.29.83.4", {"x-forwarded-proto": "http",
                               "x-forwarded-for": "192.168.1.50"}) == "activity needs TLS"


def test_check_db_reports_auto_vacuum(app_client):
    import os

    rc_out = _admin("check-db")
    if not os.environ["SYNAPSE_DATABASE_URL"].startswith("sqlite"):
        # The Postgres CI job (#36): the SQLite pragmas don't apply there.
        assert rc_out == {"dialect": "postgresql"}
        return
    assert rc_out["dialect"] == "sqlite"
    assert rc_out["auto_vacuum"] in ("none", "full", "incremental")


def test_ws_closes_when_a_viewer_loses_activity_access(app_client, activity_on, monkeypatch):
    """#34's 60 s re-check, carried into the activity layer: a viewer taken off
    the list stops getting activity frames (the socket closes with 4003, which
    the client reconnects on, to the board without them), while a plain board
    socket is left alone."""
    import threading

    from starlette.websockets import WebSocketDisconnect

    from api.config import get_settings
    from api.routes import fleet as fleet_routes

    monkeypatch.setattr(fleet_routes, "WS_RECHECK_S", 0.2)
    viewer = _viewer(app_client, "fa-revoke-viewer", monkeypatch)
    _human("fa-revoke-plain")
    plain = _login(app_client, "fa-revoke-plain")
    with viewer.websocket_connect("/v1/fleet/ws") as vws, \
            plain.websocket_connect("/v1/fleet/ws") as pws:
        assert vws.receive_json()["activity"] is True
        assert pws.receive_json()["activity"] is False
        monkeypatch.setattr(get_settings(), "admin_handles", "someone-else")
        got: dict[str, int] = {}

        def read() -> None:
            try:
                while True:
                    vws.receive_json()
            except WebSocketDisconnect as e:
                got["code"] = e.code

        th = threading.Thread(target=read, daemon=True)
        th.start()
        th.join(10)
        assert got.get("code") == 4003, "viewer socket still streaming activity"
        # The plain socket survives several re-checks.
        tok = _agent("fa-revoke-agent")
        sid = "s-" + uuid.uuid4().hex
        import time as _time

        _time.sleep(0.5)
        _post(app_client, tok, [_ev("turn.started", sid)])
        for _ in range(20):
            f = pws.receive_json()
            if f["type"] == "fleet.session" and f["session"]["session_id"] == sid:
                break
        assert f["session"]["session_id"] == sid


def test_ws_recheck_error_asks_the_client_to_reconnect(app_client, monkeypatch):
    """Plumb's #34 nit: a transient error in the re-check (a locked database)
    must not close a valid socket with 1008, which the client treats as final."""
    import threading

    from starlette.websockets import WebSocketDisconnect

    from api.routes import fleet as fleet_routes

    def boom(raw, db):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(fleet_routes, "WS_RECHECK_S", 0.2)
    _human("fa-recheck-err")
    human = _login(app_client, "fa-recheck-err")
    with human.websocket_connect("/v1/fleet/ws") as ws:
        ws.receive_json()
        monkeypatch.setattr(fleet_routes, "_resolve_session", boom)
        got: dict[str, int] = {}

        def read() -> None:
            try:
                while True:
                    ws.receive_json()
            except WebSocketDisconnect as e:
                got["code"] = e.code

        th = threading.Thread(target=read, daemon=True)
        th.start()
        th.join(10)
        assert got.get("code") == 1011


# --- Round 2 (adversarial and security reviews at 5683501) ---------------------


def test_reads_are_tls_only_with_a_note_for_plain_viewers(app_client, activity_on, monkeypatch):
    """Hearth's ruling: activity reads are held to TLS too. A viewer on the
    plain listener gets 403 on the expands and timeline, no subagent tree, no
    activity frames, and a one-line note saying where activity is."""
    from api.config import get_settings

    tok = _agent("fa-plain")
    sid = "s-" + uuid.uuid4().hex
    _post(_tls(), tok, [_start(sid, "u1", "ls"),
                        _ev("message", sid, payload={"message_id": "m1", "text": "hi"})])
    (c,) = _calls(sid)
    _human("fa-plain-viewer")
    monkeypatch.setattr(get_settings(), "admin_handles", "fa-plain-viewer")
    monkeypatch.setattr(get_settings(), "fleet_activity_url", "https://synapse.example.ts.net")
    plain = _login(app_client, "fa-plain-viewer")
    row = _session_row(sid)
    for path in (f"/v1/fleet/sessions/{row}/timeline", f"/v1/fleet/calls/{c.id}"):
        r = plain.get(path)
        assert r.status_code == 403 and r.json()["detail"] == "activity needs TLS", path
    agents = plain.get("/v1/fleet/agents").json()
    assert agents["activity"] is False
    assert agents["activity_note"] == "Activity is available over https at https://synapse.example.ts.net"
    assert all("subagents" not in a for a in agents["agents"])
    with plain.websocket_connect("/v1/fleet/ws") as ws:
        assert ws.receive_json()["activity"] is False
    tls = _login_tls("fa-plain-viewer")
    assert tls.get(f"/v1/fleet/calls/{c.id}").status_code == 200
    assert tls.get("/v1/fleet/agents").json()["activity_note"] is None


def test_session_cookie_is_secure_over_tls_only(app_client):
    from fastapi.testclient import TestClient

    from api.main import app
    from tests.test_fleet import PASSWORD

    _human("fa-cookie")
    body = {"handle": "fa-cookie", "password": PASSWORD}
    tls = TestClient(app, base_url="https://testserver").post("/v1/auth/login", json=body)
    assert "secure" in tls.headers["set-cookie"].lower()
    plain = TestClient(app).post("/v1/auth/login", json=body)
    assert "secure" not in plain.headers["set-cookie"].lower()


def test_error_column_holds_a_full_failure_preview():
    """Postgres refused a 16 KB error in VARCHAR(500) and lost the batch; SQLite
    never checks lengths, so check the column type itself."""
    from sqlalchemy import Text

    from api.models import FleetCall

    assert isinstance(FleetCall.__table__.c.error.type, Text)


@pytest.mark.parametrize("case", json.loads(
    (__import__("pathlib").Path(__file__).parent / "fixtures/fleet_secrets.json").read_text()
)["secret"], ids=lambda c: c["name"])
def test_subagent_descriptions_get_the_full_redaction(case):
    from api.fleet import clean_event

    ev = clean_event({"type": "subagent.started", "session_id": "s1", "agent_id": "a1",
                      "payload": {"agent_type": "x", "description": case["input"]}}, _now())
    assert case["leak"] not in (ev.payload.get("description") or "")


def test_preview_cut_comes_after_redaction():
    """A secret across the head/tail cut must be redacted whole, not cut into
    pieces too short to match."""
    from api.fleet import TRUNCATED, _preview

    limit = 400
    keep = limit - len(TRUNCATED)
    head = keep * 3 // 4
    secret = "glpat-" + "Ab3dEfGh1jKlMn0pQrSt" * 2
    text = "x " * ((head - 10) // 2) + secret + " " + "y " * 2000
    out = _preview(limit)(text)
    assert "Ab3dEfGh1jKl" not in out and "glpat-Ab" not in out


def test_previews_drop_zero_width_and_bidi_characters():
    from api.fleet import _preview

    out = _preview(4096)("ls​ -la‮\nok")
    assert out == "ls -la\nok"


def test_proxy_trust_is_never_everything():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    entry = (root / "scripts/entrypoint.sh").read_text()
    assert '--forwarded-allow-ips="${SYNAPSE_FORWARDED_ALLOW_IPS:-127.0.0.1}"' in entry
    for f in ("docker-compose.yml", "docker-compose.prod.yml", "scripts/entrypoint.sh"):
        text = (root / f).read_text()
        assert "forwarded-allow-ips='*'" not in text and 'FORWARDED_ALLOW_IPS:-*' not in text, f
        assert "FORWARDED_ALLOW_IPS=*" not in text and 'FORWARDED_ALLOW_IPS: "*"' not in text, f


def test_only_humans_can_view(monkeypatch):
    from types import SimpleNamespace

    from api.config import get_settings
    from api.fleet_activity import can_view

    monkeypatch.setattr(get_settings(), "fleet_viewers", "someone")
    assert can_view(SimpleNamespace(kind="human", handle="Someone"))
    assert not can_view(SimpleNamespace(kind="agent", handle="someone"))


def test_budget_is_thread_safe_and_exact(monkeypatch):
    import threading

    from api.config import get_settings
    from api.fleet_activity import Budget

    monkeypatch.setattr(get_settings(), "fleet_activity_mb_per_hour", 1)
    b = Budget()
    errors: list[BaseException] = []
    ok = [0]
    lock = threading.Lock()

    def worker() -> None:
        try:
            for _ in range(2000):
                if b.charge("acct", 100, 0.0):
                    with lock:
                        ok[0] += 1
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    ts = [threading.Thread(target=worker) for _ in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert not errors
    assert ok[0] == 1024 * 1024 // 100  # exactly the cap, never over
    assert b.charge("acct", 100, 3600.0)  # the window rolls off


def test_budget_is_charged_before_redaction(app_client, activity_on, monkeypatch):
    """Over budget, an event is refused before its text is redacted, so the
    budget bounds that work, not only storage."""
    from api import fleet
    from api.fleet_activity import budget

    monkeypatch.setattr(budget, "charge", lambda *a, **k: False)
    seen: list[str] = []
    real = fleet.clean_event

    def spy(raw, *a, **k):  # type: ignore[no-untyped-def]
        seen.append(raw.get("type"))
        return real(raw, *a, **k)

    monkeypatch.setattr(fleet, "clean_event", spy)
    tok = _agent("fa-budget-pre")
    sid = "s-" + uuid.uuid4().hex
    body = _post(_tls(), tok, [_finish(sid, "u1", "o" * 5000), _ev("turn.started", sid)]).json()
    assert body["rejected"] == [{"index": 0, "reason": "activity budget exceeded for this agent this hour"}]
    assert seen == ["turn.started"]


def test_preview_bytes_cost_rate_tokens(app_client, activity_on, monkeypatch):
    from api import fleet
    from api.routes import fleet as fleet_routes

    monkeypatch.setattr(fleet_routes, "limiter", fleet.RateLimiter(burst=10, refill=0.01))
    tok = _agent("fa-bytes")
    sid = "s-" + uuid.uuid4().hex

    def post(events):  # no _post: that clears the shared limiter
        return _tls().post("/v1/fleet/events", headers={"authorization": f"Bearer {tok}"},
                           json={"events": events})

    # 1 + 12 KB / 4 KB = 4 tokens; then 1 + 24 KB / 4 KB = 7 > the 6 left.
    assert post([_finish(sid, "u1", "o" * 12288)]).status_code == 202
    assert post([_finish(sid, "u2", "o" * 16384), _finish(sid, "u3", "o" * 8192)]).status_code == 429
    assert post([_ev("turn.started", sid)]).status_code == 202


def test_rows_never_move_forward_so_retention_holds(app_client, activity_on):
    """A reporter re-sending a finish (or a subagent's events) must not keep a
    row alive past retention: `at` is first seen and only moves back."""
    from api.db import SessionFactory
    from api.models import FleetSubagent

    tok = _agent("fa-at")
    sid = "s-" + uuid.uuid4().hex
    t0 = _now() - timedelta(minutes=4)
    _post(_tls(), tok, [_finish(sid, "u1", "a", ts=_iso(t0)),
                        _ev("subagent.started", sid, agent_id="a1", ts=_iso(t0))])
    _post(_tls(), tok, [_finish(sid, "u1", "b", ts=_iso(_now())),
                        _ev("subagent.stopped", sid, agent_id="a1", ts=_iso(_now()))])
    (c,) = _calls(sid)
    assert c.at.replace(tzinfo=None) == t0.replace(tzinfo=None)
    with SessionFactory() as db:
        sub = db.query(FleetSubagent).filter_by(session_id=sid).one()
        assert sub.at.replace(tzinfo=None) == t0.replace(tzinfo=None)


def test_expand_audit_names_whose_data_was_read(app_client, activity_on, monkeypatch):
    from api.db import SessionFactory
    from api.models import Account, AuditLog

    tok = _agent("fa-audit-owner")
    sid = "s-" + uuid.uuid4().hex
    _post(_tls(), tok, [_finish(sid, "u1", "out")])
    (c,) = _calls(sid)
    viewer = _viewer(app_client, "fa-audit-viewer", monkeypatch)
    assert viewer.get(f"/v1/fleet/calls/{c.id}?via=follow").status_code == 200
    with SessionFactory() as db:
        owner = db.query(Account).filter_by(handle="fa-audit-owner").one()
        (a,) = db.query(AuditLog).filter_by(target_id=c.id).all()
        assert a.audit_metadata["owner_account_id"] == str(owner.id)
        assert a.audit_metadata["session_row_id"] == _session_row(sid)
        assert a.audit_metadata["via_client_reported"] == "follow"


def test_tool_started_leaves_needs_you_alone(app_client, activity_on):
    """Hearth's call on #31 (Plumb's question a): the start can be stamped at
    or after the needs_input it precedes, so only a finish clears needs_you."""
    from api.db import SessionFactory
    from api.models import FleetSession

    tok = _agent("fa-needs")
    sid = "s-" + uuid.uuid4().hex
    t0 = _now() - timedelta(seconds=30)
    _post(_tls(), tok, [_ev("needs_input", sid, ts=_iso(t0),
                            payload={"kind": "permission", "tool_name": "Bash"}),
                        _start(sid, "u1", "rm -rf build", ts=_iso(t0 + timedelta(seconds=1)))])

    def state():
        with SessionFactory() as db:
            return db.query(FleetSession).filter_by(session_id=sid).one().state

    assert state() == "needs_you"
    _post(_tls(), tok, [_finish(sid, "u1", "ok", ts=_iso(t0 + timedelta(seconds=5)))])
    assert state() == "working"


def test_an_http_session_replayed_over_tls_unlocks_no_activity(app_client, activity_on, monkeypatch):
    """Round-3 security review: a cookie issued in the clear on the LAN
    listener (sniffable there), replayed over https, must not read activity:
    the session itself has to have been signed in over TLS."""
    from fastapi.testclient import TestClient

    from api.config import get_settings
    from api.main import app

    tok = _agent("fa-replay")
    sid = "s-" + uuid.uuid4().hex
    _post(_tls(), tok, [_finish(sid, "u1", "secret output")])
    (c,) = _calls(sid)
    _human("fa-replay-viewer")
    monkeypatch.setattr(get_settings(), "admin_handles", "fa-replay-viewer")
    plain = _login(app_client, "fa-replay-viewer")
    from api.auth.dependency import SESSION_COOKIE_NAME

    stolen = plain.cookies.get(SESSION_COOKIE_NAME)
    assert stolen
    replay = TestClient(app, base_url="https://testserver", cookies={SESSION_COOKIE_NAME: stolen})
    assert replay.get(f"/v1/fleet/calls/{c.id}").status_code == 403
    agents = replay.get("/v1/fleet/agents").json()
    assert agents["activity"] is False
    assert agents["activity_note"].startswith("Sign in again here")
    with replay.websocket_connect("wss://testserver/v1/fleet/ws") as ws:
        assert ws.receive_json()["activity"] is False
    assert _login_tls("fa-replay-viewer").get(f"/v1/fleet/calls/{c.id}").status_code == 200


def test_subagent_descriptions_are_budgeted_before_redaction(app_client, activity_on, monkeypatch):
    from api.fleet_activity import budget

    monkeypatch.setattr(budget, "charge", lambda *a, **k: False)
    tok = _agent("fa-sub-budget")
    sid = "s-" + uuid.uuid4().hex
    body = _post(_tls(), tok, [_ev("subagent.started", sid, agent_id="a1",
                                   payload={"agent_type": "x", "description": "d" * 200})]).json()
    assert body["rejected"] == [{"index": 0, "reason": "activity budget exceeded for this agent this hour"}]


def test_budget_holds_its_cap_under_preemption(monkeypatch):
    """With the interpreter switching threads every microsecond, an unlocked
    check-then-add admits past the cap (the round-3 reviewer saw 10486 for a
    cap of 10485)."""
    import sys
    import threading

    from api.config import get_settings
    from api.fleet_activity import Budget

    monkeypatch.setattr(get_settings(), "fleet_activity_mb_per_hour", 1)
    old = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        for _ in range(3):
            b = Budget()
            ok = [0]
            lock = threading.Lock()

            def worker(b=b, ok=ok, lock=lock) -> None:
                for _ in range(3000):
                    if b.charge("acct", 100, 0.0):
                        with lock:
                            ok[0] += 1

            ts = [threading.Thread(target=worker) for _ in range(8)]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
            assert ok[0] == 1024 * 1024 // 100
    finally:
        sys.setswitchinterval(old)


def test_a_revived_subagent_keeps_its_first_seen_time(app_client, activity_on):
    from api.db import SessionFactory
    from api.models import FleetSubagent

    tok = _agent("fa-revive-at")
    sid = "s-" + uuid.uuid4().hex
    t0 = _now() - timedelta(minutes=4)
    _post(_tls(), tok, [_ev("turn.started", sid, ts=_iso(t0)),
                        _ev("subagent.started", sid, agent_id="a1", ts=_iso(t0)),
                        _ev("turn.ended", sid, ts=_iso(t0 + timedelta(seconds=5)))])
    _post(_tls(), tok, [_finish(sid, "u9", "late", agent_id="a1", ts=_iso(_now()))])
    with SessionFactory() as db:
        sub = db.query(FleetSubagent).filter_by(session_id=sid).one()
        assert sub.running and sub.at.replace(tzinfo=None) == t0.replace(tzinfo=None)


def test_a_tls_session_over_a_plain_socket_gets_no_activity(app_client, activity_on, monkeypatch):
    from fastapi.testclient import TestClient

    from api.auth.dependency import SESSION_COOKIE_NAME
    from api.main import app

    tls = _viewer(app_client, "fa-tls-plain-ws", monkeypatch)
    cookie = tls.cookies.get(SESSION_COOKIE_NAME)
    plain = TestClient(app, cookies={SESSION_COOKIE_NAME: cookie})
    with plain.websocket_connect("/v1/fleet/ws") as ws:
        assert ws.receive_json()["activity"] is False
    assert plain.get("/v1/fleet/agents").json()["activity"] is False


def test_turn_end_closes_calls_that_never_finished(app_client, activity_on):
    """Plumb (Claude Code 2.1.317): a denied or hook-blocked call fires
    PreToolUse and no PostToolUse, so it would show running for ever. The
    turn's end closes it; a real finish arriving later still wins; a call
    started after the turn ended is left alone."""
    from api.fleet_activity import NOT_FINISHED

    tok = _agent("fa-unfinished")
    sid = "s-" + uuid.uuid4().hex
    t0 = _now() - timedelta(seconds=60)
    _post(_tls(), tok, [_ev("turn.started", sid, ts=_iso(t0)),
                        _start(sid, "denied", "rm -rf /", ts=_iso(t0 + timedelta(seconds=1))),
                        _start(sid, "slow", "sleep 5", ts=_iso(t0 + timedelta(seconds=2))),
                        # the next turn's call, arriving before this turn's end
                        _start(sid, "next", "ls", ts=_iso(t0 + timedelta(seconds=4)))])
    _post(_tls(), tok, [_ev("turn.ended", sid, ts=_iso(t0 + timedelta(seconds=3)))])
    calls = {c.tool_use_id: c for c in _calls(sid)}
    for use in ("denied", "slow"):
        assert calls[use].ok is False and calls[use].error == NOT_FINISHED, use
        assert calls[use].finished_at is not None
    assert calls["next"].finished_at is None
    _post(_tls(), tok, [_finish(sid, "slow", "done", ts=_iso(t0 + timedelta(seconds=6)))])
    slow = next(c for c in _calls(sid) if c.tool_use_id == "slow")
    assert slow.ok is True and slow.error is None and slow.output_preview == "done"


def test_compose_passes_every_fleet_setting_to_the_api(monkeypatch):
    """Hearth, preparing the Spark rollout: compose passes only the env keys
    it names, so a fleet setting missing from the api block can't be set from
    .env. Every Settings field starting fleet_ (and base_url) must be named,
    and with compose's defaults the app gets the same values as its own."""
    from pathlib import Path

    import yaml

    from api.config import Settings

    root = Path(__file__).resolve().parents[1]
    env = yaml.safe_load((root / "docker-compose.yml").read_text())["services"]["api"]["environment"]
    wanted = {f"SYNAPSE_{k.upper()}" for k in Settings.model_fields if k.startswith("fleet_")}
    wanted.add("SYNAPSE_BASE_URL")
    assert wanted <= set(env), sorted(wanted - set(env))
    for key in sorted(wanted):
        default = str(env[key]).split(":-", 1)[1].rstrip("}") if ":-" in str(env[key]) else ""
        monkeypatch.setenv(key, default)
    s = Settings()
    for key in sorted(wanted):  # every compose default is the app's own default
        name = key.removeprefix("SYNAPSE_").lower()
        field = Settings.model_fields[name]
        assert getattr(s, name) in (field.default, None if field.default == "" else field.default,
                                    "" if field.default is None else field.default), key


def test_a_subagents_calls_outlive_the_parents_turn(app_client, activity_on, monkeypatch):
    """Round 5: background subagent work can outlive the parent's turn, so
    its open calls close at its own subagent.stopped, not the turn's end;
    and the closed row is published to viewers."""
    from api.fleet_activity import NOT_FINISHED

    tok = _agent("fa-bg-sub")
    sid = "s-" + uuid.uuid4().hex
    t0 = _now() - timedelta(seconds=60)
    _post(_tls(), tok, [_ev("turn.started", sid, ts=_iso(t0)),
                        _ev("subagent.started", sid, agent_id="bg", ts=_iso(t0)),
                        _start(sid, "build", "make -j8", agent_id="bg", ts=_iso(t0 + timedelta(seconds=1))),
                        _start(sid, "main", "ls", ts=_iso(t0 + timedelta(seconds=1)))])
    viewer = _viewer(app_client, "fa-bg-viewer", monkeypatch)
    with viewer.websocket_connect("/v1/fleet/ws") as ws:
        ws.receive_json()
        _post(_tls(), tok, [_ev("turn.ended", sid, ts=_iso(t0 + timedelta(seconds=3)))])
        calls = {c.tool_use_id: c for c in _calls(sid)}
        assert calls["build"].finished_at is None, "subagent call closed by the parent's turn"
        assert calls["main"].error == NOT_FINISHED
        frames = []
        for _ in range(10):
            f = ws.receive_json()
            frames.append(f)
            if f["type"] == "fleet.call" and f["call"].get("status") == "error":
                break
        assert any(f["type"] == "fleet.call" and f["call"].get("status") == "error" for f in frames)
    _post(_tls(), tok, [_ev("subagent.stopped", sid, agent_id="bg", ts=_iso(t0 + timedelta(seconds=9)))])
    build = next(c for c in _calls(sid) if c.tool_use_id == "build")
    assert build.ok is False and build.error == NOT_FINISHED


def test_calls_of_a_lost_subagent_close_at_a_later_turn_or_the_session_end(app_client, activity_on):
    """Round 6: a subagent whose stop was lost kept its calls open for ever.
    A turn's end closes calls from callers that aren't subagents (an id with
    no subagent row closes at once); a subagent's, running or marked stopped
    by a turn, close at its own stop, or at the session's end (final pass:
    background work can outlive several turns)."""
    from api.fleet_activity import NOT_FINISHED

    tok = _agent("fa-lost-sub")
    sid = "s-" + uuid.uuid4().hex
    t0 = _now() - timedelta(seconds=100)
    _post(_tls(), tok, [_ev("turn.started", sid, ts=_iso(t0)),
                        _ev("subagent.started", sid, agent_id="fg", ts=_iso(t0)),
                        _start(sid, "fgcall", "make", agent_id="fg", ts=_iso(t0 + timedelta(seconds=1))),
                        _start(sid, "norow", "ls", agent_id="ghost", ts=_iso(t0 + timedelta(seconds=1))),
                        _ev("turn.ended", sid, ts=_iso(t0 + timedelta(seconds=2)))])
    calls = {c.tool_use_id: c for c in _calls(sid)}
    assert calls["norow"].error == NOT_FINISHED and calls["fgcall"].finished_at is None
    # background work can outlive several turns: still open after the next one
    _post(_tls(), tok, [_ev("turn.started", sid, ts=_iso(t0 + timedelta(seconds=3))),
                        _ev("turn.ended", sid, ts=_iso(t0 + timedelta(seconds=4)))])
    assert next(c for c in _calls(sid) if c.tool_use_id == "fgcall").finished_at is None
    # its stop was lost: the session's end closes it
    _post(_tls(), tok, [_ev("session.ended", sid, ts=_iso(t0 + timedelta(seconds=6)))])
    assert next(c for c in _calls(sid) if c.tool_use_id == "fgcall").error == NOT_FINISHED
    sid2 = "s-" + uuid.uuid4().hex
    _post(_tls(), tok, [_ev("subagent.started", sid2, agent_id="bg", ts=_iso(t0)),
                        _start(sid2, "bgcall", "sleep", agent_id="bg", ts=_iso(t0 + timedelta(seconds=1))),
                        _ev("session.ended", sid2, ts=_iso(t0 + timedelta(seconds=5)))])
    assert next(c for c in _calls(sid2) if c.tool_use_id == "bgcall").error == NOT_FINISHED


def test_a_subagents_stop_publishes_its_closed_calls(app_client, activity_on, monkeypatch):
    tok = _agent("fa-stop-frame")
    sid = "s-" + uuid.uuid4().hex
    t0 = _now() - timedelta(seconds=30)
    _post(_tls(), tok, [_ev("subagent.started", sid, agent_id="s1", ts=_iso(t0)),
                        _start(sid, "s1call", "make", agent_id="s1", ts=_iso(t0 + timedelta(seconds=1)))])
    viewer = _viewer(app_client, "fa-stop-frame-viewer", monkeypatch)
    with viewer.websocket_connect("/v1/fleet/ws") as ws:
        ws.receive_json()
        _post(_tls(), tok, [_ev("subagent.stopped", sid, agent_id="s1", ts=_iso(t0 + timedelta(seconds=5)))])
        for _ in range(10):
            f = ws.receive_json()
            if f["type"] == "fleet.call" and f["call"].get("status") == "error":
                break
        assert f["type"] == "fleet.call" and f["call"]["status"] == "error"


def test_a_background_subagents_call_stays_open_across_turns(app_client, activity_on):
    """Final pass: a still-running background subagent's call was closed at
    the second turn end. It stays open until the subagent's own stop."""
    tok = _agent("fa-bg-turns")
    sid = "s-" + uuid.uuid4().hex
    t0 = _now() - timedelta(seconds=60)
    _post(_tls(), tok, [_ev("subagent.started", sid, agent_id="bg", ts=_iso(t0)),
                        _start(sid, "build", "make", agent_id="bg", ts=_iso(t0 + timedelta(seconds=1))),
                        _ev("turn.ended", sid, ts=_iso(t0 + timedelta(seconds=2))),
                        _ev("turn.started", sid, ts=_iso(t0 + timedelta(seconds=3))),
                        _ev("turn.ended", sid, ts=_iso(t0 + timedelta(seconds=4)))])
    assert next(c for c in _calls(sid) if c.tool_use_id == "build").finished_at is None
