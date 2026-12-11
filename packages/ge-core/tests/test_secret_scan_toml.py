"""The shared credential checks on task.toml: sensitive keys found in linear time,
nesting bounded before the parse, and an unreadable file refused."""

from __future__ import annotations

import random
import re
import tomllib

import pytest
from secret_scan_support import grows_linearly

from ge_cli_core import secret_scan


def test_task_toml_findings_are_capped_as_the_document_is_walked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A long table key over many literal secrets is counted past the cap, never
    gathered whole first."""
    monkeypatch.setattr(secret_scan, "_MAX_FINDINGS", 2)
    entries = ", ".join('{api_key = "x"}' for _ in range(5))
    data = f"[{'k' * 50}]\nitems = [{entries}]\n".encode()
    out = secret_scan.Findings()

    secret_scan.toml_secrets(data, out)

    assert (len(out), out.omitted) == (2, 3)


def test_a_deeply_dotted_task_toml_is_refused_unparsed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """tomllib builds a table per dotted part, far past the bytes; past the depth
    the file is refused outright, never a finding a glob could allow."""
    data = ("a" + ".a" * 10_000 + ' = "x"\n').encode()
    out = secret_scan.Findings(["task.toml"])
    parses: list[str] = []
    monkeypatch.setattr(secret_scan.tomllib, "loads", parses.append)

    refusal = secret_scan.task_toml_refusal(len(data), data)
    secret_scan.toml_secrets(data, out)

    assert refusal == "task.toml nests past 64 levels"
    assert out == [] and out.allowed == []
    assert parses == []


def test_a_long_uppercase_key_is_checked_in_linear_time() -> None:
    """A 32K uppercase key once took seconds to normalize while holding the GIL; it
    is now normalized in linear time."""
    from ge_cli_core import scrubber

    key = "A" * 32 * 1024

    out = secret_scan.Findings()
    secret_scan.toml_secrets(f'{key} = "x"\n'.encode(), out)
    normalized = scrubber._normalized_key(key + "b")

    assert out == [] and normalized == "a" * (len(key) - 1) + "_ab"
    assert grows_linearly(lambda n: scrubber._normalized_key("A" * n + "b"), 32 * 1024)
    assert scrubber._normalized_key("HTTPServerAPIKey") == "http_server_api_key"


def test_a_key_of_punctuation_and_api_key_is_sensitive() -> None:
    """Every key is normalized, however long, so punctuation cannot hide a name."""
    key = "-" * 257 + "API_KEY"
    out = secret_scan.Findings()

    secret_scan.toml_secrets(f'"{key}" = "real-value"\n'.encode(), out)

    assert out == [f"task.toml: {key} holds a literal secret"]


def test_a_key_nested_in_escapes_is_unescaped_in_linear_time() -> None:
    """Each `\\u005c` layer once cost a full pass over the key; a 256 KiB key of
    them decodes in one."""
    from ge_cli_core import scrubber

    layers = secret_scan.MAX_TASK_TOML_BYTES // 5

    def key(n: int) -> str:
        """A key of *n* `\\u005c` layers around an `A`."""
        return "\\u005c" + "u005c" * n + "u0041"

    assert scrubber._normalized_key(key(layers)) == "a"
    assert grows_linearly(lambda n: scrubber._normalized_key(key(n)), layers // 4)


def test_unescaping_in_one_pass_matches_repeated_passes() -> None:
    """The one-pass decoder reaches what decoding until nothing changes reached."""
    from ge_cli_core import scrubber

    def repeated(key: str) -> str:
        """Decode every escape, pass after pass, until a pass changes nothing."""
        pattern = re.compile(r"\\u([0-9a-fA-F]{4})")
        while (decoded := pattern.sub(lambda m: chr(int(m[1], 16)), key)) != key:
            key = decoded
        return key

    pieces = ["\\", "u", "0", "05", "5c", "c", "75", "41", "A", "f", "x", "\\u005c"]
    rng = random.Random(810)
    for _ in range(20_000):
        key = "".join(rng.choice(pieces) for _ in range(rng.randrange(1, 16)))
        assert scrubber._unescaped(key) == repeated(key), key


_VALID_TOML = {
    "url": b'url = "https://' + b"a." * 100 + b'com"\n',
    "comment": b"# " + b"x." * 100 + b'\n[task]\nname = "a/b"\n',
    "versions": b"versions = [" + b", ".join([b'"1.2.3"'] * 40) + b"]\n",
    "floats": b"floats = [" + b", ".join([b"1.5"] * 100) + b"]\n",
    "literal": b"lit = '" + b"a." * 100 + b"'\n",
    "multiline": b'ml = """\n' + b"a." * 100 + b'\n"""\n',
    "multiline-literal": b"mll = '''" + b"a." * 100 + b"'''\n",
    "escaped-quote": b'esc = "\\"' + b"a." * 100 + b'"\n',
    "quoted-key": b'"key' + b".x" * 100 + b'" = 1\n',
    "tables": b'[a.b.c]\nx = {y.z = 1.5, w = "q.q"}\n[[arr.of.tables]]\nk = 1\n',
}


_DEEP_TOML = {
    "dotted-key": b"a" + b".a" * 100 + b' = "x"\n',
    "header": b"[" + b"a." * 100 + b"a]\n",
    "array-header": b"[[" + b"a." * 100 + b"a]]\n",
    "quoted-parts": b'"x"' + b'."y"' * 100 + b" = 1\n",
    "arrays": b"x = " + b"[" * 100 + b"]" * 100 + b"\n",
    "inline-table": b"x = {a = 1, " + b"b." * 100 + b"c = 2}\n",
    "after-escaped-close": b'm = """a \\""" b"""\n' + b"a" + b".a" * 100 + b" = 1\n",
}


