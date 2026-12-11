"""Bounded ATIF source reads and structured credential masking."""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Sequence
from pathlib import Path
from typing import IO

from ge_cli_core.scrubber import scrub_structure
from ge_core.native_trace import mask_text

#: ATIF is optional: cap its parsing and structural copies, never native retention.
MAX_ATIF_BYTES = 8 * 1024 * 1024
MAX_ATIF_DEPTH = 64
MAX_ATIF_TOKENS = 100_000


class AtifLimitExceeded(ValueError):
    """ATIF processing exceeded its byte, nesting or structural-token budget."""


def atif_bytes_from_stream(
    incoming: IO[bytes], identity: tuple[int, int] | None = None
) -> bytes:
    """Bound bytes and JSON complexity from an already-opened regular descriptor."""
    info = os.fstat(incoming.fileno())
    if not stat.S_ISREG(info.st_mode) or (
        identity is not None and (info.st_dev, info.st_ino) != identity
    ):
        raise ValueError("not the file that was checked")
    if info.st_size > MAX_ATIF_BYTES:
        raise AtifLimitExceeded("ATIF source exceeds its byte limit")
    data = incoming.read(MAX_ATIF_BYTES + 1)
    if len(data) > MAX_ATIF_BYTES:
        raise AtifLimitExceeded("ATIF source exceeds its byte limit")
    depth = tokens = 0
    quoted = escaped = False
    for char in data:
        if quoted and char in (10, 13):
            quoted = escaped = False
        elif quoted:
            if escaped:
                escaped = False
            elif char == 92:
                escaped = True
            elif char == 34:
                quoted = False
        elif char == 34:
            quoted = True
        elif char in b"{}[],:":
            tokens += 1
            if char in b"{[":
                depth += 1
            elif char in b"}]":
                depth = max(0, depth - 1)
            if depth > MAX_ATIF_DEPTH or tokens > MAX_ATIF_TOKENS:
                raise AtifLimitExceeded("ATIF source exceeds its structural limit")
    return data


def atif_bytes(source: Path, identity: tuple[int, int] | None = None) -> bytes:
    """Bound bytes and JSON complexity from a verified regular descriptor."""
    flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(source, flags), "rb") as incoming:
        return atif_bytes_from_stream(incoming, identity)


def mask_trajectory(source: Path, target: IO[str], material: Sequence[str]) -> None:
    """Mask bounded ATIF keys and values while retaining valid JSON structure."""
    value = json.loads(atif_bytes(source))
    json.dump(scrub_structure(value, lambda text: mask_text(text, material)), target)
