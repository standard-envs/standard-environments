"""A stored run file leaves the store classified by its head and scrubbed."""

from __future__ import annotations

import gzip
import io
import json

import pytest

from ge_cli_core.file_scrub import (
    READ_BYTES,
    is_archive,
    is_compressed,
    scrubbed_run_file,
    scrubbed_text_chunks,
)
from ge_cli_core.scrubber import scrub

SECRET = "sk-proj-" + "A1b2C3d4E5f6G7h8" * 4
PEM = (
    "-----BEGIN RSA PRIVATE KEY-----\n"
    "MIIEowIBAAKCAQEAu1SU1LfVLPHCozMxH2Mo4lgOEePzNm0tRgeLezV6ffAt0gun\n"
    "-----END RSA PRIVATE KEY-----\n"
)
#: The first bytes of an apt index, `var/lib/apt/lists/*.lz4` (LZ4 frame format).
LZ4_FRAME = b"\x04\x22\x4d\x18\x64\x40\xa7"


def _served(body: bytes, name: str = "trial/agent/log.txt") -> bytes | None:
    """The bytes the route would serve for *body*, read in the store's chunks."""
    source = io.BufferedReader(io.BytesIO(body), buffer_size=READ_BYTES)
    chunks = scrubbed_run_file(source, name)
    return None if chunks is None else b"".join(chunks)


def test_a_text_file_comes_back_scrubbed() -> None:
    """A secret in a text file never leaves; the text around it does."""
    served = _served(f"before {SECRET} after\n".encode())

    assert served is not None
    assert SECRET.encode() not in served
    assert served.startswith(b"before ") and served.endswith(b" after\n")


def test_a_binary_file_is_scrubbed_with_its_bytes_intact() -> None:
    """A secret inside binary bytes is masked, and the other bytes survive."""
    body = b"\xff\xfe\x00" + SECRET.encode() + b"\x00\x01"

    served = _served(body, "trial/agent/core.bin")

    assert served is not None
    assert SECRET.encode() not in served
    assert served.startswith(b"\xff\xfe\x00") and served.endswith(b"\x00\x01")


def test_a_key_directly_after_a_letter_byte_is_masked() -> None:
    """Read as latin-1, 0xfe is the letter `þ`; a key beside it is still a key."""
    served = _served(b"\x00\xfe" + SECRET.encode() + b"\x00", "trial/core.bin")

    assert served is not None
    assert SECRET.encode() not in served


def test_a_secret_past_the_first_window_is_scrubbed() -> None:
    """The head read for sniffing is scrubbed with the rest of the file."""
    lines = [f"line {index}\n" for index in range(20_000)]
    body = ("".join(lines) + SECRET + "\n").encode()

    served = _served(body)

    assert served is not None
    assert SECRET.encode() not in served
    assert served.count(b"\n") == body.count(b"\n")


def test_an_empty_file_is_served_empty() -> None:
    """An empty file is text with nothing to scrub, as the route serves it."""
    assert _served(b"") == b""


@pytest.mark.parametrize(
    ("name", "body"),
    [
        ("trial/state/files/var/lib/apt/lists/x_Packages.lz4", b"plain"),
        ("trial/agent/renamed.bin", LZ4_FRAME),
        ("trial/agent/renamed.bin", gzip.compress(b"secret")),
    ],
    ids=["lz4-name", "lz4-magic", "gzip-magic"],
)
def test_a_compressed_file_is_refused_by_name_or_by_magic(
    name: str, body: bytes
) -> None:
    """A container hides its contents from the scrubber, so it is never served."""
    assert _served(body, name) is None


def test_lz4_is_a_compressed_format() -> None:
    """`.lz4` is held to the rule every other container already is."""
    assert is_archive("x_Packages.lz4")
    assert is_compressed("renamed.bin", LZ4_FRAME)


