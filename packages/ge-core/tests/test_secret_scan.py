"""The shared credential checks on a file's bytes: a scan fed in pieces answers as a
whole-file scan, in linear time, and package configs are read for auth."""

# Review finding shown invalid: these tests stay in ge-core/tests (STA-786 ruling),
# and the surface map aims the same tests at ge_cli_core/secret_scan.py as main
# aimed at ge_core/secret_scan.py.

from __future__ import annotations

import io
import re

import pytest
from secret_scan_support import (
    BLOB_TOKENS,
    PLATFORM,
    TOKEN,
    blob_around,
    grows_linearly,
    rollout_line,
)

from ge_cli_core import secret_scan
from ge_cli_core.secret_scan import (
    LeakScan,
)


@pytest.mark.parametrize("chunk", [7, 4096, 4 * 1024 * 1024 + 3])
def test_a_token_split_across_fed_chunks_is_found(chunk: int) -> None:
    """The overlap keeps a token whole however the stream happens to be cut."""
    data = b"x\n" * (2 * 1024 * 1024 - 5) + TOKEN.encode() + b"\ny" * 50
    scan = LeakScan("notes.txt", PLATFORM)
    for start in range(0, len(data), chunk):
        scan.feed(data[start : start + chunk])
    assert scan.close() is True


def test_clean_bytes_are_not_a_finding() -> None:
    """A file with no credential shape is clean."""
    scan = LeakScan("notes.txt", PLATFORM)
    scan.feed(b"hello\n" * 1000)
    assert scan.close() is False


