"""Server-side redaction for Fleet activity previews (synapse#31).

The same pass the reporter runs: MS4CC's scrubber (vendored verbatim in
api/vendor/scrubber.py, sha256-pinned), then the extra rules below for shapes
it leaves on purpose because it was written for conversation text, not shell
commands and their output. Plumb's reporter-side redact.py is meant to carry
the same extras; when its sha256 is posted, this module is checked against it
through the shared fixtures in tests/fixtures/fleet_secrets.json.

Every EXTRA rule is bounded. The scrubber isn't on its own: after its
key=value pass it re-scans the whole text once per secret value it found, so
64 KB of distinct NAME=value lines cost 1.5 to 2.9 s (round-2 review). It
stays verbatim (it's pinned), so this module bounds it from outside: it runs
on chunks of at most _CHUNK characters, cut at a line break where there is
one, and the cross-chunk part of that re-scan (a secret found in one chunk,
repeated bare in another) is done here, once over the whole text, for the
longest _PROPAGATE_MAX values. The EXTRA rules then run over the rejoined
whole text, so a NAME = value split across a cut is still caught.
"""

from __future__ import annotations

# ruff: noqa: E501  (the patterns read best on one line each)
import re

from api.vendor.scrubber import _propagatable, scrub_collect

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
    (re.compile(r"(?<![A-Za-z0-9])(?:sk|rk|whsec|pk)_(?:live|test)?_?[A-Za-z0-9]{16,256}"), "[REDACTED-STRIPE-KEY]"),
    (re.compile(r"https://hooks\.slack\.com/services/[A-Za-z0-9/]{20,200}"), "[REDACTED-SLACK-WEBHOOK]"),
    (re.compile(r"(?i)(AccountKey=)[A-Za-z0-9+/=]{20,256}"), r"\1" + _R),
    # Round-2 security review: shapes that got through.
    # Google OAuth access and refresh tokens; Vault tokens; Slack app tokens;
    # Databricks; Discord webhooks.
    (re.compile(r"(?<![A-Za-z0-9])ya29\.[A-Za-z0-9_\-]{20,2048}"), "[REDACTED-GOOGLE-TOKEN]"),
    (re.compile(r"(?<![A-Za-z0-9/])1//[A-Za-z0-9_\-]{20,512}"), "[REDACTED-GOOGLE-TOKEN]"),
    (re.compile(r"(?<![A-Za-z0-9])hv[sbr]\.[A-Za-z0-9_\-]{20,512}"), "[REDACTED-VAULT-TOKEN]"),
    (re.compile(r"(?<![A-Za-z0-9])xapp-[0-9A-Za-z\-]{10,256}"), "[REDACTED-SLACK-TOKEN]"),
    (re.compile(r"(?<![A-Za-z0-9])dapi[0-9a-f]{32}(?:-[0-9]{1,3})?"), "[REDACTED-DATABRICKS-TOKEN]"),
    (re.compile(r"https://(?:canary\.|ptb\.)?discord(?:app)?\.com/api/webhooks/[0-9]{5,30}/[A-Za-z0-9_\-]{20,128}"), "[REDACTED-DISCORD-WEBHOOK]"),
    # Signed URLs: Azure SAS sig=, AWS presigned signature and session token.
    (re.compile(r"(?i)([?&]sig=)[A-Za-z0-9%+/=]{16,512}"), r"\1" + _R),
    (re.compile(r"(?i)([?&]X-Amz-(?:Signature|Security-Token|Credential)=)[^&\s\"'<>]{8,4096}"), r"\1" + _R),
    # CLI passwords: redis-cli -a, curl -u/--user user:pass, mysql -p'quoted'.
    (re.compile(r"(\bredis-cli\b[^\n]{0,160}?[ \t]-a[ \t]{1,8})([^\s'\"]{1,256})"), r"\1" + _R),
    (re.compile(r"(\bcurl\b[^\n]{0,200}?[ \t](?:-u|--user)(?:[ \t]{1,8}|=)['\"]?[^\s:'\"]{1,128}:)([^\s'\"]{1,256})"), r"\1" + _R),
    (re.compile(r"(\bmysql(?:dump|admin)?\b[^\n]{0,200}?[ \t]-p)(['\"])[^'\"\n]{1,256}\2"), r"\1\2" + _R + r"\2"),
    # .netrc password lines and .pgpass lines (host:port:db:user:password).
    (re.compile(r"(?im)((?:^|\bmachine[ \t]+\S{1,253}[^\n]{0,200}?)[ \t]*\bpassword[ \t]+)(?![:=])(?!\[REDACTED)\S{1,256}"), r"\1" + _R),
    (re.compile(r"(?m)^([^:\s]{1,253}:(?:[0-9]{1,5}|\*):[^:\s]{1,128}:[^:\s]{1,128}:)(?!\[REDACTED)\S{1,256}$"), r"\1" + _R),
    # YAML/INI keys at the start of a line, any value length (token: abc), and
    # an unquoted multi-word password. Type names (password: string) survive.
    (re.compile(r"(?im)^([ \t]{0,32}-?[ \t]{0,4}(?:token|secret|password|passwd|api[_-]?key|access[_-]?key|private[_-]?key)[ \t]{0,8}:[ \t]{0,8}['\"]?)(?!\[REDACTED)(?!(?:string|str|int|number|bool|boolean|null|none|any|unknown|undefined|optional|true|false)\b)[^\s'\"]{1,4096}(?:[ \t]{1,8}[^\s|\[\](){}<>=,;'\"]{1,256}){0,8}"), r"\1" + _R),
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


