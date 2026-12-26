"""How a stored run file leaves the store, classified then scrubbed: the download
route and a plugin run's staging share this, so both serve the same bytes."""

from __future__ import annotations

import codecs
import mimetypes
import re
from collections.abc import Callable, Iterable, Iterator
from functools import partial
from itertools import chain
from typing import IO, cast

from ge_cli_core.scrub_cuts import before_open_match
from ge_cli_core.scrubber import Scrubber, scrub

#: Bump when what a served file's scrub removes changes: stored copies of served text,
#: such as trial records, are rebuilt on it, and the display keeps its own version.
SCRUB_VERSION = 4
#: The leading bytes a file's type is sniffed from.
SNIFF_BYTES = 8 * 1024
#: Download streaming: read size and scrubber-window bounds (140.C);
#: `MAX_BUFFER_CHARS` is the no-safe-cut-point escape hatch.
READ_BYTES = 1024 * 1024
FLUSH_CHARS = 1024 * 1024
MAX_BUFFER_CHARS = 16 * 1024 * 1024

#: `bearer` whose `\s+` may have swallowed the newline we want to cut at.
_DANGLING_BEARER = re.compile(r"[Bb][Ee][Aa][Rr][Ee][Rr]\s*$")

_ARCHIVE_SUFFIXES = (
    ".7z",
    ".bz2",
    ".gz",
    ".lz4",
    ".rar",
    ".tar",
    ".tar.bz2",
    ".tar.gz",
    ".tar.xz",
    ".tgz",
    ".txz",
    ".xz",
    ".zip",
)

#: gzip, zip, bzip2, xz, zstd, 7z, rar, lz4: content a byte scrubber cannot see into.
_COMPRESSED_MAGIC = (
    b"\x1f\x8b",
    b"PK\x03\x04",
    b"PK\x05\x06",
    b"BZh",
    b"\xfd7zXZ\x00",
    b"\x28\xb5\x2f\xfd",
    b"7z\xbc\xaf\x27\x1c",
    b"Rar!\x1a\x07",
    b"\x04\x22\x4d\x18",
)


def is_archive(name: str) -> bool:
    """Whether *name* ends in a container's suffix."""
    lowered = name.lower()
    return any(lowered.endswith(suffix) for suffix in _ARCHIVE_SUFFIXES)


def is_compressed(name: str, head: bytes) -> bool:
    """A container by its suffix or its magic bytes, or a tar by its header."""
    return (
        is_archive(name)
        or head.startswith(_COMPRESSED_MAGIC)
        or head[257:262] == b"ustar"
    )


def media_type_of(name: str) -> str:
    """The media type *name* implies."""
    lowered = name.lower()
    if lowered.endswith(".md"):
        return "text/markdown"
    if lowered.endswith((".tar.gz", ".tgz")):
        return "application/gzip"
    guessed, _ = mimetypes.guess_type(name)
    return guessed or "application/octet-stream"


def readable_media(media_type: str) -> bool:
    """Whether *media_type* is text a reader can show."""
    return media_type.startswith("text/") or media_type in {
        "application/json",
        "application/xml",
    }


def is_previewable(head: bytes, media_type: str) -> bool:
    """Text by its declared type, or by a head that decodes and holds no NUL."""
    if readable_media(media_type):
        return True
    if b"\x00" in head:
        return False
    try:
        codecs.getincrementaldecoder("utf-8")("strict").decode(head, final=False)
    except UnicodeDecodeError:
        return False
    return True


def classify(
    name: str, head: bytes, *, media_type: str | None = None
) -> tuple[bool, bool]:
    """A file's (previewable, downloadable); a compressed container hides its
    contents from the scrubber (PR 445 T10), so it is neither."""
    compressed = is_compressed(name, head)
    previewable = not compressed and is_previewable(
        head, media_type or media_type_of(name)
    )
    return previewable, not compressed


def scrubbed_text_chunks(
    chunks: Iterable[str],
    *,
    read_bytes: int = READ_BYTES,
    flush_chars: int = FLUSH_CHARS,
    max_buffer_chars: int = MAX_BUFFER_CHARS,
    scrubber: Callable[[str], str] = scrub,
) -> Iterator[str]:
    """Keep the existing secret-safe windows bounded even for large JSON strings."""
    buffer = ""
    # A held buffer is looked at again at its next newline or once it grew by another
    # full buffer, so a long hold reads it a bounded number of times.
    wait = flush_chars
    for chunk in chunks:
        for offset in range(0, len(chunk), read_bytes):
            piece = chunk[offset : offset + read_bytes]
            buffer += piece
            if len(buffer) < wait and (wait == flush_chars or "\n" not in piece):
                continue
            cut = _safe_cut(buffer)
            if cut is not None:
                cut = before_registered_secret(buffer, cut, scrubber)
            if cut is None:
                # Review (PR 2568, Devin) shown invalid: a newline still runs
                # `_safe_cut`, whose `str.count` passes took 6 ms on a 32 MiB hold;
                # the costly forced-cut search is what waits here.
                if len(buffer) < max(max_buffer_chars, wait):
                    continue  # a newline that cut nothing does not end a held wait
                # No safe newline in a full buffer: cut at its end, holding back the
                # start of a registered secret, shape match or keyed value it splits.
                cut = _before_split_match(buffer, len(buffer), scrubber)
                if cut is None and len(buffer) >= 2 * max_buffer_chars:
                    # A match open a full buffer past its start is no credential, so it
                    # alone is cut through (principal, 2026-11-21, PR 2519).
                    cut = _before_split_match(
                        buffer, len(buffer), scrubber, longest=max_buffer_chars
                    )
                if cut is None:
                    # Review (PR 1899), shown invalid: the whole buffer is the start of
                    # one registered secret and waits for its end, so it can pass
                    # `max_buffer_chars` by that secret's length, which the scrubber
                    # already holds several times over in the secret's encoded forms.
                    wait = len(buffer) + max_buffer_chars
                    continue
            yield scrubber(buffer[:cut])
            buffer = buffer[cut:]
            wait = flush_chars
    if buffer:
        yield scrubber(buffer)


