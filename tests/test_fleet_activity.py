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


def _viewer(app_client, handle, monkeypatch):
    from api.config import get_settings

    _human(handle)
    monkeypatch.setattr(get_settings(), "admin_handles", handle)
    return _login(app_client, handle)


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

    req = SimpleNamespace(url=SimpleNamespace(scheme="http"),
                          client=SimpleNamespace(host="127.0.0.1"))
    assert activity_transport(req) is None
    req.client.host = "::1"
    assert activity_transport(req) is None
    for host in ("10.1.2.3", "testclient", "", "127.0.0.1.evil"):
        req.client.host = host
        assert activity_transport(req) == "activity needs TLS", host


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
    named = _login(app_client, "fa-named-viewer")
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
        vias = sorted(a.audit_metadata["via"] for a in db.query(AuditLog).filter_by(target_id=c.id))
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
    rc_out = _admin("check-db")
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
