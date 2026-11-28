"""Concurrency and cleanup at the carried-generation proof boundary."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from typing import BinaryIO, cast
from uuid import uuid4

import pytest
import sqlalchemy as sa
from harbor_dataset_test_support import session_scope_for
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.canonical_datasets import DatasetCasGenerationProof
from ge_api.services import dataset_cas_generation_proofs
from ge_api.services.dataset_cas_generation_proofs import verify_carried_generations
from ge_core.layer_manifest import digest_bytes
from ge_core.storage_stream import CorruptObject, VerifyingReader


class _Media:
    """Real SHA-256 readers over media released by the test one object at a time."""

    def __init__(self, count: int) -> None:
        """Use enough threads to block a full group even on a small test lane."""
        self.generation_namespace = f"gcs://proof-test-{uuid4().hex}/sha256"
        self.payloads = {
            digest_bytes(b"obj" + bytes([i])): b"obj" + bytes([i]) for i in range(count)
        }
        self.sizes = dict.fromkeys(self.payloads, 4)
        self.carried = frozenset(self.sizes)
        self.corrupt: str | None = None
        self.replace_on_recheck: str | None = None
        self.loop = asyncio.get_running_loop()
        self.loop.set_default_executor(ThreadPoolExecutor(max_workers=16))
        self.started: asyncio.Queue[str] = asyncio.Queue()
        self.closed: asyncio.Queue[str] = asyncio.Queue()
        self.release = {digest: threading.Event() for digest in self.sizes}
        self.range_starts: dict[str, list[int]] = {d: [] for d in self.sizes}
        self.rechecks = 0

    async def object_generations(self, sizes: Mapping[str, int]) -> dict[str, int]:
        """Report a replacement at the live recheck when the test requests one."""
        self.rechecks += 1
        generations = dict.fromkeys(sizes, 1)
        if self.rechecks == 2 and self.replace_on_recheck is not None:
            generations[self.replace_on_recheck] = 2
        return generations

    def open_generation_reader(
        self, digest: str, *, expected_size: int, generation: int
    ) -> BinaryIO:
        """Wait on the first range and, for one digest, return same-size bad bytes."""
        assert generation == 1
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


async def test_corrupt_reader_stops_a_full_group_before_recording_proofs(
    session: AsyncSession,
) -> None:
    """One bad object closes every opened reader and leaves the next group unstarted."""
    media = _Media(20)
    media.corrupt = min(media.sizes)
    task = asyncio.create_task(
        verify_carried_generations(
            media, session_scope_for(session), media.sizes, media.carried
        )
    )
    try:
        opened = await _get_readers(media.started, 16)
        assert set(opened) == set(sorted(media.sizes)[:16])
        assert media.started.empty()
        media.release[media.corrupt].set()
        assert await _get_readers(media.closed, 1) == [media.corrupt]
        media.unblock()
        with pytest.raises(CorruptObject):
            await task
        assert set(await _get_readers(media.closed, 15)) == set(opened) - {
            media.corrupt
        }
        assert all(media.range_starts[d] == [0] for d in opened if d != media.corrupt)
        assert media.started.empty()
        assert media.rechecks == 1
        assert await media.proofs(session) == set()
    finally:
        task.cancel()
        media.unblock()
        await asyncio.gather(task, return_exceptions=True)


async def test_activity_cancellation_closes_all_in_flight_readers(
    session: AsyncSession,
) -> None:
    """Cancellation during a range leaves no stream or proof behind."""
    media = _Media(20)
    task = asyncio.create_task(
        verify_carried_generations(
            media, session_scope_for(session), media.sizes, media.carried
        )
    )
    try:
        opened = await _get_readers(media.started, 16)
        task.cancel()
        media.unblock()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert set(await _get_readers(media.closed, 16)) == set(opened)
        assert media.started.empty()
        assert media.rechecks == 1
        assert await media.proofs(session) == set()
    finally:
        task.cancel()
        media.unblock()
        await asyncio.gather(task, return_exceptions=True)


async def test_out_of_order_reads_record_the_same_complete_proof_set(
    session: AsyncSession,
) -> None:
    """Every verified digest survives reverse-order completion."""
    media = _Media(8)
    task = asyncio.create_task(
        verify_carried_generations(
            media, session_scope_for(session), media.sizes, media.carried
        )
    )
    try:
        assert set(await _get_readers(media.started, 8)) == media.carried
        for digest in sorted(media.sizes, reverse=True):
            media.release[digest].set()
            assert (await _get_readers(media.closed, 1))[0] == digest
        assert await task
        assert media.rechecks == 2
        assert await media.proofs(session) == media.carried
    finally:
        task.cancel()
        media.unblock()
        await asyncio.gather(task, return_exceptions=True)


async def test_replacement_at_live_recheck_leaves_no_proof(
    session: AsyncSession,
) -> None:
    """A generation change after all streams verify prevents every proof insert."""
    media = _Media(4)
    media.replace_on_recheck = min(media.sizes)
    media.unblock()

    assert not await verify_carried_generations(
        media, session_scope_for(session), media.sizes, media.carried
    )
    assert set(await _get_readers(media.closed, 4)) == media.carried
    assert all(starts == [0, 2] for starts in media.range_starts.values())
    assert media.rechecks == 2
    assert await media.proofs(session) == set()


async def test_cold_and_warm_proof_statements_use_all_batches(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lookup and insert loops both include the final partial batch."""
    monkeypatch.setattr(dataset_cas_generation_proofs, "_PROOF_BATCH_SIZE", 2)
    media = _Media(5)
    media.unblock()
    connection = (await session.connection()).sync_connection
    lookups: list[int] = []
    inserts: list[int] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        """Count the bound identities in each proof statement sent to Postgres."""
        if (
            statement.startswith("SELECT ")
            and "FROM dataset_cas_generation_proofs" in statement
        ):
            lookups.append((len(parameters) - 1) // 2)
        if statement.startswith("INSERT INTO dataset_cas_generation_proofs "):
            inserts.append(len(parameters) if executemany else 1)

    sa.event.listen(connection, "before_cursor_execute", record)
    try:
        for _ in range(2):
            assert await verify_carried_generations(
                media, session_scope_for(session), media.sizes, media.carried
            )
    finally:
        sa.event.remove(connection, "before_cursor_execute", record)

    assert lookups == [2, 2, 1, 2, 2, 1]
    assert inserts == [2, 2, 1]
    assert media.started.qsize() == 5
    assert await media.proofs(session) == media.carried
