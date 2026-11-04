"""Server-side redaction of Fleet activity previews (synapse#31): the vendored
MS4CC scrubber is pinned, the shared fixtures pass, and no rule goes slow."""

from __future__ import annotations

import hashlib
import json
import re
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


# Each fixture inside JSON, the way tools print it: a service account's private_key, a
# ConfigMap holding a file, an API answer, a tool result wrapping JSON. JSON escaping turns
# the value's newlines into \\n, so the line rules never saw its lines: 16 of the 89 leaked
# from all four shapes (Plumb, MindStone #290 round 3). The shared fixtures carry the
# shapes materialised (secret_in_json, safe_in_json), so every implementation runs the same
# inputs; this generator is what they are checked against.
JSON_SHAPES = {
    "json value": lambda v: json.dumps({"k": v}),
    "json pretty": lambda v: json.dumps({"config": {"k": v}}, indent=2) + "\n",
    "ndjson": lambda v: json.dumps({"k": v}) + "\n" + json.dumps({"a": 1}) + "\n",
    "json with a footer": lambda v: (json.dumps({"k": v}, indent=2)
                                     + "\n\n(Command exited with code 1)\n"),
}


def json_embedded(cases: list[dict], secret: bool) -> list[dict]:
    out = []
    for c in cases:
        for shape, wrap in JSON_SHAPES.items():
            case = {"name": f"{c['name']} / {shape}", "input": wrap(c["input"])}
            if secret:  # as it appears in the JSON text, and as it would decode
                case.update(leak=json.dumps(c["leak"])[1:-1], leak_plain=c["leak"])
            out.append(case)
    return out


def test_the_json_shapes_in_the_shared_fixtures_are_current():
    assert FIXTURES["secret_in_json"] == json_embedded(FIXTURES["secret"], secret=True)
    assert FIXTURES["safe_in_json"] == json_embedded(FIXTURES["safe"], secret=False)
    assert all(c["leak"] in c["input"] for c in FIXTURES["secret_in_json"])  # each can fail


@pytest.mark.parametrize("case", FIXTURES["secret_in_json"], ids=lambda c: c["name"])
def test_secret_shapes_inside_json_are_redacted(case):
    out = redact_preview(case["input"])
    assert case["leak"] not in out and case["leak_plain"] not in out


def test_the_json_pass_keeps_a_json_document_one():
    """A redacted value goes back re-encoded, so the JSON pass never breaks a document. (The
    header rules after it still can: a Cookie or Bearer value's rule eats its closing quote,
    in 4 of these cases, 8 before this pass. A preview needn't parse; it mustn't leak.)"""
    from api.fleet_redact import _json_strings

    for c in FIXTURES["secret_in_json"]:
        if c["name"].endswith("/ json value"):
            json.loads(_json_strings(c["input"], 0))


@pytest.mark.parametrize("case", FIXTURES["safe_in_json"], ids=lambda c: c["name"])
def test_ordinary_output_inside_json_survives(case):
    assert redact_preview(case["input"]) == case["input"]


def test_json_strings_are_decoded_to_the_bound_and_no_further():
    """Each level of JSON-in-a-string doubles the escaping; a pgpass line is only seen by its
    line rule once fully decoded. Levels 1 to JSON_NEST_MAX are decoded; at the bound the
    pass leaves the text to the rules as it stands, so its cost stays bounded."""
    from api.fleet_redact import JSON_NEST_MAX, _json_strings

    v = "db.local:5432:appdb:app:PgP4ssw0rd!\n"
    assert "PgP4ssw0rd" in redact_preview(json.dumps({"k": v}).replace('"', "'"))  # needs decoding
    for _ in range(4):  # the bound Hearth set (#31), not JSON_NEST_MAX: a test sized by the
        v = json.dumps({"k": v})  # constant it checks passes whatever the constant is
        assert "PgP4ssw0rd" not in redact_preview(v)
    assert JSON_NEST_MAX == 4 and _json_strings(v, JSON_NEST_MAX) == v


def test_an_unchanged_json_value_keeps_its_escapes():
    """Only a value the rules changed is re-encoded; the rest stays byte for byte."""
    text = '{"k": "caf\\u00e9 au lait, \\/ path \\t tab"}'
    assert redact_preview(text) == text


@pytest.mark.parametrize("case", [c for c in FIXTURES["secret"] if "\n" in c["input"]],
                         ids=lambda c: c["name"])
