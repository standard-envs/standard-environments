"""Committed repository blob decisions with input-aware GitHub and CAS doubles."""

import asyncio
import hashlib
import io
from uuid import UUID

import pytest
import sqlalchemy as sa
from selected_reads_support import passes

from ge_api.db.tables import RepoBlobObject
from ge_api.services import repo_blobs as service
from ge_core.github_app import TreeEntry
from ge_core.ports.storage import StoredObject
from ge_core.storage_stream import CorruptObject

SOURCE = UUID("00000000-0000-0000-0000-000000000001")
OTHER = UUID("00000000-0000-0000-0000-000000000002")


def git_sha(data):
    """Hash the Git blob header and bytes."""
    return hashlib.sha1(
        b"blob %d\0" % len(data) + data, usedforsecurity=False
    ).hexdigest()


def digest(data):
    """Hash content for the store's address."""
    return "sha256:" + hashlib.sha256(data).hexdigest()


def row(source, sha, data):
    """A transient CAS mapping with the columns required by the schema."""
    return RepoBlobObject(
        source_id=source, blob_sha=sha, digest=digest(data), size_bytes=len(data)
    )


class BlobRows:
    """Answer blob reads and inserts using the supplied statement and transient rows."""

    def __init__(self, rows=()):
        """Keep the initial source-specific mappings."""
        self.rows = list(rows)
        self.inserts = []

    async def scalars(self, statement):
        """Return rows passing the supplied source and blob filter."""
        assert statement.column_descriptions[0]["entity"] is RepoBlobObject
        return [item for item in self.rows if passes(item, statement)]

    async def execute(self, statement):
        """Apply the actual insert's values and conflict target."""
        assert statement.entity_description["entity"] is RepoBlobObject
        values = {key.key: value.value for key, value in statement._values.items()}
        conflict = statement._post_values_clause
        assert isinstance(conflict, sa.dialects.postgresql.dml.OnConflictDoNothing)
        target = conflict.inferred_target_elements or [
            column.key for column in RepoBlobObject.__table__.primary_key
        ]
        existing = next(
            (
                item
                for item in self.rows
                if all(getattr(item, key) == values[key] for key in target)
            ),
            None,
        )
        if existing is None:
            self.rows.append(RepoBlobObject(**values))
        self.inserts.append(values)
        return None


class MemoryStore:
    """Store and retrieve actual bytes by their content address."""

    def __init__(self, *bodies):
        """Seed only these addressable bodies."""
        self.bodies = {digest(data): data for data in bodies}
        self.puts = []
        self.reads = []

    async def put_bytes(self, data):
        """Store the bytes supplied and return their digest and size."""
        self.puts.append(data)
        self.bodies[digest(data)] = data
        return StoredObject(digest=digest(data), size_bytes=len(data))

    async def put_stream(self, reader, *, size):
        """Consume the stream and reject a size different from its declaration."""
        data = await asyncio.to_thread(reader.read)
        if len(data) != size:
            raise CorruptObject("wrong size")
        return await self.put_bytes(data)

    def open_reader(self, key, *, expected_size):
        """Read only a stored digest with the expected size."""
        self.reads.append((key, expected_size))
        data = self.bodies[key]
        assert len(data) == expected_size
        return io.BytesIO(data)


class GithubBlobs:
    """Expose the named GitHub blob as a closeable async iterator."""

    def __init__(self, body, sha):
        """Keep bytes under one repository and SHA."""
        self.body, self.sha = body, sha
        self.calls = []
        self.closed = 0

    def blob(self, token, name, sha):
        """Open only the blob named by the token, repository and SHA."""
        self.calls.append((token, name, sha))
        assert (token, name, sha) == ("repo-token", "owner/repo", self.sha)

        async def chunks():
            """Yield the body in two pieces and record closure."""
            try:
                yield self.body[:2]
                yield self.body[2:]
            finally:
                self.closed += 1

        return chunks()