@pytest.mark.parametrize("data", _VALID_TOML.values(), ids=_VALID_TOML.keys())
def test_dots_in_strings_comments_and_values_are_not_nesting(data: bytes) -> None:
    """Only key and header dots and open brackets nest, so a valid task.toml with a
    long URL, prose or a version array is never refused outright."""
    tomllib.loads(data.decode())

    assert secret_scan.task_toml_refusal(len(data), data) is None


@pytest.mark.parametrize("data", _DEEP_TOML.values(), ids=_DEEP_TOML.keys())
def test_nesting_in_keys_headers_and_brackets_is_refused(data: bytes) -> None:
    """Each structural form past 64 levels is refused, however its parts are quoted."""
    assert secret_scan.task_toml_refusal(len(data), data) == (
        "task.toml nests past 64 levels"
    )


@pytest.mark.parametrize(
    "shape",
    [
        lambda n: b"a" + b".a" * n + b" = 1\n",
        lambda n: b"[a" + b".a" * n + b"]\n",
        lambda n: b"x = " + b"[" * n + b"]" * n + b"\n",
    ],
    ids=["dotted-key", "header", "arrays"],
)
def test_the_toml_depth_bound_is_inclusive(shape) -> None:
    """Exactly 64 levels is checked as usual; 65 is refused."""
    at, past = shape(64), shape(65)

    assert secret_scan.task_toml_refusal(len(at), at) is None
    assert secret_scan.task_toml_refusal(len(past), past) == (
        "task.toml nests past 64 levels"
    )


@pytest.mark.parametrize(
    ("value", "found"),
    [
        ("${OPENAI_API_KEY}", False),
        ("${OPENAI_API_KEY:-}", False),
        ("${OPENAI_API_KEY:-vendor-secret-with-no-known-prefix}", True),
    ],
    ids=["placeholder", "empty-default", "literal-default"],
)
def test_a_nonempty_placeholder_default_is_a_literal(value: str, found: bool) -> None:
    """The default stands in whenever the variable is unset, so it is the value
    shipped: only `${NAME}` and `${NAME:-}` hold no secret."""
    out = secret_scan.Findings()

    secret_scan.toml_secrets(
        f'[verifier.env]\nOPENAI_API_KEY = "{value}"\n'.encode(), out
    )

    assert bool(out) is found


@pytest.mark.parametrize(
    "line",
    [
        'api_key = ["vendor-secret"]',
        'api_key = { value = "vendor-secret" }',
        "account_id = 123456789012",
    ],
    ids=["list", "table", "number"],
)
def test_a_non_string_value_under_a_sensitive_key_is_a_finding(line: str) -> None:
    """A list or table under a credential name could hold one in any element, so
    any value there but a string is refused."""
    out = secret_scan.Findings()

    secret_scan.toml_secrets(f"[verifier.env]\n{line}\n".encode(), out)

    assert out == [
        f"task.toml: verifier.env.{line.split()[0]} holds a non-string value"
    ]


def test_a_task_toml_that_cannot_be_parsed_is_refused_not_passed() -> None:
    """A task.toml the scan cannot read returns why, so the caller refuses it rather
    than taking it as clean with its keys unchecked."""
    out = secret_scan.Findings()

    broken = secret_scan.toml_secrets(b'api_key = "opaque-1"\n[broken\n', out)
    binary = secret_scan.toml_secrets(b"api_key = '\xff'\n", out)

    assert broken is not None and broken.startswith("task.toml is not valid TOML")
    assert binary == (
        "task.toml is not UTF-8, so its keys cannot be checked for credentials"
    )
    assert secret_scan.toml_secrets(b'name = "x"\n', out) is None


def test_a_task_toml_tomllib_refuses_with_another_error_is_refused_too() -> None:
    """tomllib reports an integer past Python's digit limit as a ValueError, not a
    TOMLDecodeError; it is refused like any unreadable task.toml, never a 500."""
    data = b'[task]\nname = "acme/widget"\ncount = ' + b"9" * 5000 + b"\n"

    refusal = secret_scan.toml_secrets(data, secret_scan.Findings())

    assert refusal is not None and refusal.startswith("task.toml is not valid TOML")