def test_windows_line_endings_inside_a_json_value(case):
    """A decoded value's \\r\\n is normalised too, or `$` misses before the \\r."""
    text = json.dumps({"k": case["input"].replace("\n", "\r\n")})
    out = redact_preview(text)
    assert case["leak"] not in out and json.dumps(case["leak"])[1:-1] not in out


def test_an_unterminated_json_string_stays_linear():
    """Cairn's review of #40: the literal pattern was tried from every quote, and a literal
    with no closing quote scanned to the end of its line each time (64 KB of \\" took 8.3 s)."""
    for text in ('"' + '\\"' * 32768, ('"' + "x" * 50) * 1300, '"' + "a" * 65000):
        t = time.perf_counter()
        redact_preview(text)
        assert time.perf_counter() - t < 1.0, text[:20]


def test_a_redacted_value_with_a_lone_surrogate_escape_stays_utf8():
    """Cairn's review of #40: \\ud800 decoded, then re-encoded raw, made the text unencodable
    (on the server: the database write, so the whole batch)."""
    out = redact_preview('{"x": "\\ud800 AKIAIOSFODNN7EXAMPLE and more"}')
    assert "AKIAIOSFODNN7EXAMPLE" not in out
    out.encode("utf-8")


def test_many_json_strings_stay_fast():
    text = json.dumps({f"k{i}": f"value number {i} with words" for i in range(5000)}, indent=2)
    t = time.perf_counter()
    assert redact_preview(text) == text
    assert time.perf_counter() - t < 2.0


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
    "password=" * 7200,
    "\r\n" * 30000,
]