@pytest.mark.parametrize("case", ["cached", "cached-large", "cold-small", "cold-large"])
async def test_committed_blob_uses_correct_source_copy_or_github(monkeypatch, case):
    """Only a kept copy for this source and SHA can bypass GitHub."""
    data = b"hello"
    sha = git_sha(data)
    cached = case.startswith("cached")
    large = case.endswith("large")
    monkeypatch.setattr(service, "MAX_FILE_BYTES", 4 if large else 10)
    decoys = [row(OTHER, sha, b"other-owner"), row(SOURCE, "f" * 40, b"other-sha")]
    session = BlobRows(([row(SOURCE, sha, data)] if cached else []) + decoys)
    store, github = (
        MemoryStore(data) if cached else MemoryStore(),
        GithubBlobs(data, sha),
    )
    entry = TreeEntry("readme.md", "100644", "blob", sha, len(data))
    stream = await service.committed_blob(
        session, store, github, "repo-token", "owner/repo", SOURCE, entry
    )
    assert b"".join([part async for part in stream]) == data
    if cached:
        assert github.calls == [] and store.puts == [] and session.inserts == []
        assert store.reads == [(digest(data), len(data))]
    elif large:
        assert github.calls == [("repo-token", "owner/repo", sha)]
        assert store.puts == [] and session.inserts == [] and store.reads == []
        assert github.closed == 1
    else:
        assert github.calls == [("repo-token", "owner/repo", sha)]
        assert store.puts == [data] and store.reads == [(digest(data), len(data))]
        assert [
            (item.source_id, item.blob_sha, item.digest, item.size_bytes)
            for item in session.rows
            if item.source_id == SOURCE and item.blob_sha == sha
        ] == [(SOURCE, sha, digest(data), len(data))]
        assert github.closed == 1


async def test_keep_blob_stores_bytes_and_conflict_preserves_existing_mapping():
    """A concurrent winning mapping is not overwritten by a later CAS put."""
    data, winner = b"new bytes", b"winning bytes"
    sha = git_sha(data)
    existing = row(SOURCE, sha, winner)
    session, store = BlobRows([existing, row(OTHER, sha, b"decoy")]), MemoryStore()
    result = await service.keep_blob(session, store, SOURCE, sha, data)
    assert result == StoredObject(digest=digest(data), size_bytes=len(data))
    assert store.puts == [data]
    assert [(item.source_id, item.blob_sha, item.digest) for item in session.rows] == [
        (SOURCE, sha, digest(winner)),
        (OTHER, sha, digest(b"decoy")),
    ]
    assert session.inserts == [
        {
            "source_id": SOURCE,
            "blob_sha": sha,
            "digest": digest(data),
            "size_bytes": len(data),
        }
    ]


async def test_committed_blob_rejects_wrong_github_bytes_without_caching():
    """Bytes with a different Git hash are never placed in CAS or recorded."""
    sha, data = git_sha(b"expected"), b"wrong"
    session, store, github = BlobRows(), MemoryStore(), GithubBlobs(data, sha)
    entry = TreeEntry("readme.md", "100644", "blob", sha, len(data))
    with pytest.raises(service.WorkspaceRefused, match="other bytes"):
        await service.committed_blob(
            session, store, github, "repo-token", "owner/repo", SOURCE, entry
        )
    assert store.puts == [] and session.inserts == [] and github.closed == 1


async def test_copy_blob_rejects_body_longer_than_tree_and_closes_stream():
    """A body crossing the tree length is refused before storage."""
    observed, closed = [], []

    class OverflowingGithub:
        """Stream more than the declared size in several chunks."""

        def blob(self, token, name, sha):
            """Open the one named blob and track consumed chunks and closure."""
            assert (token, name, sha) == ("repo-token", "owner/repo", "a" * 40)

            async def chunks():
                """Reveal whether copying reads beyond the oversized chunk."""
                try:
                    for chunk in (b"12", b"34", b"never"):
                        observed.append(chunk)
                        yield chunk
                finally:
                    closed.append(True)

            return chunks()

    github, store = OverflowingGithub(), MemoryStore()
    entry = TreeEntry("readme.md", "100644", "blob", "a" * 40, 3)
    with pytest.raises(ValueError, match="not the 3 bytes"):
        await service.copy_blob(store, github, "repo-token", "owner/repo", entry)
    assert store.puts == [] and observed == [b"12", b"34"] and closed == [True]


async def test_copy_blob_translates_corrupt_stream_size(monkeypatch):
    """A streaming size error names the tree entry and declared length."""
    data = b"four"
    github, store = GithubBlobs(data, git_sha(data)), MemoryStore()
    entry = TreeEntry("readme.md", "100644", "blob", github.sha, 5)
    monkeypatch.setattr(service, "SMALL_OBJECT_BYTES", 4)
    with pytest.raises(ValueError, match="readme.md is not the 5 bytes") as error:
        await service.copy_blob(store, github, "repo-token", "owner/repo", entry)
    assert isinstance(error.value.__cause__, CorruptObject)
    assert github.closed == 1