_CHUNK = 1024
_PROPAGATE_MAX = 32


def _chunks(text: str) -> list[str]:
    """Pieces of at most _CHUNK characters that rejoin to `text`, each cut
    after a line break if one falls in its second half, else after a space or
    tab, else hard."""
    out: list[str] = []
    i, n = 0, len(text)
    while n - i > _CHUNK:
        lo, hi = i + _CHUNK // 2, i + _CHUNK
        j = text.rfind("\n", lo, hi)
        if j < 0:
            j = max(text.rfind(" ", lo, hi), text.rfind("\t", lo, hi))
        end = j + 1 if j >= 0 else hi
        out.append(text[i:end])
        i = end
    out.append(text[i:])
    return out


def _scrub_bounded(text: str) -> str:
    if len(text) <= _CHUNK:
        return scrub_collect(text)[0]
    parts, found = [], set()
    for piece in _chunks(text):
        clean, values = scrub_collect(piece)
        parts.append(clean)
        found |= values
    text = "".join(parts)
    for v in sorted((v for v in found if _propagatable(v)), key=len, reverse=True)[:_PROPAGATE_MAX]:
        text = re.sub(r"(?<![A-Za-z0-9_])" + re.escape(v) + r"(?![A-Za-z0-9_])", _R, text)
    return text


_SECRET_DATA_HDR = re.compile(r"^([ \t]*)(?:data|stringData):[ \t]*$")
_YAML_KV = re.compile(r"^([ \t]+[^\s:#][^:\n]{0,252}:[ \t]+)(\S.{0,65535})$")


def _k8s_secret_data(text: str) -> str:
    """Values under a `data:` / `stringData:` block (a Kubernetes Secret, or
    `kubectl get secret -o yaml`) are secrets whatever their key is called
    (tls.key, .dockerconfigjson). Only when the text says `kind: Secret`.
    A line walk, so linear."""
    if "kind: Secret" not in text or "ata:" not in text:
        return text
    lines = text.split("\n")
    indent = None
    for i, line in enumerate(lines):
        if indent is not None:
            lead = len(line) - len(line.lstrip(" \t"))
            if line.strip() and lead <= indent:
                indent = None
            else:
                m = _YAML_KV.match(line)
                if m and not m.group(2).startswith("[REDACTED"):
                    lines[i] = m.group(1) + _R
                continue
        m = _SECRET_DATA_HDR.match(line)
        if m:
            indent = len(m.group(1))
    return "\n".join(lines)


_B64_RUN = re.compile(r"(?<![A-Za-z0-9+/=])[A-Za-z0-9+/]{100,}={0,2}")


def _long_b64(m: re.Match[str]) -> str:
    """A 100+ character base64 run with upper case, lower case and digits:
    past the scrubber's 100-character bare-token limit. Lowercase hex (git
    and sha256 digests) has no upper case and survives."""
    s = m.group(0)
    if any(c.isupper() for c in s) and any(c.islower() for c in s) and any(c.isdigit() for c in s):
        return "[REDACTED-KEY-MATERIAL]"
    return s


def redact_preview(text: str) -> str:
    """scrub() (bounded, above), then the extras. Irreversible; never raises
    on a str."""
    text = _scrub_bounded(text)
    for pattern, repl in EXTRA:
        text = pattern.sub(repl, text)
    text = _B64_RUN.sub(_long_b64, text)
    text = _k8s_secret_data(text)
    return _key_tail(text)