def _before_split_match(
    buffer: str, cut: int, scrubber: Callable[[str], str], longest: int | None = None
) -> int | None:
    """*cut* moved back before any registered secret, or shape match or keyed value
    shorter than *longest*, it splits; None when that leaves nothing to emit."""
    while True:
        held = before_open_match(buffer, cut, longest)
        moved = before_registered_secret(buffer, held, scrubber)
        if moved is None or moved == held:
            return moved
        cut = moved


def before_registered_secret(
    buffer: str, cut: int, scrubber: Callable[[str], str]
) -> int | None:
    """*cut* moved back before any registered secret it splits (a multi-line one can
    span a newline); None when that leaves nothing to emit."""
    straddle = getattr(scrubber, "straddle", None)
    while callable(straddle) and cut and (start := straddle(buffer, cut)) is not None:
        cut = start
    return cut or None


def _safe_cut(buffer: str) -> int | None:
    """The largest newline no scrubber pattern can straddle (`bearer`, a PEM block, a
    key and its value, a closed value and what follows it), or ``None``."""
    end = len(buffer)
    for _ in range(4):
        index = buffer.rfind("\n", 0, end)
        if index < 0:
            return None
        head = buffer[: index + 1]
        if head.count("-----BEGIN ") != head.count("-----END "):
            return None
        if not _DANGLING_BEARER.search(head[-16:]) and not _splits_keyed_value(
            buffer, index + 1
        ):
            return index + 1
        end = index
    return None


def _splits_keyed_value(buffer: str, cut: int) -> bool:
    """Whether *cut* falls between a JSON key, its `:` and its value, or between a
    closed object or array and the `,`, `]` or `}` after it, which masking reads."""
    before = cut - 1
    while before >= 0 and buffer[before].isspace():
        before -= 1
    after = cut
    while after < len(buffer) and buffer[after].isspace():
        after += 1
    previous = buffer[before] if before >= 0 else ""
    if previous == ":":
        return True
    if previous in ("}", "]"):
        # What follows a registered JSON credential tells a value from a line of text.
        return after == len(buffer) or buffer[after] in ",]}"
    # A key closed before the newline whose `:` follows after it; past the
    # buffer's end the next character is unknown, so that is unsafe too.
    return previous == '"' and (after == len(buffer) or buffer[after] == ":")


def _decoded(chunks: Iterable[bytes]) -> Iterator[str]:
    """*chunks* as text, never splitting a UTF-8 sequence."""
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    for chunk in chunks:
        yield decoder.decode(chunk)
    yield decoder.decode(b"", final=True)


def scrubbed_binary_chunks(
    chunks: Iterable[bytes], *, scrubber: Callable[[str], str] = scrub
) -> Iterator[bytes]:
    """A binary file masked in the windows text is, each mask as long as what it covers,
    so no byte of the file moves."""
    # `scrub` registers no secret, as an empty `Scrubber` does not. Review (2026-12-26),
    # shown invalid: every caller passes `scrub` or a `Scrubber`, and any other callable
    # must fail here, because shapes alone would drop the secrets it masks.
    masks = Scrubber() if scrubber is scrub else cast(Scrubber, scrubber)
    text = (chunk.decode("latin-1") for chunk in chunks)
    for masked in scrubbed_text_chunks(text, scrubber=masks.same_length()):
        yield masked.encode("latin-1")


def scrubbed_run_file(reader: IO[bytes], name: str) -> Iterator[bytes] | None:
    """*reader*'s file as the download route serves it; None for a file it refuses.
    Blocking, and only as much of the file is read as its class needs."""
    head = reader.read(SNIFF_BYTES)
    previewable, downloadable = classify(name, head)
    if not downloadable:
        return None
    chunks = chain((head,), iter(partial(reader.read, READ_BYTES), b""))
    if previewable:
        return (text.encode() for text in scrubbed_text_chunks(_decoded(chunks)))
    return scrubbed_binary_chunks(chunks)
