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
]


@pytest.mark.parametrize("text", ADVERSARIAL, ids=lambda t: repr(t[:12]))
def test_no_rule_is_slow_on_64kb(text):
    t = time.perf_counter()
    redact_preview(text)
    assert time.perf_counter() - t < 0.5  # linear rules take tens of ms here