def test_a_binary_file_of_any_size_is_masked_at_its_own_length() -> None:
    """A binary of several windows is served whole: a secret that two reads split is
    masked, and no byte moves."""
    body = bytearray(READ_BYTES * 2 + 100)
    places = (READ_BYTES - 9, READ_BYTES * 2 - 1)
    for place in places:
        body[place - 40] = ord("\n")
        body[place : place + len(SECRET)] = SECRET.encode()

    served = _served(bytes(body), "trial/core.bin")

    for place in places:
        body[place : place + len(SECRET)] = b"*" * len(SECRET)
    assert served == bytes(body)


def test_a_forced_cut_keeps_a_same_length_mask_whole() -> None:
    """With no newline to cut at, a registered value across a full window is still held
    back and masked in place."""
    from ge_cli_core.scrubber import Scrubber

    value = "opaque-0123456789-value"
    text = "\x00" * 50 + value + "\x00" * 90
    scrubber = Scrubber([value]).same_length()

    served = "".join(
        scrubbed_text_chunks(
            [text], read_bytes=1, flush_chars=20, max_buffer_chars=60, scrubber=scrubber
        )
    )

    assert served == text.replace(value, "*" * len(value))


def test_a_binary_file_is_masked_as_it_is_read() -> None:
    """The first bytes leave before the file has been read to its end."""
    source = io.BytesIO(b"\x00\xff\n" * READ_BYTES)

    chunks = scrubbed_run_file(source, "trial/core.bin")

    assert chunks is not None and next(chunks)
    assert source.tell() < READ_BYTES * 3


@pytest.mark.parametrize(
    ("body", "name"),
    [
        (f"key {SECRET}\n".encode(), "trial/log.txt"),
        (f'{{"api_key": "{SECRET}", "ok": 1}}\n'.encode(), "trial/result.json"),
        (f"Authorization: Bearer {SECRET}\n".encode(), "trial/log.txt"),
        (f"before\n{PEM}after\n".encode(), "trial/log.txt"),
        (b"\xff\x00" + SECRET.encode() + b"\x00", "trial/core.bin"),
    ],
    ids=["token", "keyed-json", "bearer", "private-key", "binary"],
)
def test_a_second_scrub_changes_nothing(body: bytes, name: str) -> None:
    """Inputs frozen before staging moved were scrubbed once; a replay reads them
    through the job's scrub again, and an old citation through the route's."""
    once = _served(body, name)

    assert once is not None
    assert _served(once, name) == once


def test_a_registered_multi_line_secret_is_never_split_across_windows() -> None:
    """TM-03: a window cut at a newline inside a registered secret would leave both
    halves unmatched; the cut moves before the secret instead."""
    from ge_cli_core.scrubber import Scrubber

    secret = "first-half-Qx7vR2mT\nsecond-half-9pLw4ZbN"
    text = "a\n" * 40 + secret + "\nafter\n"
    windows = list(
        scrubbed_text_chunks(
            [text],
            read_bytes=8,
            flush_chars=len("a\n" * 40) + 22,
            scrubber=Scrubber([secret]),
        )
    )
    served = "".join(windows)
    assert "first-half" not in served and "second-half" not in served
    assert served.endswith("\nafter\n") and len(windows) > 1


OPAQUE = "opaque-provider-key-0123456789abcdef"


def test_a_cut_forced_at_the_buffer_limit_never_splits_a_registered_secret() -> None:
    """TM-03: a line with no safe newline is cut at the buffer limit; a key crossing
    that cut is held for the next window, where it is masked whole."""
    from ge_cli_core.scrubber import Scrubber

    text = "x" * 50 + OPAQUE + "y" * 50
    windows = list(
        scrubbed_text_chunks(
            [text],
            read_bytes=10,
            flush_chars=20,
            max_buffer_chars=60,
            scrubber=Scrubber([OPAQUE]),
        )
    )
    served = "".join(windows)
    assert served == "x" * 50 + "[redacted:credential]" + "y" * 50
    assert len(windows) > 1


