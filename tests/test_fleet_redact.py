"""Server-side redaction of Fleet activity previews (synapse#31): the vendored
MS4CC scrubber is pinned, the shared fixtures pass, and no rule goes slow."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

import pytest

from api.fleet_redact import redact_preview

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = json.loads((ROOT / "tests/fixtures/fleet_secrets.json").read_text())

# MS4CC main 5541eb1, orchestrator/hooks/scrubber.py (last changed 0b3a52d).
SCRUBBER_SHA256 = "7fb80e047285eb9b743fd445f225053d2a0f4acd44d53971ad7ec63589e74972"


def test_vendored_scrubber_is_the_pinned_file():
    digest = hashlib.sha256((ROOT / "api/vendor/scrubber.py").read_bytes()).hexdigest()
    assert digest == SCRUBBER_SHA256, "scrubber.py drifted from the pinned MS4CC copy"


@pytest.mark.parametrize("case", FIXTURES["secret"], ids=lambda c: c["name"])
def test_secret_shapes_are_redacted(case):
    assert case["leak"] not in redact_preview(case["input"])


@pytest.mark.parametrize("case", FIXTURES["safe"], ids=lambda c: c["name"])
def test_ordinary_output_survives(case):
    assert redact_preview(case["input"]) == case["input"]


ADVERSARIAL = [
    "eyJ" * 21000,
    "A" * 64000,
    "a1/" * 20000,
    "KEY=" * 16000,
    "-----BEGIN RSA PRIVATE KEY-----\n" * 2000,
    ("Q" * 64 + "\n") * 900,
    ("Q" * 64 + "\n") * 900 + "-----END RSA PRIVATE KEY-----",
    "-----END RSA PRIVATE KEY-----\n" * 2000,
    "x-" * 30000 + ":",
    "_password=" * 6000,
    "authorization: " * 4000,
    "curl -u a:" * 6000,
    ("ab\n") * 20000,
    # Round 2: many distinct key=value secrets, which made the vendored
    # scrubber re-scan the text once per value (2.9 s at 64 KB), and the new rules.
    "".join(f"DB_PASS={i:012x}{i * 7919:08x}\n" for i in range(2600)),
    " ".join(f"A_PASS={i:06x}" for i in range(4600)),
    "machine x " * 6000,
    "password " * 7000,
    ":1:" * 20000,
    "?sig=" * 12000,
    "redis-cli -a " * 4500,
    "curl --user " * 5000,
    "mysql -p'" * 7000,
    "token: " * 9000,
    ("  k: v\n" * 8000) + "kind: Secret\ndata:\n",
    "kind: Secret\ndata:\n" + ("  k: " + "v" * 60 + "\n") * 900,
    "Ab1" * 21000,
    # Round 3 rules.
    "htpasswd -b " * 5000,
    "openssl -passout pass:" * 2800,
    "openssl -k " * 5800,
    "echo 'x' | " * 5800,
    '{"password": "' * 4500,
    "PrivateKey = " * 5000,
    "kind: Secret\ndata:\n" + "  .x: |\n" * 8000,
    "kind: Secret\n---\n" * 4000,
    "=" + "Ab1/" * 16000,
]


@pytest.mark.parametrize("text", ADVERSARIAL, ids=lambda t: repr(t[:12]))
def test_no_rule_is_slow_on_64kb(text):
    t = time.perf_counter()
    redact_preview(text)
    assert time.perf_counter() - t < 0.5  # linear rules take tens of ms here


def test_a_secret_found_in_one_chunk_is_redacted_in_another():
    """The scrubber runs per chunk to stay linear; a value it found by its key
    (password=...) is still removed where it repeats bare, chunks later."""
    from api import fleet_redact

    value = "Zq7Wx3Vb9Nm2Lk5Jh8"
    text = f"password={value}\n" + "ordinary output line\n" * 400 + f"echo {value}\n"
    assert len(text) > 4 * fleet_redact._CHUNK
    assert value not in redact_preview(text)


# Round 3 (security review at 0dd221c): context split across a chunk cut.
SEAM_CASES = [
    ("python dict", "{'password': 'Zq7Wx3Vb9Nm2Lk5'}", "Zq7Wx3Vb9Nm2Lk5"),
    ("cli flag", "--password Zq7Wx3Vb9Nm2Lk5 ", "Zq7Wx3Vb9Nm2Lk5"),
    ("url userinfo", "\"postgres://app:Zq7Wx3Vb9Nm2Lk5@db.local/x\"", "Zq7Wx3Vb9Nm2Lk5"),
]


@pytest.mark.parametrize("name,secret,leak", SEAM_CASES, ids=[c[0] for c in SEAM_CASES])
def test_a_secret_across_a_chunk_cut_is_still_redacted(name, secret, leak):
    from api import fleet_redact

    words = "lorem ipsum dolor sit amet " * 200
    minified = "a" * 3000
    for filler in (words, minified):
        for at in range(fleet_redact._CHUNK - 40, fleet_redact._CHUNK + 8):
            text = filler[:at] + secret + filler[:600]
            assert leak not in redact_preview(text), (name, at, filler[:5])


def test_a_json_escaped_private_key_is_redacted_whole():
    body = "\\n".join(("MIIEvQIBADANBgkqhkiG9w0BAQEFAASC" + "ab/cd+ef" * 4)[:64] for _ in range(26))
    sa = ('{"type": "service_account", "private_key": "-----BEGIN PRIVATE KEY-----\\n'
          + body + '\\n-----END PRIVATE KEY-----\\n", "client_email": "x@y"}')
    for pad in (0, 300, 700, 1000):
        out = redact_preview("z " * pad + sa)
        assert "MIIEvQIBADANBgkq" not in out and "ab/cd+ef" not in out, pad


def test_found_values_are_removed_everywhere_not_just_the_first_32():
    head = "\n".join(f"DB{i}_PASSWORD=val{i}xq{i * 37}" for i in range(40))
    text = head + "\n" + "filler line\n" * 300 + " ".join(f"val{i}xq{i * 37}" for i in range(40))
    out = redact_preview(text)
    assert not [i for i in range(40) if f"val{i}xq{i * 37}" in out]


def test_pem_pass_takes_whole_blocks_and_stays_linear():
    """The whole-text pass that runs before chunking (a key block is longer
    than a chunk): BEGIN to END when there is one, else BEGIN and the key
    material after it, raw or JSON-escaped."""
    from api.fleet_redact import _pem_blocks

    body = "\\n".join(["QUJDQUJDQUJDQUJDQUJDQUJDQUJDQUJD"] * 40)
    for block in (f"-----BEGIN PRIVATE KEY-----\\n{body}\\n-----END PRIVATE KEY-----",
                  f"-----BEGIN RSA PRIVATE KEY-----\nProc-Type: 4,ENCRYPTED\n{body}\n-----END RSA PRIVATE KEY-----",
                  f"-----BEGIN EC PRIVATE KEY-----\\n{body}"):
        out = _pem_blocks('{"k": "' + block + '", "next": "kept"}')
        assert "QUJD" not in out and "ENCRYPTED" not in out and '"next": "kept"' in out, out[:80]
    for text in ("-----BEGIN PRIVATE KEY-----" * 2400, "-----END PRIVATE KEY-----" * 2600,
                 ("-----BEGIN PRIVATE KEY-----x-----END PRIVATE KEY-----") * 1200):
        t = time.perf_counter()
        _pem_blocks(text)
        assert time.perf_counter() - t < 0.2


def test_a_configmap_beside_a_secret_keeps_its_values():
    text = ("apiVersion: v1\nkind: ConfigMap\ndata:\n  app.conf: listen 8080\n---\n"
            "apiVersion: v1\nkind: Secret\ndata:\n  app.conf: c2VjcmV0dmFsdWU=\n")
    out = redact_preview(text)
    assert "listen 8080" in out and "c2VjcmV0dmFsdWU" not in out


def test_a_punctuated_secret_is_removed_in_later_chunks_too():
    """Values with punctuation take the per-value path in _propagate."""
    value = "Zq7-Wx3.Vb9!Nm2Lk"
    text = f"password={value}\n" + "ordinary output line\n" * 400 + f"echo {value} done\n"
    assert value not in redact_preview(text)


@pytest.mark.parametrize(
    "case", [c for c in FIXTURES["secret"] if "\n" not in c["input"]], ids=lambda c: c["name"])
def test_every_one_line_fixture_survives_a_hard_cut_through_it(case):
    """Plumb's round-4 seam test: each one-line fixture in whitespace-free
    text, with the 1 KB hard cut at its start, middle and end."""
    from api import fleet_redact

    s = case["input"]
    for k in (1, len(s) // 2, max(1, len(s) - 8)):
        text = "," * (fleet_redact._CHUNK - k) + s + "," * 1200
        assert case["leak"] not in redact_preview(text), (case["name"], k)
