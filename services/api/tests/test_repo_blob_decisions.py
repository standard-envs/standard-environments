"""Decisions in `repo_blobs`: a blob's git sha, and whether GitHub's bytes are it."""

from __future__ import annotations

import asyncio
import hashlib
import re
from typing import IO
from uuid import uuid4

import pytest

from ge_api.db.tables.repo_sources import RepoBlobObject
from ge_api.services.prompt_discovery import BlobTooLarge, WorkspaceRefused
from ge_api.services.repo_blobs import (
    blob_sha,
    copy_blob,
    fetch_verified_blob,
    kept_blobs,
)
from ge_cli_core.secret_scan import LeakScan
from ge_core.github_app import GithubFileMissing, TreeEntry
from ge_core.ports.storage import StoredObject

DIGEST = "sha256:" + "ab" * 32


def git_blob(data: bytes) -> str:
    """Git's own blob id, independent of `blob_sha`."""
    header = b"blob %d\0" % len(data)
    return hashlib.sha1(header + data, usedforsecurity=False).hexdigest()


class _Git:
    """GitHub blob bytes, or a missing object."""

    def __init__(self, parts: tuple[bytes, ...], *, missing: bool = False) -> None:
        """The chunks `blob` yields, unless the object is gone."""
        self.parts = parts
        self.missing = missing

    def blob(self, token: str, full_name: str, sha: str):
        """An async stream of the staged chunks."""
        del token, full_name, sha
        if self.missing:
            raise GithubFileMissing("gone")

        async def chunks():
            """Yield each staged part."""
            for part in self.parts:
                yield part

        return chunks()


class _Store:
    """A store that records the bytes it is given."""

    def __init__(self) -> None:
        """Nothing stored yet."""
        self.data = b""

    async def put_bytes(self, data: bytes) -> StoredObject:
        """Keep *data* and name it with a fixed digest."""
        self.data = data
        return StoredObject(digest=DIGEST, size_bytes=len(data))

    async def put_stream(self, reader: IO[bytes], *, size: int) -> StoredObject:
        """Read a streamed body off the loop and keep those bytes."""
        data = await asyncio.to_thread(reader.read, size)
        self.data = data
        return StoredObject(digest=DIGEST, size_bytes=len(data))


class _Kept:
    """Rows `kept_blobs` would have read."""

    def __init__(self, rows: list[RepoBlobObject]) -> None:
        """The copies already recorded."""
        self.rows = rows

    async def scalars(self, statement: object) -> list[RepoBlobObject]:
        """Return those rows."""
        del statement
        return self.rows


def test_blob_sha_is_gits_blob_id() -> None:
    """The id is git's header plus the bytes, not a raw hash of the bytes."""
    assert blob_sha(b"hello") == git_blob(b"hello")
    assert (
        blob_sha(b"hello") != hashlib.sha1(b"hello", usedforsecurity=False).hexdigest()
    )


async def test_a_blob_past_the_cap_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """A chunk that crosses the prompt cap never becomes the returned bytes."""
    monkeypatch.setattr("ge_api.services.repo_blobs.MAX_FILE_BYTES", 4)
    data = b"12345"
    with pytest.raises(BlobTooLarge, match="exceeds 4 bytes"):
        await fetch_verified_blob(
            _Git((data,)), "token", "example/repo", git_blob(data)
        )


async def test_a_missing_blob_is_refused() -> None:
    """GitHub dropping the object is a workspace refusal, not a missed file."""
    sha = "c" * 40
    with pytest.raises(WorkspaceRefused, match=sha):
        await fetch_verified_blob(_Git((), missing=True), "token", "example/repo", sha)


async def test_bytes_that_are_not_the_named_blob_are_refused() -> None:
    """A body whose git id is not the requested sha is refused."""
    with pytest.raises(WorkspaceRefused, match="other bytes"):
        await fetch_verified_blob(_Git((b"hello",)), "token", "example/repo", "d" * 40)


async def test_bytes_that_match_the_sha_are_returned() -> None:
    """The verified body is the bytes GitHub sent."""
    data = b"hello"
    found = await fetch_verified_blob(
        _Git((data,)), "token", "example/repo", git_blob(data)
    )
    assert found == data


def _entry(path: str, size: int, sha: str) -> TreeEntry:
    """A blob the copy hashes against *sha*."""
    return TreeEntry(path, "100644", "blob", sha, size)


async def test_a_short_blob_is_refused() -> None:
    """Fewer bytes than the tree declared is a refusal, and nothing is stored."""
    store = _Store()
    entry = _entry("readme.txt", 5, "e" * 40)
    with pytest.raises(ValueError, match="not the 5 bytes"):
        await copy_blob(store, _Git((b"hi",)), "token", "example/repo", entry)
    assert store.data == b""


async def test_a_blob_is_verified_only_when_its_hash_matches() -> None:
    """The copy says whether the bytes are the sha the tree named."""
    data = b"hello"
    mismatch = _Store()
    entry = _entry("readme.txt", len(data), "f" * 40)
    copied = await copy_blob(mismatch, _Git((data,)), "token", "example/repo", entry)
    assert copied.verified is False
    assert mismatch.data == data
    matched = _entry("readme.txt", len(data), git_blob(data))
    match = _Store()
    copied = await copy_blob(match, _Git((data,)), "token", "example/repo", matched)
    assert copied.verified is True
    assert match.data == data


async def test_a_blob_over_the_small_object_size_is_streamed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A larger blob is stored from the stream, and its hash still decides."""
    monkeypatch.setattr("ge_api.services.repo_blobs.SMALL_OBJECT_BYTES", 4)
    data = b"12345"
    store = _Store()
    copied = await copy_blob(
        store,
        _Git((data,)),
        "token",
        "example/repo",
        _entry("readme.txt", len(data), git_blob(data)),
    )
    assert copied.verified is True
    assert store.data == data


async def test_a_credential_scan_flags_the_copy() -> None:
    """A scan that finds a credential is recorded on the copy."""
    data = b"OPENAI_API_KEY=vendor-secret-with-no-known-prefix\n"
    entry = _entry("app/.env.example", len(data), git_blob(data))
    scan = LeakScan("app/.env.example", re.compile("no-such-platform"))
    copied = await copy_blob(
        _Store(), _Git((data,)), "token", "example/repo", entry, scan
    )
    assert copied.flagged is True


async def test_an_empty_sha_list_keeps_nothing() -> None:
    """No sha asked for is no copy, even when the session holds rows."""
    row = RepoBlobObject(
        source_id=uuid4(), blob_sha="a" * 40, digest=DIGEST, size_bytes=1
    )
    assert await kept_blobs(_Kept([row]), row.source_id, []) == {}


async def test_a_kept_row_is_the_stored_object() -> None:
    """A recorded row comes back as the digest and size it stored."""
    row = RepoBlobObject(
        source_id=uuid4(), blob_sha="a" * 40, digest=DIGEST, size_bytes=5
    )
    found = await kept_blobs(_Kept([row]), row.source_id, [row.blob_sha])
    assert found[row.blob_sha] == StoredObject(digest=DIGEST, size_bytes=5)