JWT = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0"
    ".dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUTfrRmOdA"
)


def test_a_cut_forced_at_the_buffer_limit_never_splits_an_unregistered_jwt() -> None:
    """Handoff D (PR 1899): a JWT no scrubber registered, crossing the forced cut of
    a line with no safe newline, is masked whole once the windows are joined."""
    text = "x " * 25 + JWT + " y" * 40
    windows = list(
        scrubbed_text_chunks([text], read_bytes=10, flush_chars=20, max_buffer_chars=60)
    )
    served = "".join(windows)
    assert served == "x " * 25 + "[redacted:oauth-jwt]" + " y" * 40
    assert len(windows) > 1


#: Unregistered credentials each scrubber matcher masks: shapes, then keyed values.
UNREGISTERED = (
    "sk-proj-" + "Zq9Xv2Lm8Rt5Wp1Ks7Yb" * 2,
    "Authorization: Bearer   " + "Zq9Xv2Lm8Rt5Wp1Ks7Yb.~+/" * 2,
    '{"api_key": "correcthorse.battery staple 9f8e7d", "other": 1}',
    '"payload": "{\\"password\\": \\"correcthorse staple 9f8e7d\\"}"',
)


@pytest.mark.parametrize("credential", UNREGISTERED)
def test_a_forced_cut_at_any_offset_serves_what_one_scrub_serves(
    credential: str,
) -> None:
    """Handoff D (PR 1899): wherever the forced cut lands on a provider key, a bearer
    value or a keyed value, the joined windows equal one scrub of the whole text."""
    for pad in range(70):
        text = "x " * pad + credential + " y" * 40
        windows = list(
            scrubbed_text_chunks(
                [text], read_bytes=1, flush_chars=20, max_buffer_chars=60
            )
        )
        assert "".join(windows) == scrub(text) != text, pad


#: Lines whose cut, placed inside an innocuous pair, a value left open or a key block,
#: once paired the next window's quotes out of step and missed a later keyed value.
OUT_OF_STEP = (
    (
        '} { "client_secret" :   "spaced out value 123" }  eyJx "k": "v", }'
        'Bearerx ":": {"api_key": "correcthorse.battery staple 9f8e7d", "other": 1} '
        '{x  "abc}word'
    ),
    (
        '{"k": "v", Bearer"k": "v", }\\ "o": "{\\"p\\": \\"{\\\\\\"secret\\\\\\": '
        '\\\\\\"horsebattery77 staple\\\\\\"}\\"}" :\\": {"api_key": "correcthorse.'
        'battery staple 9f8e7d", "other": 1} abc,x  bearer Mn4Bv6Cx8Zl0Kj2Hg4Fd '
        "Bearer,x"
    ),
    (
        '"k-----BEGIN RSA PRIVATE KEY-----": "-----END RSA PRIVATE KEY----- '
        '"api_key": "secret value 99" tail tail tail'
    ),
)


