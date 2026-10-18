"""Streamed file digests: the one way to hash a file without holding it in memory."""

from __future__ import annotations

import hashlib
from pathlib import Path

#: Read size per chunk. Task payloads carry 400 MB recordings and runner source
#: bundles are over 100 MB; sha256 over chunks equals sha256 over the whole file.
CHUNK_BYTES = 1024 * 1024


def sha256_file(path: Path) -> tuple[str, int]:
    """Hex sha256 and byte size of `path`, read one chunk at a time."""
    hasher = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        while chunk := handle.read(CHUNK_BYTES):
            hasher.update(chunk)
            size += len(chunk)
    return hasher.hexdigest(), size
