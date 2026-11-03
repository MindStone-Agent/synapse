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
    assert [x["index"] for x in body["rejected"]] == [0, 2]
    assert all("off" in x["reason"] for x in body["rejected"])
    assert _calls(sid) == []  # the finish still counted for status, as a plain tool event
    from api.db import SessionFactory
    from api.models import FleetEvent, FleetSession, FleetSubagent

    with SessionFactory() as db:
        assert db.query(FleetSession).filter_by(session_id=sid).one().last_tool == "Bash"
        sub = db.query(FleetSubagent).filter_by(session_id=sid).one()
        assert sub.description is None
        assert "secret plan" not in json.dumps(
            [e.payload for e in db.query(FleetEvent).filter_by(session_id=sid)])


def test_activity_needs_tls_or_loopback(app_client, activity_on):
    tok = _agent("fa-tls")
    sid = "s-" + uuid.uuid4().hex
    # TestClient's peer is "testclient", not loopback, and this is plain http.
    r = _post(app_client, tok, [_start(sid, "u1", "ls")])
    assert r.json()["rejected"][0]["reason"] == "activity needs TLS or loopback"
    assert _post(_tls(), tok, [_start(sid, "u1", "ls")]).json()["accepted"] == 1


def test_loopback_without_tls_is_allowed(app_client, activity_on):
    from types import SimpleNamespace

    from api.routes.fleet import activity_transport

    req = SimpleNamespace(url=SimpleNamespace(scheme="http"),
                          client=SimpleNamespace(host="127.0.0.1"))
    assert activity_transport(req) is None
    req.client.host = "10.1.2.3"
    assert activity_transport(req) == "activity needs TLS or loopback"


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
    assert p["subagents"] == [{"agent_id": "ag1", "session_id": cur,
                               "agent_type": "general-purpose",
                               "description": "Review the router", "running": True,
                               "started_at": p["subagents"][0]["started_at"], "stopped_at": None}]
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
