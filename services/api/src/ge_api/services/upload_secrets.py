"""The credential check on a streamed upload, after its files are stored and before
anything indexes them: the rules `ge push` applies on the author's machine."""

from __future__ import annotations

import asyncio
import io
from collections.abc import Callable, Sequence
from typing import Any

from ge_api.services.bundle_stream import StreamedBundle, UploadRefused
from ge_core.ports.storage import ObjectStorage
from ge_core.secret_scan import (
    ARCHIVE_SUFFIXES,
    InspectionBudget,
    LeakScan,
    OverBudget,
    add_finding,
    allow_matcher,
    platform_key,
    scan_archive_file,
    secret_name,
    toml_secrets,
)
from ge_core.storage_stream import SMALL_OBJECT_BYTES, STREAM_CHUNK_BYTES

#: `allow` globs one upload may pass, and the length of each; real ones name a path.
MAX_ALLOW_GLOBS = 64
MAX_ALLOW_GLOB_CHARS = 512


class SecretsRefused(UploadRefused):
    """The upload holds what looks like a credential and no `allow` glob covers it."""


class _StoredObject(io.RawIOBase):
    """One stored object read by ranges, so archive readers may seek without the
    whole object in memory; blocking, like `read_range`."""

    def __init__(self, storage: ObjectStorage, digest: str, size: int) -> None:
        """Read *size* bytes of *digest* from *storage*."""
        super().__init__()
        self._storage = storage
        self._digest = digest
        self._size = size
        self._position = 0

    def readable(self) -> bool:
        """This reader only reads."""
        return True

    def seekable(self) -> bool:
        """Any offset may be read next."""
        return True

    def tell(self) -> int:
        """Where the next read starts."""
        return self._position

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        """Set where the next read starts."""
        base = {io.SEEK_SET: 0, io.SEEK_CUR: self._position, io.SEEK_END: self._size}
        self._position = max(0, base[whence] + offset)
        return self._position

    def readinto(self, target: Any) -> int:
        """Fill *target* from the object at the current offset; 0 at its end."""
        end = min(self._position + len(target), self._size)
        if end <= self._position:
            return 0
        data = self._storage.read_range(self._digest, self._position, end - 1)
        target[: len(data)] = data
        self._position += len(data)
        return len(data)


def member_scan(key_prefix: str) -> Callable[[str], LeakScan]:
    """The byte check `store_streamed_bundle` runs on each file as it streams in."""
    platform = platform_key(key_prefix)
    return lambda path: LeakScan(path, platform)


def _reasons(
    storage: ObjectStorage, streamed: StreamedBundle, key_prefix: str
) -> list[str]:
    """Every finding for the stored files, worded as `ge push` words them (thread);
    every archive in the upload shares one inspection budget."""
    platform = platform_key(key_prefix)
    budget = InspectionBudget()
    spent: str | None = None  # once the budget runs out, no further archive is opened
    out: list[str] = []
    for entry in streamed.entries:
        if entry.directory or entry.digest is None:
            continue
        path, size = entry.path, entry.size or 0
        if secret_name(path):
            add_finding(out, f"{path}: credential file name")
            continue
        if path in streamed.flagged:
            add_finding(out, f"{path}: looks like a credential")
        if path.lower().endswith(ARCHIVE_SUFFIXES) and spent is not None:
            add_finding(out, f"{path}: not inspected, {spent}")
        elif path.lower().endswith(ARCHIVE_SUFFIXES):
            raw = _StoredObject(storage, entry.digest, size)
            with io.BufferedReader(raw, buffer_size=STREAM_CHUNK_BYTES) as handle:
                try:
                    scan_archive_file(handle, path, size, 0, platform, out, budget)
                except OverBudget as exc:
                    spent = str(exc)
                    add_finding(out, f"{path}: {exc}")
        # A task.toml past the parse cap is refused by name when it is parsed.
        if path == "task.toml" and 0 < size <= SMALL_OBJECT_BYTES:
            for reason in toml_secrets(storage.read_range(entry.digest, 0, size - 1)):
                add_finding(out, reason)
    return out


async def check_upload_secrets(
    storage: ObjectStorage,
    streamed: StreamedBundle,
    *,
    key_prefix: str,
    allow: Sequence[str] = (),
) -> list[str]:
    """Refuse *streamed* when a finding matches no *allow* glob; returns the findings
    the globs allowed."""
    patterns = list(allow)
    if len(patterns) > MAX_ALLOW_GLOBS or any(
        len(pattern) > MAX_ALLOW_GLOB_CHARS for pattern in patterns
    ):
        raise UploadRefused(
            f"pass at most {MAX_ALLOW_GLOBS} allow globs of at most "
            f"{MAX_ALLOW_GLOB_CHARS} characters each"
        )
    reasons = await asyncio.to_thread(_reasons, storage, streamed, key_prefix)
    allowed = allow_matcher(patterns)
    if refused := [reason for reason in reasons if not allowed(reason)]:
        raise SecretsRefused(
            "the upload looks like it holds credentials (allow a path you checked "
            "with ge push --allow; a ge from before the server check does not send "
            "--allow, so update it): " + "; ".join(refused[:10])
        )
    return [reason for reason in reasons if allowed(reason)]