@pytest.mark.parametrize("text", ADVERSARIAL, ids=lambda t: repr(t[:12]))
def test_no_rule_is_slow_on_64kb(text):
    """Linear, measured on this machine: 64 KB may take at most 8x as long
    as its first 16 KB (linear is 4x; quadratic is 16x), plus an absolute
    ceiling for anything pathological. A fixed limit failed on the slower CI
    runner (0.59 s for a linear 0.38 s locally)."""

    def best(s: str) -> float:
        times = []
        for _ in range(3):
            t = time.perf_counter()
            redact_preview(s)
            times.append(time.perf_counter() - t)
        return min(times)

    big = best(text)
    small = max(best(text[: len(text) // 4]), 0.005)
    assert big / small <= 8, (round(big, 3), round(small, 3))
    assert big < 3.0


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
    # every offset (round 6: three points missed a cut 16 characters in)
    for k in range(1, len(s), 1 if len(s) <= 160 else 3):
        text = "," * (fleet_redact._CHUNK - k) + s + "," * 1200
        assert case["leak"] not in redact_preview(text), (case["name"], k)


KEY_LINES = [("MIIEvQIBADANBgkqhkiG9w0BAQEFAASC" + f"{i:02d}" + "ab/cd+efGhIjKlMnOpQrStUvWx")[:64]
             for i in range(26)]


@pytest.mark.parametrize("n", [9, 26])
@pytest.mark.parametrize("form", ["arrow", "cat-n", "json-escaped", "raw"])
def test_a_truncated_private_key_is_redacted_in_every_tool_format(form, n):
    """Round 4: a key with no END line, as a Read tool shows it ("N→"),
    `cat -n` shows it, JSON-escaped, or raw; 9 lines fit in a chunk, 26 don't."""
    lines = KEY_LINES[:n]
    if form == "arrow":
        body = "\n".join(f"{i + 2:6d}\u2192{x}" for i, x in enumerate(lines))
        text = f"     1\u2192-----BEGIN PRIVATE KEY-----\n{body}\n"
    elif form == "cat-n":
        body = "\n".join(f"{i + 2:6d}\t{x}" for i, x in enumerate(lines))
        text = f"     1\t-----BEGIN PRIVATE KEY-----\n{body}\n"
    elif form == "json-escaped":
        text = '{"k": "-----BEGIN PRIVATE KEY-----\\n' + "\\n".join(lines) + '"}'
    else:
        text = "-----BEGIN PRIVATE KEY-----\n" + "\n".join(lines) + "\n"
    out = redact_preview(text)
    assert not [x for x in lines if x[8:40] in out], form


def test_prose_after_a_key_with_no_end_is_kept():
    out = redact_preview("-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASC\n"
                         "Now I will run the test suite\nAll 42 tests passed\n")
    assert "MIIEvQIB" not in out and "Now I will run the test suite" in out and "42 tests" in out


def test_minified_json_is_cut_after_a_delimiter_not_inside_a_value():
    from api.fleet_redact import _CHUNK, _chunks

    text = '{"a":"' + "x" * 700 + '","access_token":"' + "AbC1" * 40 + '","b":"' + "y" * 900 + '"}'
    pieces = _chunks(text)
    assert "".join(pieces) == text
    assert all(len(p) <= _CHUNK for p in pieces)
    assert pieces[0][-1] in "\"'<>`\\"


def test_a_window_edge_does_not_split_a_token():
    """Round 4: a seam window starting mid-token made the scrubber treat the
    token's tail as standalone, so the whole value no longer propagated."""
    value = "40qk27xxgljt6je59crma10r-Fk178bgi"
    for pad in range(0, 1100, 37):
        text = ("lorem ipsum dolor sit amet " * 60)[:pad] + f"\npassword: {value}\n" \
            + "filler words here " * 150 + f"echo {value}\n" + "more filler " * 50
        assert value[:8] not in redact_preview(text), pad


def test_snap_moves_window_edges_out_to_a_boundary():
    from api.fleet_redact import _snap

    text = "alpha beta40qk27xxgljt6je59 gamma"
    lo, hi = _snap(text, text.index("40qk") + 3, text.index("gamma") + 2)
    assert text[lo:hi] == "beta40qk27xxgljt6je59 gamma"
    assert _snap("x" * 300, 150, 160) == (150, 160)  # no boundary within 64: unchanged


@pytest.mark.parametrize("case", [c for c in FIXTURES["secret"] if "\n" in c["input"]],
                         ids=lambda c: c["name"])
def test_every_multi_line_fixture_with_windows_line_endings(case):
    """Plumb, round 3: `$` doesn't match before \\r, so CRLF text got past the
    line-anchored rules. Both the bare redactor and the preview path."""
    from api.fleet import _preview

    crlf = case["input"].replace("\n", "\r\n")
    assert case["leak"] not in redact_preview(crlf)
    assert case["leak"] not in (_preview(65536)(crlf) or "")
    assert case["leak"] not in redact_preview(case["input"].replace("\n", "\r"))


@pytest.mark.parametrize("indent", [0, 16, 24, 40])
@pytest.mark.parametrize("form", ["raw", "cat-n", "arrow"])
def test_a_deeply_indented_truncated_key_is_redacted(form, indent):
    """Round 5: separators count indentation, so a key nested 16+ deep (a
    YAML block scalar) leaked whole when they were capped at 20."""
    pad = " " * indent
    if form == "raw":
        body = "\n".join(pad + x for x in KEY_LINES[:12])
    elif form == "cat-n":
        body = "\n".join(f"{i + 2:6d}\t{pad}{x}" for i, x in enumerate(KEY_LINES[:12]))
    else:
        body = "\n".join(f"{i + 2:6d}→{pad}{x}" for i, x in enumerate(KEY_LINES[:12]))
    text = f"{pad}-----BEGIN PRIVATE KEY-----\n\n\n{body}\n"
    out = redact_preview(text)
    assert not [x for x in KEY_LINES[:12] if x[8:40] in out], (form, indent)


def test_a_fragment_after_a_marker_is_redacted():
    from api.fleet_redact import _remnants

    assert _remnants("[REDACTED-HIGH-ENTROPY]Zx9Yw8Vu7Ts6 rest") == \
        "[REDACTED-HIGH-ENTROPY][REDACTED-SECRET] rest"
    assert _remnants("password=[REDACTED-SECRET] next") == "password=[REDACTED-SECRET] next"


def _repeat_value(case):
    """The secret as a later bare repeat would carry it (echo $TOKEN, a second
    .env line): the whole token around the fixture's leak; a flag's value
    without the flag; a multi-word value as the rest of its line."""
    inp, leak = case["input"], case["leak"]
    if " " in leak:
        line = next(x for x in inp.split("\n") if leak in x)
        return line.split(":", 1)[-1].split("=", 1)[-1].strip()
    delim = " \t\n\"',{}()[]<>\\|;"
    i = inp.find(leak)
    s, e = i, i + len(leak)
    while s > 0 and inp[s - 1] not in delim:
        s -= 1
    while e < len(inp) and inp[e] not in delim:
        e += 1
    value = inp[s:e]
    return value[2:] if value.startswith("-p") and len(value) > 8 else value


@pytest.mark.parametrize("case", FIXTURES["secret"], ids=lambda c: c["name"])
def test_a_bare_repeat_of_a_redacted_secret_is_redacted_too(case):
    """Hearth's blocker (round 5, from Plumb's test): once a value is found by
    its context, a later bare repeat of it goes too. Values under 6
    characters or plain lowercase words aren't propagated (the scrubber's own
    rule), so those fixtures are skipped."""
    from api.vendor.scrubber import _propagatable

    value = _repeat_value(case)
    if len(value) < 6 or not _propagatable(value):
        pytest.skip(f"not propagated by design: {value!r}")
    out = redact_preview(case["input"] + "\nlater: " + value)
    assert case["leak"] not in out, value


@pytest.mark.parametrize("fmt", ["awk", "nl", "short last line"])
def test_a_truncated_key_with_awk_or_nl_numbers(fmt):
    """Plumb, round 4: line numbers followed by a space (awk NR, nl -s' ')
    and a last line under 20 characters."""
    lines = KEY_LINES[:6] + (["Ab12cD"] if fmt == "short last line" else [])
    if fmt == "awk":
        body = "\n".join(f"{i + 2} {x}" for i, x in enumerate(lines))
    elif fmt == "nl":
        body = "\n".join(f"{i + 2:6d} {x}" for i, x in enumerate(lines))
    else:
        body = "\n".join(lines)
    out = redact_preview("-----BEGIN PRIVATE KEY-----\n" + body + "\nDone now\n")
    assert not [x for x in lines if x[:8] in out] and "Done now" in out


def test_a_repeat_without_padding_or_its_cookie_name_is_redacted():
    out = redact_preview('kind: Secret\ndata:\n  k: c2VjcmV0dmFsdWU=\nlater c2VjcmV0dmFsdWU here\n'
                         "Cookie: sid=AbC123xyz987; theme=dark\nthen AbC123xyz987 again")
    assert "c2VjcmV0dmFsdWU" not in out and "AbC123xyz987" not in out


def test_a_later_data_object_in_the_other_quoting_is_still_redacted():
    """Final pass: the pair-scan fallback redacted the rest of the line in one
    quoting style, so a later "data" object in the other style was skipped."""
    for v in ('3', 'null'):
        text = ('{"out": "{\\"data\\": {\\"count\\": ' + v + '}}", "kind": "Secret", '
                '"data": {"pw": "c2VjcmV0MTIz"}}')
        assert "c2VjcmV0MTIz" not in redact_preview(text), v


# A tool that caps its output (web_fetch's maxChars, a log tail) can cut a JSON document
# just before a value's closing quote. The literal is then unterminated, and was left to
# the line rules as escaped text: 16 of the 89 secrets went out whole (MindStone #290
# round 5). Each shape is cut right after the value, and after each part of an escape.
def _cut_after_value(c: dict, wrap) -> str:
    doc = wrap(c["input"])
    lit = json.dumps(c["input"])
    return doc[: doc.index(lit) + len(lit) - 1]


@pytest.mark.parametrize("shape", ["json value", "json pretty"])
@pytest.mark.parametrize("case", FIXTURES["secret"], ids=lambda c: c["name"])
def test_a_json_value_cut_before_its_closing_quote_is_redacted(case, shape):
    cut = _cut_after_value(case, JSON_SHAPES[shape])
    assert not cut.endswith('"')
    out = redact_preview(cut)
    assert json.dumps(case["leak"])[1:-1] not in out and case["leak"] not in out


@pytest.mark.parametrize("case", FIXTURES["safe"], ids=lambda c: c["name"])
def test_ordinary_output_cut_before_its_closing_quote_survives(case):
    cut = _cut_after_value(case, JSON_SHAPES["json value"])
    assert redact_preview(cut) == cut


@pytest.mark.parametrize("tail", ["\\", "\\u", "\\u0", "\\u00", "\\u002"])
def test_a_literal_cut_inside_an_escape_is_still_decoded(tail):
    """Cut after the backslash of an escape, or inside \\uXXXX: the partial escape is
    set aside, the rest decoded and redacted, and the partial escape kept as it was."""
    v = "db.local:5432:appdb:app:PgP4ssw0rd!\n"
    cut = json.dumps({"k": v})[:-2] + tail  # drop the closing quote and brace
    out = redact_preview(cut)
    assert "PgP4ssw0rd" not in out
    assert out.endswith(tail)


@pytest.mark.parametrize("end", ['"', "\\", "\\\\", "\\u00", "\\\\u00"])
def test_a_value_whose_end_only_looks_like_a_cut_escape_is_decoded_whole(end):
    """A value can end in a quote, a backslash or text like \\u00: escaped, it ends in \\",
    an even run of backslashes, or \\\\u00, none of which is a closing quote or a split escape.
    Cut before its closing quote, it is decoded whole and goes back without a quote."""
    v = "db.local:5432:appdb:app:PgP4ssw0rd!" + end
    lit = json.dumps(v)
    cut = json.dumps({"k": v})[:-2]
    assert cut.endswith(lit[:-1])
    out = redact_preview(cut)
    assert "PgP4ssw0rd" not in out
    assert not out.endswith('"') or end == '"' and out.endswith('\\"')
    assert out.count('"') <= cut.count('"')


# Every cut from the end of a credential to its value's closing quote, in three shapes. What
# still leaks whole is pinned: each leaks the same way cut as plain text, so it is the line
# rules' (a rule wanting what follows the value: a quote, an @, a brace), not the JSON pass's;
# they are follow-ups on the shared fixtures (#37). A new name fails, and so does one that stops
# leaking, so the pin is updated when it does.
CUT_RESIDUAL = {
    "annotation with a json value", "authorization as a dict key", "authorization escaped json",
    "cookie as a dict key", "cookie escaped json", "json secret punctuation",
    "k8s last-applied annotation", "k8s secret minified json", "k8s stringData with a brace value",
    "mysql -p quoted", "postgres url", "proxy-authorization key", "redis empty user",
    "secret with a null value", "set-cookie as a json key", "sshpass quoted", "sudo -S",
    "x-api-key as a dict key",
}
_TOKEN_CHARS = re.compile(r"[A-Za-z0-9+/=_\-.~!#%]*")
CUT_SHAPES = {
    "compact": (lambda v: json.dumps({"k": v}), 1),
    "pretty": (lambda v: json.dumps({"c": {"k": v}}, indent=2), 1),
    "nest2": (lambda v: json.dumps({"out": json.dumps({"k": v})}), 2),
}


def _cut_after_credential(c: dict):
    v, leak = c["input"], c["leak"]
    end = v.index(leak) + len(leak)
    end += _TOKEN_CHARS.match(v, end).end() - end  # the whole credential, not its leak marker
    for wrap, levels in CUT_SHAPES.values():
        x = wrap("X")
        tail = len(x) - x.rindex("X") - 1  # the closing quotes and braces after the value
        escaped = leak
        for _ in range(levels):
            escaped = json.dumps(escaped)[1:-1]
        for n in range(end, len(v) + 1):
            yield wrap(v[:n])[:-tail], escaped, v[:n]


def test_a_value_cut_after_its_credential_leaks_whole_only_where_plain_text_does():
    leaked = set()
    for c in FIXTURES["secret"]:
        if "PRIVATE KEY" in c["input"]:
            continue  # a key block is withheld by its BEGIN line, cut or not
        for cut, escaped, plain in _cut_after_credential(c):
            out = redact_preview(cut)
            if escaped in out or c["leak"] in out:
                leaked.add(c["name"])
                assert c["leak"] in redact_preview(plain), (c["name"], cut)  # the line rules' too
    assert leaked == CUT_RESIDUAL


def test_a_cut_after_a_whole_unicode_escape_decodes_it():
    """\\u00e9 complete before the cut is a character of the value, not a split escape: the
    value is redacted whole, nothing of it kept after the marker."""
    cut = json.dumps({"k": "password: abcé"})[:-2]
    assert cut.endswith("\\u00e9")
    assert redact_preview(cut).endswith("[REDACTED-SECRET]")


def test_a_string_opening_on_an_escaped_quote_is_not_decoded_as_cut():
    """\\" opens no string: decoded as one, a key's END line after its last body line came
    out as the body line sent and a marker rewritten (review of the cut fix, round 2)."""
    text = 'abcd/EFGH+ijkl1234mnop5678qrst9012uvwx3456yzAB7890CDEF\n"-----END RSA PRIVATE KEY-----'
    out = redact_preview(text)
    assert "abcd/EFGH" not in out and "[[" not in out
    assert out.endswith("[REDACTED-PRIVATE-KEY]")


def test_decoding_a_cut_string_never_shows_what_the_escaped_text_hid():
    """A cut string decoded can read worse to the rules than its escaped text (a \\" in a
    cookie value becomes a quote that ends it). Both are redacted, and a token the escaped
    pass removed is removed from the decoded one too (review of the cut fix, round 2: 21 fuzz
    documents leaked what the previous release hid)."""
    text = '"x": "{\'Cookie\': \'sid=AbC123\\"xyz987\'}\n app:'
    assert "xyz987" not in redact_preview(text)


def test_a_short_secret_the_escaped_pass_hid_stays_hidden():
    """Any token, however short: one is lost only when the escaped pass left no copy of it,
    so redacting it everywhere hides nothing that pass showed."""
    assert "xyz" not in redact_preview('"x": "{\'Cookie\': \'sid=AbC123\\"xyz\'}\n app:')


def test_an_escaped_quote_that_opens_no_string_changes_nothing():
    """Decoded as a cut string, \\"passwd: | gained a marker the line rules never give it."""
    text = "kind\n  .h\\\\t\\\"passwd: |\n{'Cookie': '"
    assert redact_preview(text) == text


@pytest.mark.parametrize("text, secret", [
    ('"x": "{\'Cookie\': \'sid=AbC123\\u0022xyz987\'}\n app:', "xyz987"),  # " comes back \"
    ('{"stdout": "PASS=xyz\\rPMAK-0123456789abcdef01234567-0', "PMAK-0123456789abcdef01234567-0"),  # \r comes back \n
    ('log: "PASS=xyz\\rPMAK-0123456789abcdef01234567-0', "PMAK-0123456789abcdef01234567-0"),  # a stray quote
    ('{"stdout": "MY_SECRET_TOKEN=zz9\\u000aHunter2Hunter2', "Hunter2Hunter2"),
], ids=["u0022", "carriage return", "stray quote", "u000a"])
def test_the_guard_reads_a_token_however_the_text_spells_it(text, secret):
    """The previous release hides each of these. The decoded pass re-encodes the escape before
    the secret, so its token is spelt differently from the original's; the guard compares
    tokens with their escapes read (review of the cut fix, round 3)."""
    assert secret not in redact_preview(text)


def test_a_cut_string_inside_a_closed_one_is_left_to_the_first_pass():
    """The first pass decodes no cut string at any depth: inside a closed literal, one decoded
    there read worse to the rules than its escaped text (review of the cut fix, round 3)."""
    text = json.dumps({"out": '"x": "{\'Cookie\': \'sid=AbC123\\"xyz987\'}\n app:'})
    assert "xyz987" not in redact_preview(text)


_GHP = "ghp_" + "a1B2c3D4e5" * 3 + "abcdef"


@pytest.mark.parametrize("sep", ["\\\\", "\\\\/", "/", ".", "~"])
def test_a_piece_of_a_token_the_decoded_pass_split_stays_hidden(sep):
    """main hides the whole value; the decoded pass redacts the token before the separator
    and keeps xyz987, a token original never had whole (review of the cut fix, round 4)."""
    text = '"x": "{\'Cookie\': \'a\\u0022' + _GHP + sep + 'xyz987\'}\n app:'
    assert "xyz987" not in redact_preview(text)


def test_a_piece_before_a_split_token_stays_hidden():
    text = '"x": "{\'Cookie\': \'a\\u0022xyz987\\\\' + _GHP + '\'}\n app:'
    assert "xyz987" not in redact_preview(text)


@pytest.mark.parametrize("text, secret", [
    ('{"o": "\\"x\\": \\"{\'Cookie\': \'sid=AbC123\\\\u0022xyz987\'', "xyz987"),
    ('{"o": "{\\"stdout\\": \\"PASS=xyz\\\\rPMAK-0123456789abcdef01234567-0', "PMAK-0123456789abcdef01234567-0"),
], ids=["u0022 a level down", "carriage return a level down"])
def test_the_guard_reads_escapes_a_level_down(text, secret):
    """The guard reads escapes to JSON_NEST_MAX levels: one level down, \\\\u0022 and \\\\r are
    re-spelt by the decoded pass too (review of the cut fix, round 4)."""
    assert secret not in redact_preview(text)


def test_a_piece_of_a_token_the_decoded_pass_cut_at_a_dot_stays_hidden():
    """main hides the whole clientSecret; the decoded pass redacted only the part after the
    dot, and the first part is a token the original never had whole (round 4)."""
    text = '{"clientSecret": "Zz9Yy8Xx7Ww6.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U'
    assert "Zz9Yy8Xx7Ww6" not in redact_preview(text)
