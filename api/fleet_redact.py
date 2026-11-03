"""Server-side redaction for Fleet activity previews (synapse#31).

The same pass the reporter runs: MS4CC's scrubber (vendored verbatim in
api/vendor/scrubber.py, sha256-pinned), then the extra rules below for shapes
it leaves on purpose because it was written for conversation text, not shell
commands and their output. Plumb's reporter-side redact.py is meant to carry
the same extras; when its sha256 is posted, this module is checked against it
through the shared fixtures in tests/fixtures/fleet_secrets.json.

Every rule is bounded, so a 64 KB preview can't make one go quadratic.
"""

from __future__ import annotations

# ruff: noqa: E501  (the patterns read best on one line each)

import re

from api.vendor.scrubber import scrub

_R = "[REDACTED-SECRET]"

EXTRA: list[tuple[re.Pattern[str], str]] = [
    # Any Authorization / Proxy-Authorization header value, whatever the scheme
    # (scrub() only handles Bearer).
    (re.compile(r"(?im)\b((?:proxy-)?authorization[ \t]{0,8}:[ \t]{0,8})[^\r\n]{1,4096}"), r"\1" + _R),
    # Cookie headers and x-*-key / x-*-token headers.
    (re.compile(r"(?im)\b((?:set-)?cookie[ \t]{0,8}:[ \t]{0,8})[^\r\n]{1,4096}"), r"\1" + _R),
    (re.compile(r"(?im)(?<![A-Za-z0-9-])(x-[a-z0-9-]{0,40}(?:key|token|secret|auth)[ \t]{0,8}:[ \t]{0,8})[^\r\n]{1,4096}"), r"\1" + _R),
    # .env-style NAME=value or NAME: value where NAME contains SECRET, TOKEN,
    # KEY, PASS or PWD, at any value length (scrub() has a length floor).
    (re.compile(r"(?<![A-Za-z0-9_])((?:export[ \t]{1,8})?[A-Z0-9_]{0,64}(?:SECRET|TOKEN|KEY|PASS|PWD)[A-Z0-9_]{0,64}[ \t]{0,8}[=:][ \t]{0,8}[\"']?)(?!\[REDACTED)[^\s\"']{1,4096}"), r"\1" + _R),
    # The same names in lower case, as compound keys (db_password=, secret_key_base:).
    (re.compile(r"(?i)(?<![A-Za-z0-9_])([a-z0-9]{1,32}_(?:password|passwd|secret|token|key)(?:_[a-z0-9]{1,32}){0,3}[ \t]{0,8}[=:][ \t]{0,8}[\"']?)(?!\[REDACTED)[^\s\"']{1,4096}"), r"\1" + _R),
    # kubeconfig and similar: client-key-data:, token-data:, *-secret-data:.
    (re.compile(r"(?im)(?<![A-Za-z0-9-])([a-z-]{0,40}(?:key|token|secret|password|cert)[a-z-]{0,20}-data[ \t]{0,8}:[ \t]{0,8})\S{1,65536}"), r"\1" + _R),
    # Space-separated CLI secrets scrub() doesn't cover: -p after sshpass /
    # docker login, --password-stdin excluded.
    (re.compile(r"(?i)(\b(?:sshpass|docker[ \t]{1,8}login|htpasswd)\b[^\n]{0,120}?[ \t]-p[ \t]{1,8})([^\s'\"]{3,256})"), r"\1" + _R),
    # Lines of base64 that look like a key body (PEM content without its BEGIN
    # line, e.g. a slice of a key file): 60 to 76 base64 characters alone on a
    # line, including / and +.
    (re.compile(r"(?m)^[ \t]{0,8}[A-Za-z0-9+/]{60,76}={0,2}[ \t]{0,8}$"), "[REDACTED-KEY-MATERIAL]"),
    # GitLab, Stripe restricted/webhook, Slack webhooks, Sentry DSN keys.
    (re.compile(r"(?<![A-Za-z0-9])glpat-[A-Za-z0-9_\-]{20,64}"), "[REDACTED-GITLAB-TOKEN]"),
    (re.compile(r"(?<![A-Za-z0-9])(?:rk|whsec|pk)_(?:live|test)?_?[A-Za-z0-9]{16,128}"), "[REDACTED-STRIPE-KEY]"),
    (re.compile(r"https://hooks\.slack\.com/services/[A-Za-z0-9/]{20,200}"), "[REDACTED-SLACK-WEBHOOK]"),
    (re.compile(r"(?i)(AccountKey=)[A-Za-z0-9+/=]{20,256}"), r"\1" + _R),
]


_END_KEY = re.compile(r"-----END [A-Z ]{0,40}PRIVATE KEY-----")
_B64_LINE = re.compile(r"[ \t]{0,8}[A-Za-z0-9+/=]{4,76}[ \t]{0,8}")


def _key_tail(text: str) -> str:
    """Key material left above an END ... PRIVATE KEY line whose BEGIN line was
    cut off (a slice of a key file, or a preview's head/tail cut). Walks back
    line by line from each END line, so it stays linear."""
    if "PRIVATE KEY-----" not in text:
        return text
    lines = text.split("\n")
    for i, line in enumerate(lines):
        m = _END_KEY.search(line)
        if not m:
            continue
        lines[i] = "[REDACTED-PRIVATE-KEY]" + line[m.end():]
        j = i - 1
        while j >= 0 and i - j <= 200 and _B64_LINE.fullmatch(lines[j]):
            lines[j] = "[REDACTED-PRIVATE-KEY]"
            j -= 1
    return "\n".join(lines)


def redact_preview(text: str) -> str:
    """scrub(), then the extras. Irreversible; never raises on a str."""
    text = scrub(text)
    for pattern, repl in EXTRA:
        text = pattern.sub(repl, text)
    return _key_tail(text)