@pytest.mark.parametrize(
    "unit",
    [b"-----BEGIN PRIVATE KEY-----\n", b"eyJ-", b"xsk-"],
    ids=["pem", "jwt", "near-miss"],
)
def test_repeated_shape_openings_scan_in_linear_time(unit: bytes) -> None:
    """A tiny upload of repeated openings cannot hold the scanner for seconds: four
    times the openings take about four times as long, not sixteen."""

    def scan(size: int) -> None:
        """Scan *size* bytes of repeated openings."""
        leak = LeakScan("notes.txt", PLATFORM)
        leak.feed(unit * (size // len(unit)))
        leak.close()

    assert grows_linearly(scan, 512 * 1024)


@pytest.mark.parametrize(
    "secret",
    [
        b"-----BEGIN RSA PRIVATE KEY-----\nMIIEow\n-----END RSA PRIVATE KEY-----",
        b'"token": "eyJhbGciOiJI.eyJzdWIiOiIx.SflKxwRJSMeK"',
        b"Authorization: Bearer-ish eyJhbGciOiJI.eyJzdWIiOiIx.SflKxwRJSMeK",
    ],
    ids=["pem", "jwt", "jwt-after-space"],
)
def test_linear_shapes_still_find_keys_and_jwts(secret: bytes) -> None:
    """The linear forms find what the registry shapes found in real files."""
    scan = LeakScan("notes.txt", PLATFORM)
    scan.feed(b"x\n" + secret + b"\n")
    assert scan.close() is True


@pytest.mark.parametrize(
    ("path", "secret"),
    [
        (".env", True),
        ("app/.env.local", True),
        ("app/prod.env", True),
        (".env.example", False),
        ("app/.env.local.sample", False),
        ("x.env.template", False),
        (".env.dist", False),
        (".env." + "a." * 40 + "nope", True),
    ],
)
def test_dotenv_templates_ship_and_other_dotenv_files_do_not(
    path: str, secret: bool
) -> None:
    """Templates carry placeholders; every other dotenv name is a credential file."""
    assert secret_scan.secret_name(path) is secret


def test_a_long_dotted_dotenv_name_is_answered_in_linear_time() -> None:
    """A name of repeated dots once backtracked exponentially; four times the dots
    now take about four times as long."""
    assert grows_linearly(
        lambda dots: secret_scan.secret_name(".env." + "a." * dots + "nope"), 50_000
    )


@pytest.mark.parametrize(
    ("text", "found"),
    [
        (b"prefix-eyJhbGciOiJI.eyJzdWIiOiIx.SflKxwRJSMeK", True),
        (b"a.eyJhbGciOiJI.eyJzdWIiOiIx.SflKxwRJSMeK", True),
        (b"xeyJhbGciOiJI.eyJzdWIiOiIx.SflKxwRJSMeK", False),
        (b"eyJ-" * 100 + b"eyJhbGciOiJI.eyJzdWIiOiIx.SflKxwRJSMeK", True),
    ],
    ids=["after-hyphen", "after-dot", "inside-a-word", "after-a-run"],
)
def test_a_jwt_is_found_at_every_word_boundary(text: bytes, found: bool) -> None:
    """As the registry's `\\beyJ` shape: after a hyphen or a dot, behind a run of
    hyphenated `eyJ`s, and never in the middle of a word."""
    scan = LeakScan("notes.txt", PLATFORM)
    scan.feed(b"x " + text + b"\n")
    assert scan.close() is found


def test_a_token_across_the_scan_window_boundary_is_found() -> None:
    """Windows are scanned every 4 MiB; the overlap carries a token cut by that
    boundary into the next window."""
    window = secret_scan._SCAN_BYTES
    data = b"x" * (window - 11) + b" " + TOKEN.encode() + b"\n"
    scan = LeakScan("notes.txt", PLATFORM)
    for start in range(0, len(data), 1024 * 1024):
        scan.feed(data[start : start + 1024 * 1024])
    assert scan.close() is True


@pytest.mark.parametrize(
    ("name", "line", "found"),
    [
        (".npmrc", "//registry.npmjs.org/:_authToken=${NPM_TOKEN}", False),
        (".npmrc", "//registry.npmjs.org/:_authToken = ${NPM_TOKEN:-}", False),
        (".npmrc", "//registry.npmjs.org/:_authToken=${NPM_TOKEN:-npm-secret}", True),
        (".npmrc", "//registry.npmjs.org/:_authToken=npm-secret", True),
        (".pypirc", "password = ${PYPI_PASSWORD}", False),
        (".pypirc", "password = hunter2", True),
    ],
    ids=[
        "npm-env",
        "npm-empty-default",
        "npm-default",
        "npm-literal",
        "pypi-env",
        "pypi-literal",
    ],
)
def test_a_package_config_may_name_its_token_by_environment_variable(
    name: str, line: str, found: bool
) -> None:
    """npm documents `${NPM_TOKEN}` for a committed `.npmrc`; such a line holds no
    secret, while any literal, or a nonempty default, is one."""
    data = f"registry=https://registry.npmjs.org/\n{line}\n".encode()
    out: list[str] = []

    secret_scan.scan_file(
        io.BytesIO(data), f"environment/{name}", len(data), 0, PLATFORM, out
    )

    assert bool(out) is found


@pytest.mark.parametrize(
    ("name", "line"),
    [(".pypirc", "password ="), (".npmrc", "//registry.npmjs.org/:_authToken=")],
    ids=["pypi", "npm"],
)
def test_an_empty_package_auth_value_is_not_a_finding(name: str, line: str) -> None:
    """An auth line left empty holds no secret."""
    data = f"{line}\n".encode()
    out: list[str] = []

    secret_scan.scan_file(
        io.BytesIO(data), f"environment/{name}", len(data), 0, PLATFORM, out
    )

    assert out == []


@pytest.mark.parametrize(
    ("line", "found"),
    [
        (b'//registry.npmjs.org/:_authToken="${NPM_TOKEN}"\n', False),
        (b"//registry.npmjs.org/:_authToken='${NPM_TOKEN}'\n", False),
        (b'//registry.npmjs.org/:_authToken="npm-literal-value"\n', True),
        (b'//registry.npmjs.org/:_authToken="${NPM_TOKEN}\n', True),
    ],
)
def test_a_quoted_npm_placeholder_is_read_as_npm_reads_it(
    line: bytes, found: bool
) -> None:
    """npm drops one pair of matching quotes, so a quoted placeholder names a secret
    and a quoted literal still holds one."""
    scan = LeakScan("environment/.npmrc", PLATFORM)
    scan.feed(line)
    assert scan.close() is found


@pytest.mark.parametrize(
    ("line", "found"),
    [
        (b"OPENAI_API_KEY=\n", False),
        (b"OPENAI_API_KEY=${OPENAI_API_KEY}\n", False),
        (b'export DB_PASSWORD="changeme"\n', False),
        (b"API_TOKEN=xxxxxxxx\n", False),
        (b"API_TOKEN=<your token>\n", False),
        (b"API_TOKEN=your-api-token\n", False),
        (b"PORT=8080\n", False),
        (b"OPENAI_API_KEY=vendor-secret-with-no-known-prefix\n", True),
        (b"export DB_PASSWORD='hunter2-prod'\n", True),
    ],
)
def test_a_dotenv_template_ships_only_placeholders(line: bytes, found: bool) -> None:
    """A template's name exempts the file, not its values: a sensitive name set to
    anything but empty, `${NAME}` or an obvious dummy is a credential."""
    scan = LeakScan("app/.env.example", PLATFORM)
    scan.feed(b"# Copy to .env\n" + line)
    assert scan.close() is found


@pytest.mark.parametrize(
    ("first", "last", "expected"),
    [
        (b"API_KEY=${AP", b"I_KEY}\n", False),
        (b'API_KEY="chang', b'eme"\r\n', False),
        (b"API_KEY=${AP", b"I_KEY}", False),
        (b"API_KEY=fixture", b"", True),
        (b"API_KEY=", b"fixture\n", True),
        (b"API_KEY=fixture\n# ", b"comment", True),
        (b"PASSWORD=changeme\r", b"\nPORT=fixture", False),
        (b"PORT=1\r", b"\nPASSWORD=fixture", True),
        (b"PORT=1\v", b"PASSWORD=fixture", False),
        (b"PASSWORD=changeme\f", b"fixture", True),
        (b"PASSWORD=changeme\x1c", b"fixture\n", True),
        (b"PASSWORD=changeme\x1d", b"fixture\r\n", True),
        (b"PASSWORD=changeme\x1e", b"fixture\r", True),
        (b"PORT=1\xc2\x85", b"PASSWORD=fixture", False),
    ],
)
def test_dotenv_binding_across_scan_windows(
    monkeypatch: pytest.MonkeyPatch, first: bytes, last: bytes, expected: bool
) -> None:
    """Judge the complete binding even when a scan window ends inside its value."""
    monkeypatch.setattr(secret_scan, "_SCAN_BYTES", len(first))
    scan = LeakScan("app/.env.example", PLATFORM)
    scan.feed(first)
    scan.feed(last)
    assert scan.close() is expected


@pytest.mark.parametrize(
    ("start", "width", "last", "expected"),
    [
        (b"PASSWORD=", 65537, b"fixture\r\n", True),
        (b"export 'PASSWORD' =", 130000, b'"fixture"', True),
        (b"#PASSWORD=", 65537, b"fixture\n", False),
        (b"PORT=", 130000, b"PASSWORD=fixture\r\n", False),
        (b"PASSWORD=", 130000, b"${PASSWORD} # example\n", False),
        (b"PASSWORD=changeme", 130000, b"# note\r\n", False),
        (b"PASSWORD=changeme", 130000, b"more", True),
        (b"PASSWORD=", 130000, b"", False),
        (b"# comment", 130000, b"\rPASSWORD=fixture", True),
    ],
    ids=[
        "literal-crlf",
        "export-quoted-eof",
        "comment",
        "ordinary-key",
        "placeholder",
        "trailing-comment",
        "suffix",
        "empty",
        "next-line",
    ],
)
def test_long_template_line_keeps_its_context(
    monkeypatch: pytest.MonkeyPatch,
    start: bytes,
    width: int,
    last: bytes,
    expected: bool,
) -> None:
    """Dropping a long line's key or comment changes the meaning of its suffix."""
    monkeypatch.setattr(secret_scan, "_SCAN_BYTES", 65536)
    scan = LeakScan(".env.sample", PLATFORM)
    scan.feed(start.ljust(width))
    scan.feed(last)
    assert scan.close() is expected


@pytest.mark.parametrize(
    ("prefix", "fill", "ending", "expected"),
    [
        (b'PASSWORD="${', b"A", b':-}"', False),
        (b"PASSWORD=<", b"a", b"> # example", False),
        (b"PASSWORD='", b"x", b"'", False),
        (b"PASSWORD=", b"*", b"more", True),
        (b"PASSWORD=your-", b"b", b" # note", False),
        (b'PASSWORD="', b"x", b" # note", True),
        (b"PASSWORD", b" ", b"=fixture", True),
        (b"APP", b"A", b"_PASSWORD=fixture", True),
        (b"'APP", b"A", b"_PASSWORD'=fixture", True),
        (b"export ", b" ", b"export PASSWORD=fixture", False),
    ],
    ids=[
        "variable",
        "brackets",
        "quoted",
        "literal",
        "dummy",
        "unclosed",
        "key",
        "long-key",
        "long-quoted-key",
        "repeated-export",
    ],
)
def test_long_template_values_across_multiple_windows(
    monkeypatch: pytest.MonkeyPatch,
    prefix: bytes,
    fill: bytes,
    ending: bytes,
    expected: bool,
) -> None:
    """Preserve the key and the value's ending across several full windows."""
    monkeypatch.setattr(secret_scan, "_SCAN_BYTES", 65536)
    scan = LeakScan(".env.example", PLATFORM)
    scan.feed(prefix)
    for _ in range(3):
        scan.feed(fill * 65536)
    scan.feed(ending)
    assert scan.close() is expected


@pytest.mark.parametrize(
    ("text", "found"),
    [
        (b"[pypi]\nusername = __token__\npassword =\n    opaque-value\n", True),
        (b"[pypi]\npassword =\n\n    # note\n    opaque-value\n", True),
        (b"[pypi]\npassword =\nrepository = https://upload.pypi.org\n", False),
        (b"[pypi]\npassword = ${TWINE_PASSWORD}\n  \n", False),
        (b"[pypi]\nusername = __token__\n    password-ish\npassword =\n", False),
    ],
)
def test_a_pypirc_auth_value_includes_its_continuation_lines(
    text: bytes, found: bool
) -> None:
    """ConfigParser joins deeper-indented lines into the option above them, so a
    token on a line under an empty `password =` is that password."""
    scan = LeakScan("home/.pypirc", PLATFORM)
    scan.feed(text)
    assert scan.close() is found


@pytest.mark.parametrize(
    ("line", "found"),
    [
        (b"'OPENAI_API_KEY'=vendor-secret-with-no-known-prefix\n", True),
        (b'"DB_PASSWORD" = hunter2-prod\n', True),
        (b"'OPENAI_API_KEY'=\n", False),
        (b"export 'API_TOKEN'=${API_TOKEN}\n", False),
    ],
)
def test_a_quoted_dotenv_key_is_checked_by_its_name(line: bytes, found: bool) -> None:
    """python-dotenv reads `'NAME'=value` as NAME, so a quoted sensitive key in a
    template is held to the same placeholder rule."""
    scan = LeakScan("app/.env.example", PLATFORM)
    scan.feed(line)
    assert scan.close() is found


@pytest.mark.parametrize(
    ("text", "found"),
    [
        (b"OPENAI_API_KEY=changeme # replace this value\n", False),
        (b"OPENAI_API_KEY=${OPENAI_API_KEY} # supplied at runtime\n", False),
        (b'OPENAI_API_KEY="${OPENAI_API_KEY}" # quoted, then a comment\n', False),
        (b"OPENAI_API_KEY=\r\nPORT=8080\r\n", False),
        (b"OPENAI_API_KEY=opaque-value\r\n", True),
        (b"OPENAI_API_KEY=opaque#not-a-comment\n", True),
        (b'OPENAI_API_KEY="opaque # inside quotes"\n', True),
        (b'OPENAI_API_KEY="opens and never closes\nsecret"\n', True),
        (b"OPENAI_API_KEY=opaque" + b" " * 200_000 + b"x\n", True),
    ],
    ids=[
        "comment-after-dummy",
        "comment-after-placeholder",
        "comment-after-quoted-placeholder",
        "crlf-empty",
        "crlf-literal",
        "hash-without-space",
        "hash-in-quotes",
        "multi-line-quote",
        "long-blank-run",
    ],
)
def test_a_dotenv_template_is_read_as_python_dotenv_reads_it(
    text: bytes, found: bool
) -> None:
    """CRLF, quotes and unquoted ` #` comments are read as python-dotenv reads them,
    so only the value itself is held to the placeholder rule."""
    scan = LeakScan("app/.env.example", PLATFORM)
    scan.feed(text)
    assert scan.close() is found


@pytest.mark.parametrize(
    ("line", "found"),
    [
        (
            b"//registry.npmjs.org/:_authToken=${NPM_TOKEN} # supplied at runtime\n",
            False,
        ),
        (
            b"//registry.npmjs.org/:_authToken=${NPM_TOKEN} ; supplied at runtime\n",
            False,
        ),
        (b"//registry.npmjs.org/:_authToken=npm-literal\\#value\n", True),
    ],
)
def test_an_npmrc_value_stops_at_its_inline_comment(line: bytes, found: bool) -> None:
    """npm's ini parser ends an unquoted value at an unescaped `#` or `;`."""
    scan = LeakScan("environment/.npmrc", PLATFORM)
    scan.feed(line)
    assert scan.close() is found


def test_an_application_default_credentials_file_is_a_credential_file() -> None:
    """Google's ADC file holds a client secret and refresh token no shape matches."""
    assert secret_scan.secret_name(
        "home/.config/gcloud/application_default_credentials.json"
    )


def test_every_shape_is_searched_from_its_literal() -> None:
    """A leading `\\b` or lookbehind stops the engine skipping to a shape's literal, so
    the searchers carry it as a guard checked per hit (18.6 s against 4.1 s, 607 MB)."""
    for shape in secret_scan._UPLOAD_SEARCHERS:
        assert not shape.pattern.pattern.startswith((r"\b", "(?<!"))
    platform = secret_scan._searcher(PLATFORM)
    prefix = re.escape(secret_scan.DEFAULT_KEY_PREFIX)
    assert platform.guard == "dash" and platform.pattern.pattern.startswith(prefix)


def test_scan_rules_name_the_platform_key_they_were_reached_under() -> None:
    """A verdict recorded under one key prefix is not trusted under another."""
    rules = secret_scan.scan_rules(PLATFORM)
    assert re.fullmatch(r"[0-9a-f]{64}", rules)
    assert rules == secret_scan.scan_rules(secret_scan.platform_key("ge-sk-"))
    assert rules != secret_scan.scan_rules(secret_scan.platform_key("acme-sk-"))


def test_scan_rules_follow_every_compiled_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A shape changed wherever it is built, the policy file or the code compiling it,
    re-keys every recorded verdict."""
    before = secret_scan.scan_rules(PLATFORM)
    extra = re.compile(r"\bzz_[a-z]{8}")
    monkeypatch.setattr(
        secret_scan, "_UPLOAD_SHAPES", (*secret_scan._UPLOAD_SHAPES, extra)
    )
    assert secret_scan.scan_rules(PLATFORM) != before


@pytest.mark.parametrize(
    ("path", "matters"),
    [
        ("environment/.npmrc", True),
        ("app/.env.example", True),
        ("steps/agent/trajectory.json", False),
        ("app/.env", False),
    ],
)
def test_only_configs_and_templates_are_judged_by_name(
    path: str, matters: bool
) -> None:
    """Their bytes are read by rules of their own; every other file is judged by its
    bytes alone."""
    assert secret_scan.name_matters(path) is matters


def test_a_lowercase_ya29_placeholder_is_not_a_google_token() -> None:
    """Test fixtures name fake tokens in words; a real `ya29.` token is random."""
    for text in (
        'token = "ya29.not-a-real-antigravity-oauth-token"',
        "ya29.fake-deployer-token-for-the-release-tests",
    ):
        assert not secret_scan._leaks("trajectory.json", text.encode(), PLATFORM)
    assert secret_scan._leaks(
        "trajectory.json", b"Authorization: ya29.a0AfB_byC7xQ9kL2mN4pR6", PLATFORM
    )


@pytest.mark.parametrize("prefix", ["", " ", "x", "é", "_", "-", "\n"])
@pytest.mark.parametrize(
    "token",
    [
        "sk-ant-oat01-" + "a" * 16,
        "sk-ant-" + "a" * 16,
        "sk-proj-" + "a" * 20,
        "ghp_" + "a" * 16,
        "AKIA" + "A" * 16,
        "AIza" + "a" * 30,
        "xoxb-" + "a" * 16,
        "bEaReR " + "a" * 20,
        "github_pat_" + "a" * 30,
        "ya29.a0AfB" + "c" * 17,
        "-----BEGIN RSA PRIVATE KEY-----",
    ],
)
def test_literal_first_shapes_preserve_matches_and_word_boundaries(
    prefix: str, token: str
) -> None:
    """Keep each shape and its word-boundary behavior."""
    for ending in ("", "x", "é", " ", "\n"):
        for value in (token, token[:-1], token[:4]):
            text = prefix + value + ending
            expected = any(
                pattern.search(text) for pattern in secret_scan._UPLOAD_SHAPES
            )
            assert (
                secret_scan._shape_in(text, secret_scan._UPLOAD_SEARCHERS) == expected
            )


@pytest.mark.parametrize("token", BLOB_TOKENS)
def test_a_vendor_token_shape_inside_an_opaque_blob_is_not_a_credential(
    token: str,
) -> None:
    """A base64url blob can hold a token's characters by chance, so a token glued to a
    base64url character is no finding."""
    line = rollout_line(blob_around(token)).encode()
    assert not secret_scan._leaks(
        "sessions/rollout-2026-10-13T18-08-56.jsonl", line, PLATFORM
    )


@pytest.mark.parametrize("token", BLOB_TOKENS)
@pytest.mark.parametrize("before", [" ", "=", '"', ":", "/", "\n"])
def test_a_vendor_token_after_a_separator_is_still_a_credential(
    token: str, before: str
) -> None:
    """The guard rejects a match only after a base64url character: a token after a
    space, quote, `=`, `:` or a URL's `/` is still found."""
    text = f"HF_TOKEN{before}{token} rest".encode()
    assert secret_scan._leaks("notes.txt", text, PLATFORM)


def test_a_bearer_credential_on_a_removed_diff_line_is_still_a_finding() -> None:
    """`Bearer` needs whitespace after it, so no match lies inside a base64url run and
    the scan keeps the policy's `\\b` for it."""
    diff = b"--- a/client.py\n+++ b/client.py\n-Bearer abcdefghijklmnopqrstuvwxyz\n"
    assert secret_scan._leaks("change.diff", diff, PLATFORM)


def test_a_dash_glued_run_at_the_overlap_start_is_judged_with_its_neighbour() -> None:
    """The overlap a window carries keeps the byte before it, so a token-shaped run
    glued to a `-` exactly there is no finding in the next window either."""
    start = secret_scan._SCAN_BYTES - secret_scan._OVERLAP
    run = b"hf_" + b"fOUq3Zr8Tn" * 3 + b"Kq3Z"
    data = b"\n" * (start - 1) + b"-" + run
    data += b"\n" * (secret_scan._SCAN_BYTES - len(data))
    scan = LeakScan("sessions/rollout.jsonl", PLATFORM)
    scan.feed(data)
    scan.feed(b"\n" * 16)
    assert scan.close() is False


@pytest.mark.parametrize("before", ["", " ", "x", "-", "_", "é", "\n"])
def test_the_platform_key_keeps_its_lookbehind(before: str) -> None:
    """A key glued to a word character or dash is not this deployment's key."""
    text = before + "ge-sk-0123456789ab." + "a" * 20
    assert secret_scan._shape_in(text, (secret_scan._searcher(PLATFORM),)) == bool(
        PLATFORM.search(text)
    )


@pytest.mark.parametrize("text", ["xbar", " aa", " zz", " hello", "no match"])
def test_registry_extensions_keep_regex_semantics(
    text: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Alternatives, capture numbers and flags survive matcher construction."""
    patterns = (
        re.compile(r"\bfoo|bar"),
        re.compile(r"\b(a)\1"),
        re.compile(r"\b(z)\1"),
        re.compile(r"\bHELLO", re.IGNORECASE),
    )
    searchers = tuple(secret_scan._searcher(p) for p in patterns)
    assert secret_scan._shape_in(text, searchers) == any(
        p.search(text) for p in patterns
    )


@pytest.mark.parametrize(
    "secret",
    [TOKEN.encode(), b"eyJhbGciOiJI.eyJzdWIiOiIx.SflKxwRJSMeK"],
    ids=["token", "jwt"],
)
def test_a_credential_directly_after_a_letter_byte_is_found(secret: bytes) -> None:
    """A binary reads as latin-1, where a byte may look like a letter; the scrubber
    masks a key there, so the scan refuses the same bytes."""
    scan = LeakScan("blob.bin", PLATFORM)
    scan.feed(b"\xfe" + secret + b"\n")
    assert scan.close() is True


def test_se_api_key_in_file_is_reported_once() -> None:
    """The se-api-key policy row is active in upload searchers and emits one finding."""
    key = "".join(("ge", "-", "sk", "-", "0123456789ab", ".", "aB3_-" * 8, "xyz"))
    in_upload = secret_scan._shape_in(key, secret_scan._UPLOAD_SEARCHERS)
    assert in_upload, f"in_upload={in_upload}"
    payload = f"SE_API_KEY={key}\n".encode()
    findings: list[str] = []
    secret_scan.scan_file(
        io.BytesIO(payload), "notes.txt", len(payload), 0, PLATFORM, findings
    )
    assert findings == ["notes.txt: looks like a credential"]
