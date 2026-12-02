"""Concurrency and cleanup at the carried-generation proof boundary."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import BinaryIO, cast
from uuid import uuid4

import pytest
import sqlalchemy as sa
from harbor_dataset_test_support import session_scope_for
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.canonical_datasets import DatasetCasGenerationProof
from ge_api.services import dataset_cas_generation_proofs
from ge_api.services.dataset_cas_generation_proofs import (
    verify_carried_generations,
    verify_reader,
)
from ge_core.layer_manifest import digest_bytes
from ge_core.storage_stream import CorruptObject, VerifyingReader


class _Media:
    """Real SHA-256 readers over media released by the test one object at a time."""

    def __init__(self, count: int, *, width: int = 4) -> None:
        """Offer *count* objects from a store that allows *width* in flight."""
        self.upload_concurrency = width
        self.opened: list[str] = []
        self.errors: dict[str, BaseException] = {}
        self.recheck_error: Exception | None = None
        self.unconfirmed = False
        self.generation_namespace = f"gcs://proof-test-{uuid4().hex}/sha256"
        self.payloads = {
            digest_bytes(b"obj" + bytes([i])): b"obj" + bytes([i]) for i in range(count)
        }
        self.sizes = dict.fromkeys(self.payloads, 4)
        self.carried = frozenset(self.sizes)
        self.corrupt: str | None = None
        self.replace_on_recheck: str | None = None
        self.loop = asyncio.get_running_loop()
        self.started: asyncio.Queue[str] = asyncio.Queue()
        self.closed: asyncio.Queue[str] = asyncio.Queue()
        self.release = {digest: threading.Event() for digest in self.sizes}
        self.range_starts: dict[str, list[int]] = {d: [] for d in self.sizes}
        self.rechecks = 0

    async def object_generations(
        self, sizes: Mapping[str, int]
    ) -> dict[str, int] | None:
        """Report what the test asks for: no inventory, an error, or a replacement."""
        self.rechecks += 1
        if self.unconfirmed:
            return None
        if self.rechecks == 2 and self.recheck_error is not None:
            raise self.recheck_error
        generations = dict.fromkeys(sizes, 1)
        if self.rechecks == 2 and self.replace_on_recheck is not None:
            generations[self.replace_on_recheck] = 2
        return generations

    def open_generation_reader(
        self, digest: str, *, expected_size: int, generation: int
    ) -> BinaryIO:
        """Wait on the first range and, for one digest, return same-size bad bytes."""
        assert generation == 1
        self.opened.append(digest)
        queue, loop = self.closed, self.loop

        class RecordingReader(VerifyingReader):
            """Record the first close, including cancellation of a partial read."""

            def close(self) -> None:
                """Notify the waiting test when this stream closes."""
                if not self.closed:
                    super().close()
                    loop.call_soon_threadsafe(queue.put_nowait, digest)

        def fetch(start: int, end: int) -> bytes:
            """Wait until the test allows this digest's first media response."""
            self.range_starts[digest].append(start)
            if start == 0:
                self.loop.call_soon_threadsafe(self.started.put_nowait, digest)
                assert self.release[digest].wait(timeout=10)
            if digest in self.errors:
                raise self.errors[digest]
            payload = b"bad!" if digest == self.corrupt else self.payloads[digest]
            return payload[start : end + 1]

        return cast(
            "BinaryIO",
            RecordingReader(fetch, digest=digest, size=expected_size, chunk_bytes=2),
        )

    def unblock(self) -> None:
        """Release all fixture calls, including when an assertion fails."""
        for event in self.release.values():
            event.set()

    async def proofs(self, session: AsyncSession) -> set[str]:
        """Read the rows left by the verifier."""
        proof = DatasetCasGenerationProof
        rows = await session.scalars(
            sa.select(proof.digest).where(proof.namespace == self.generation_namespace)
        )
        return set(rows)


async def _get_readers(queue: asyncio.Queue[str], count: int) -> list[str]:
    """Wait for simultaneous starts or closures without a timing race."""
    async with asyncio.timeout(3):
        return [await queue.get() for _ in range(count)]


@asynccontextmanager
async def _insert_order(session: AsyncSession, media: _Media) -> AsyncIterator[list]:
    """Collect each proof insert's digests in the order Postgres receives them."""
    inserted: list[str] = []
    connection = (await session.connection()).sync_connection

    def record(conn, cursor, statement, parameters, context, executemany):
        """Take the digest out of every row bound to a proof insert."""
        if statement.startswith("INSERT INTO dataset_cas_generation_proofs "):
            rows = parameters if executemany else [parameters]
            inserted.extend(next(v for v in r if str(v) in media.sizes) for r in rows)

    sa.event.listen(connection, "before_cursor_execute", record)
    try:
        yield inserted
    finally:
        sa.event.remove(connection, "before_cursor_execute", record)










async def test_verify_reader_opens_and_reads_on_the_storage_pool() -> None:
    """Cold reads share the sized storage pool with the other provider calls."""
    names: list[str] = []
    payload = b"abcd"

    def open_reader() -> BinaryIO:
        """Record the opening thread around a real verifying reader."""
        names.append(threading.current_thread().name)

        def fetch(start: int, end: int) -> bytes:
            """Record each range's thread."""
            names.append(threading.current_thread().name)
            return payload[start : end + 1]

        reader = VerifyingReader(
            fetch, digest=digest_bytes(payload), size=len(payload), chunk_bytes=2
        )
        return cast("BinaryIO", reader)

    await verify_reader(open_reader)

    assert len(names) == 3
    assert all(name.startswith("storage") for name in names), names
















