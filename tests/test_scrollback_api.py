"""synapse#15: GET /v1/messages?before= pages backwards through a channel.

Runs the real app against a throwaway SQLite file. The database URL must be set
before any api.* module that reads settings is imported, so this module sets it
first and imports the app inside a fixture.
"""

from __future__ import annotations

import io
import json
import os
import tempfile
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone

import pytest

_TMP = tempfile.mkdtemp(prefix="synapse-scrollback-")
os.environ["SYNAPSE_DATABASE_URL"] = f"sqlite:///{_TMP}/test.db"

TOTAL = 230


def _admin(*argv: str) -> dict:
    from api import admin

    buf = io.StringIO()
    with redirect_stdout(buf):
        assert admin.main(list(argv)) == 0
    out = buf.getvalue().strip()
    return json.loads(out) if out.startswith("{") else {}


@pytest.fixture(scope="module")
def client_and_token():
    from fastapi.testclient import TestClient

    from api.db import SessionFactory
    from api.main import app
    from api.models import Message

    _admin("init")
    _admin("add-account", "--kind", "agent", "--handle", "sb-poster")
    _admin("seed-channel", "sb", "SB")
    _admin("add-member", "sb-poster", "sb")
    token = _admin("issue-token", "--account", "sb-poster", "--scopes", "channel:sb:read,channel:sb:post")["token"]
    client = TestClient(app)
    for i in range(TOTAL):
        r = client.post(
            "/v1/messages",
            headers={"authorization": f"Bearer {token}"},
            json={"channel": "sb", "body": f"m{i:03d}", "body_format": "plaintext"},
        )
        assert r.status_code == 201, r.text
    # Force timestamp ties so the id tie-break is exercised: every group of 3
    # consecutive messages shares one created_at.
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    with SessionFactory() as s:
        rows = s.query(Message).order_by(Message.created_at, Message.id).all()
        for i, m in enumerate(rows):
            m.created_at = base + timedelta(seconds=i // 3)
        s.commit()
    return client, token


def _get(client, token, **params):
    r = client.get("/v1/messages", params={"channel": "sb", **params}, headers={"authorization": f"Bearer {token}"})
    return r


def test_before_pages_back_to_the_first_message_without_gaps_or_repeats(client_and_token):
    client, token = client_and_token
    first = _get(client, token, order="desc", limit=50).json()
    seen = [m["id"] for m in first["messages"]]
    cursor = first["next_cursor"]
    pages = 1
    while cursor:
        page = _get(client, token, order="desc", limit=50, before=cursor).json()
        seen.extend(m["id"] for m in page["messages"])
        cursor = page["next_cursor"]
        pages += 1
        assert pages < 20, "paging did not terminate"
    assert len(seen) == TOTAL
    assert len(set(seen)) == TOTAL, "a message was returned twice"
    # Newest-first across all pages equals the full channel in desc order.
    everything = _get(client, token, order="desc", limit=200).json()["messages"]
    rest = _get(client, token, order="desc", limit=200, before=_get(client, token, order="desc", limit=200).json()["next_cursor"]).json()["messages"]
    assert seen == [m["id"] for m in everything + rest]


def test_before_is_strictly_older(client_and_token):
    client, token = client_and_token
    page = _get(client, token, order="desc", limit=10).json()
    boundary = page["messages"][-1]
    older = _get(client, token, order="desc", limit=10, before=page["next_cursor"]).json()["messages"]
    assert boundary["id"] not in {m["id"] for m in older}
    assert all((m["created_at"], m["id"]) < (boundary["created_at"], boundary["id"]) for m in older)


def test_last_page_has_no_next_cursor(client_and_token):
    client, token = client_and_token
    oldest_two = _get(client, token, order="asc", limit=2).json()["messages"]
    from api.cursors import encode_cursor

    ts = datetime.fromisoformat(oldest_two[1]["created_at"])
    import uuid

    cur = encode_cursor(ts, uuid.UUID(oldest_two[1]["id"]))
    page = _get(client, token, order="desc", limit=50, before=cur).json()
    assert [m["id"] for m in page["messages"]] == [oldest_two[0]["id"]]
    assert page["next_cursor"] is None


def test_invalid_before_cursor_is_400(client_and_token):
    client, token = client_and_token
    assert _get(client, token, before="not-a-cursor").status_code == 400


def test_since_still_polls_forward(client_and_token):
    client, token = client_and_token
    # Messages share created_at in threes and ids are random, so the order
    # inside a tie is by id, not by body (#32). Compare against the API's own
    # (created_at, id) order instead of a body name.
    everything = _get(client, token, order="asc", limit=200).json()["messages"]
    first = _get(client, token, order="asc", limit=5).json()
    nxt = _get(client, token, order="asc", limit=5, since=first["head_cursor"]).json()["messages"]
    assert [m["id"] for m in first["messages"]] == [m["id"] for m in everything[:5]]
    assert [m["id"] for m in nxt] == [m["id"] for m in everything[5:10]]