@pytest.mark.parametrize(
    "line", OUT_OF_STEP, ids=["innocuous-pair", "open-value", "masked-key-block"]
)
def test_a_forced_cut_keeps_the_next_window_pairing_in_step(line: str) -> None:
    """Fuzzing handoff D: at every buffer size that cuts the line yet fits it in two
    (past two, an open match is cut, PR 2519), windows serve what one scrub does."""
    for limit in range(len(line) // 2 + 1, len(line)):
        windows = scrubbed_text_chunks(
            [line], read_bytes=1, flush_chars=limit // 3, max_buffer_chars=limit
        )
        assert "".join(windows) == scrub(line), limit


#: Lines whose every trailing quote or `Bearer` looks like an opening, yet hold nothing.
OPEN_LOOKING = (
    json.dumps(["ab", "", "cd e"] * 400),
    '"' * 4000,
    '\\"' * 2000,
    "Bearer " * 600,
)


@pytest.mark.parametrize(
    "line", OPEN_LOOKING, ids=["json", "quotes", "escaped", "bearer"]
)
def test_a_forced_cut_is_not_walked_back_through_a_line_of_quotes(line: str) -> None:
    """Verify (handoff D): a cut moved before one open-looking quote or `Bearer` is not
    moved again for the one before it, so such a line is still served in windows."""
    windows = list(
        scrubbed_text_chunks(
            [line], read_bytes=50, flush_chars=50, max_buffer_chars=600
        )
    )
    assert "".join(windows) == scrub(line)
    assert len(windows) >= len(line) // 1200 and max(map(len, windows)) <= 1200


def test_a_held_buffer_is_read_again_only_after_another_full_buffer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key block left open holds the buffer to the end of the line; that hold reads
    the buffer once per further full buffer, never once per read."""
    from ge_cli_core import file_scrub

    calls: list[int] = []
    real = file_scrub.before_open_match

    def counted(text: str, cut: int, longest: int | None = None) -> int:
        """The real hold-back, noting each call."""
        calls.append(cut)
        return real(text, cut, longest)

    monkeypatch.setattr(file_scrub, "before_open_match", counted)
    text = "-----BEGIN RSA PRIVATE KEY-----\n" + "word " * 120
    windows = list(
        scrubbed_text_chunks([text], read_bytes=1, flush_chars=20, max_buffer_chars=60)
    )
    assert "".join(windows) == scrub(text) and len(calls) <= len(text) // 60 + 1


def test_a_held_buffer_of_short_lines_is_read_again_only_after_another_full_buffer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR 2519 (pre-push review): a newline that cannot end an open key block starts no
    further full-buffer read, so a hold over short lines stays linear."""
    from ge_cli_core import file_scrub

    calls: list[int] = []
    real = file_scrub.before_open_match

    def counted(text: str, cut: int, longest: int | None = None) -> int:
        """The real hold-back, noting each call."""
        calls.append(cut)
        return real(text, cut, longest)

    monkeypatch.setattr(file_scrub, "before_open_match", counted)
    text = "-----BEGIN RSA PRIVATE KEY-----\n" + "word word\n" * 60
    windows = list(
        scrubbed_text_chunks([text], read_bytes=10, flush_chars=20, max_buffer_chars=60)
    )
    assert "".join(windows) == scrub(text) and len(calls) <= 3


@pytest.mark.parametrize(
    "line",
    [
        '"' + "A" * 1000,
        '{"api_key": "' + "A" * 1000,
        "-----BEGIN RSA PRIVATE KEY----- " + "A" * 1000,
        '{"image": "' + "A" * 1000 + '"}',
    ],
    ids=["quote", "open-key", "key-block", "long-string"],
)
def test_a_match_open_past_a_full_buffer_is_cut_like_any_line(line: str) -> None:
    """2026-11-21 (PR 2519): a match still open a full buffer after its start is no
    credential, so the line is served in windows of at most two buffers."""
    windows = list(
        scrubbed_text_chunks([line], read_bytes=1, flush_chars=20, max_buffer_chars=60)
    )
    assert "".join(windows) == scrub(line)
    assert len(windows) > 1 and max(map(len, windows)) <= 120


@pytest.mark.parametrize("offset", range(100, 121))
def test_a_released_hold_still_keeps_a_short_credential_whole(offset: int) -> None:
    """PR 2519 (Devin, Greptile): the release cuts only a match open a full buffer, so
    a JWT at the boundary inside a long open quote is still masked whole."""
    jwt = (
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0"
        ".dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUTfrRmOdA"
    )
    line = '"' + "a" * (offset - 2) + " " + jwt + " tail" * 40
    windows = list(
        scrubbed_text_chunks([line], read_bytes=1, flush_chars=20, max_buffer_chars=60)
    )
    assert "".join(windows) == scrub(line) and "eyJhbGci" not in "".join(windows)


def test_finding_a_cut_keeps_memory_near_the_size_of_the_text() -> None:
    """2026-11-21 (PR 2519, Codex): a line of alternating backslashes has a span every
    two characters; finding the cut never holds them all, which took 66x the text."""
    import tracemalloc

    from ge_cli_core import file_scrub

    text = "\\a" * (512 * 1024)
    tracemalloc.start()
    try:
        file_scrub.before_open_match(text, len(text) // 2)
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 8 * len(text)


def test_a_newline_after_a_held_match_is_served_without_waiting() -> None:
    """2026-11-21 (PR 2519): once a hold is open, the next newline still ends a window
    rather than waiting for the buffer to grow by another full buffer."""
    line = '"' + "A" * 70 + "\n"
    windows = list(
        scrubbed_text_chunks(
            [line + "short line\n" * 20],
            read_bytes=1,
            flush_chars=20,
            max_buffer_chars=60,
        )
    )
    assert windows[0] == line


def test_the_close_of_a_quotation_is_held_as_the_key_it_may_open() -> None:
    """PR 2519 (Devin, shown invalid): the scrub retries a closing quote as a key, so a
    window cut after `"hello"` would leave the value that key pairs with unmasked."""
    line = 'He said "hello" and the api_key": "correcthorse 9f8e" ' + "word " * 20
    assert "correcthorse" not in scrub(line)
    for limit in range(20, 52):  # cuts inside the 38-character pair, held whole
        windows = scrubbed_text_chunks(
            [line], read_bytes=1, flush_chars=limit // 3, max_buffer_chars=limit
        )
        assert "".join(windows) == scrub(line), limit


def test_a_secret_longer_than_the_window_is_not_cut_at_a_newline_inside_it() -> None:
    """A window shorter than a multi-line key holds only its start: the cut moves
    before that start, and the key is masked once the buffer holds all of it."""
    from ge_cli_core.scrubber import Scrubber

    secret = "\n".join(f"line-{index}-Qx7vR2mT9pLw4ZbN" for index in range(6))
    text = "a\n" * 4 + secret + "\nafter\n"
    scrubber = Scrubber([secret])
    assert scrubber.straddle(text[:40], 30) == 8
    served = "".join(
        scrubbed_text_chunks([text], read_bytes=8, flush_chars=24, scrubber=scrubber)
    )
    assert served == "a\n" * 4 + "[redacted:credential]\nafter\n"


class _Counted(str):
    """A text that counts the searches and slices made of it."""

    calls = 0

    def find(self, *args):  # type: ignore[no-untyped-def]
        """Count one search."""
        self.calls += 1
        return super().find(*args)

    def __getitem__(self, key):  # type: ignore[no-untyped-def]
        """Count one slice or index."""
        self.calls += 1
        return super().__getitem__(key)


def test_a_boundary_check_searches_each_form_a_bounded_number_of_times() -> None:
    """A few searches per encoded form, never one comparison per offset: the count of
    searches and slices over 130 KiB of ordinary lines stays under a hundred."""
    from ge_cli_core.scrubber import Scrubber

    line = "2026-11-15T01:00:00Z INFO worker step=%d status=ok duration_ms=412\n"
    text = _Counted("".join(line % index for index in range(2_000)))
    scrubber = Scrubber([OPAQUE])

    assert scrubber.straddle(text, text.rfind("\n") + 1) is None
    assert scrubber.straddle(text, len(text)) is None
    assert 0 < text.calls < 100


def test_a_forced_cut_never_splits_a_json_encoded_registered_secret() -> None:
    """A composite key written twice-encoded has no newline to cut
    at; the forced cut holds its escaped form back, and it is masked whole."""
    import json

    from ge_cli_core.scrubber import Scrubber

    secret = json.dumps(
        {"refresh_token": "opaqueRefresh-Q8w7E6r5T4y3U2", "account": "acct-private-1"}
    )
    encoded = json.dumps(json.dumps(secret))
    text = "x" * 380 + encoded + "y" * 380
    scrubber = Scrubber([secret])
    windows = list(
        scrubbed_text_chunks(
            [text],
            read_bytes=10,
            flush_chars=20,
            max_buffer_chars=400,
            scrubber=scrubber,
        )
    )
    served = "".join(windows)
    assert len(encoded) < 400 and len(windows) > 1
    assert "opaqueRefresh" not in served and "acct-private" not in served
    assert served == scrubber(text)


def test_a_secret_longer_than_the_buffer_limit_is_held_until_it_is_whole() -> None:
    """A buffer that is all the start of one registered key is not emitted at the
    forced cut: the window waits for the key's end and masks it whole."""
    from ge_cli_core.scrubber import Scrubber

    secret = "".join(f"{index:03d}-" for index in range(30))
    served = "".join(
        scrubbed_text_chunks(
            [secret + "tail"],
            read_bytes=10,
            flush_chars=20,
            max_buffer_chars=60,
            scrubber=Scrubber([secret]),
        )
    )
    assert served == "[redacted:credential]tail"


def test_a_forced_cut_before_an_embedded_json_credential_keeps_the_document_valid() -> (
    None
):
    """A streamed document whose forced cut lands on an embedded JSON credential still
    parses: the window that opens on the credential quotes its marker too."""
    from ge_cli_core.scrubber import Scrubber

    secret = json.dumps(
        {"refresh_token": "rt-opaque-0123456789abcdef", "account": "acct-1"}
    )
    document = json.dumps({"pad": "x" * 41, "auth": json.loads(secret), "n": 1})
    served = "".join(
        scrubbed_text_chunks(
            [document],
            read_bytes=8,
            flush_chars=8,
            max_buffer_chars=64,
            scrubber=Scrubber([secret]),
        )
    )
    assert json.loads(served) == {
        "pad": "x" * 41,
        "auth": "[redacted:credential]",
        "n": 1,
    }


def test_a_cut_after_a_json_credential_keeps_the_bracket_that_closes_its_array() -> (
    None
):
    """A registered JSON credential that ends an array is masked as a string wherever
    the read boundary falls, though the line after it is longer than a window."""
    from ge_cli_core.scrubber import Scrubber

    credential = json.dumps(
        {"access_token": "Qx7vR2mT9pLw4ZbN8cYh3KdF6sJg1HaEu5Vo0XiM"}
    )
    long_line = "y" * 3000
    for pad in range(150, 260):
        document = (
            '{"a": [\n' + '"x",\n' * pad + credential + f'\n], "b": "{long_line}"}}'
        )
        served = "".join(
            scrubbed_text_chunks(
                [document],
                read_bytes=256,
                flush_chars=1024,
                max_buffer_chars=16384,
                scrubber=Scrubber([credential]),
            )
        )
        assert json.loads(served)["a"][-1] == "[redacted:credential]", pad


def test_a_forced_cut_never_splits_an_se_api_key() -> None:
    """A forced window cut inside an unregistered SE key holds it back and masks it."""
    key = "".join(("ge", "-", "sk", "-", "0123456789ab", ".", "aB3_-" * 8, "xyz"))
    pad = "x" * 179 + " "
    text = pad + key + " " + "y" * 180
    windows = list(
        scrubbed_text_chunks(
            [text],
            read_bytes=10,
            flush_chars=20,
            max_buffer_chars=200,
        )
    )
    served = "".join(windows)
    expected = pad + "[redacted:se-api-key]" + " " + "y" * 180
    split_ok = len(windows) > 1
    masked_ok = key not in served and served == expected
    assert split_ok and masked_ok, f"split_ok={split_ok} masked_ok={masked_ok}"
