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


async def test_corrupt_reader_stops_the_pass_and_no_waiting_object_opens(
    session: AsyncSession,
) -> None:
    """One bad object closes every opened reader and no waiting object is opened."""
    media = _Media(20)
    media.corrupt = min(media.sizes)
    task = asyncio.create_task(
        verify_carried_generations(
            media, session_scope_for(session), media.sizes, media.carried
        )
    )
    try:
        opened = await _get_readers(media.started, 4)
        assert set(opened) == set(sorted(media.sizes)[:4])
        assert media.started.empty()
        media.release[media.corrupt].set()
        assert await _get_readers(media.closed, 1) == [media.corrupt]
        media.unblock()
        with pytest.raises(CorruptObject):
            await task
        assert set(await _get_readers(media.closed, 3)) == set(opened) - {media.corrupt}
        assert all(media.range_starts[d] == [0] for d in opened if d != media.corrupt)
        assert media.started.empty()
        assert sorted(media.opened) == sorted(opened)
        assert media.rechecks == 1
        assert await media.proofs(session) == set()
    finally:
        task.cancel()
        media.unblock()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("provider_first", [True, False])
async def test_a_content_failure_is_raised_over_a_provider_failure(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, provider_first: bool
) -> None:
    """Of two reads that fail together, the publisher gets `CorruptObject`."""
    errors: list[Exception] = [ConnectionError("provider"), CorruptObject("content")]
    if not provider_first:
        errors.reverse()
    release = asyncio.Event()
    waiting: asyncio.Queue[str] = asyncio.Queue()

    async def fail_together(open_reader: object) -> None:
        """Hold each read until both are in flight, then fail with its own error."""
        error = errors.pop(0)
        waiting.put_nowait(str(error))
        await release.wait()
        raise error

    monkeypatch.setattr(dataset_cas_generation_proofs, "verify_reader", fail_together)
    media = _Media(2, width=2)
    task = asyncio.create_task(
        verify_carried_generations(
            media, session_scope_for(session), media.sizes, media.carried
        )
    )
    try:
        await _get_readers(waiting, 2)
        release.set()
        with pytest.raises(CorruptObject) as raised:
            await task
        group = cast("ExceptionGroup", raised.value.__cause__)
        assert len(group.exceptions) == 2
        assert await media.proofs(session) == set()
    finally:
        task.cancel()
        release.set()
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
        opened = await _get_readers(media.started, 4)
        task.cancel()
        # The ranges are still blocked, so a pass that joins them cannot be done.
        done, _ = await asyncio.wait({task}, timeout=0.2)
        assert not done
        assert media.closed.empty()
        media.unblock()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert set(await _get_readers(media.closed, 4)) == set(opened)
        assert media.started.empty()
        assert sorted(media.opened) == sorted(opened)
        assert media.rechecks == 1
        assert await media.proofs(session) == set()
    finally:
        task.cancel()
        media.unblock()
        await asyncio.gather(task, return_exceptions=True)


async def test_out_of_order_reads_record_the_same_complete_proof_set(
    session: AsyncSession,
) -> None:
    """Every verified digest survives reverse-order completion, written in key order."""
    media = _Media(8, width=8)
    async with _insert_order(session, media) as inserted:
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
        finally:
            task.cancel()
            media.unblock()
            await asyncio.gather(task, return_exceptions=True)
    assert inserted == sorted(media.sizes)
    assert media.rechecks == 2
    assert await media.proofs(session) == media.carried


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


async def test_cold_reads_hold_the_storage_width_and_refill_a_freed_slot(
    session: AsyncSession,
) -> None:
    """The store's own width bounds readers, and one finish starts the next."""
    media = _Media(6, width=3)
    task = asyncio.create_task(
        verify_carried_generations(
            media, session_scope_for(session), media.sizes, media.carried
        )
    )
    try:
        first = await _get_readers(media.started, 3)
        done, _ = await asyncio.wait({task}, timeout=0.2)
        assert not done
        assert media.started.empty(), "more readers than the store's width"
        media.release[first[1]].set()
        assert await _get_readers(media.closed, 1) == [first[1]]
        await _get_readers(media.started, 1)
        assert len(media.opened) == 4
        media.unblock()
        assert await task
        assert await media.proofs(session) == media.carried
    finally:
        task.cancel()
        media.unblock()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize(
    ("error", "raised"),
    [(None, CorruptObject), (ConnectionError("provider"), ConnectionError)],
    ids=["corrupt-bytes", "provider-error"],
)
async def test_failed_pass_keeps_finished_proofs_and_the_retry_reads_only_the_rest(
    session: AsyncSession, error: Exception | None, raised: type[Exception]
) -> None:
    """Each finished read stays proven, so the next pass reads only the failed one."""
    media = _Media(5, width=3)
    failing = min(media.sizes)
    if error is None:
        media.corrupt = failing
    else:
        media.errors[failing] = error
    others = media.carried - {failing}
    async with _insert_order(session, media) as inserted:
        task = asyncio.create_task(
            verify_carried_generations(
                media, session_scope_for(session), media.sizes, media.carried
            )
        )
        try:
            # Release from the last key down, so completion is not key order.
            for digest in sorted(others, reverse=True):
                media.release[digest].set()
            assert set(await _get_readers(media.closed, 4)) == others
            media.release[failing].set()
            with pytest.raises(raised):
                await task
        finally:
            task.cancel()
            media.unblock()
            await asyncio.gather(task, return_exceptions=True)
    assert inserted == sorted(others)
    assert await media.proofs(session) == others

    media.corrupt = None
    media.errors.clear()
    media.opened.clear()
    media.rechecks = 0
    assert await verify_carried_generations(
        media, session_scope_for(session), media.sizes, media.carried
    )
    assert media.opened == [failing]
    assert await media.proofs(session) == media.carried


async def test_failed_live_recheck_keeps_every_finished_proof(
    session: AsyncSession,
) -> None:
    """A metadata error after the last read loses none of the verified work."""
    media = _Media(4)
    media.recheck_error = ConnectionError("provider")
    media.unblock()

    with pytest.raises(ConnectionError):
        await verify_carried_generations(
            media, session_scope_for(session), media.sizes, media.carried
        )

    assert await media.proofs(session) == media.carried


async def test_failed_proof_save_leaves_the_original_error(
    session: AsyncSession,
) -> None:
    """A database fault while saving never replaces the error that ended the pass."""
    media = _Media(4)
    media.recheck_error = ConnectionError("provider")
    media.unblock()
    working = session_scope_for(session)
    scopes: list[int] = []

    @asynccontextmanager
    async def lookup_only() -> AsyncIterator[AsyncSession]:
        """Serve the proof lookup, then fail the next scope."""
        scopes.append(len(scopes))
        if len(scopes) > 1:
            raise OSError("database unavailable")
        async with working() as opened:
            yield opened

    with pytest.raises(ConnectionError):
        await verify_carried_generations(media, lookup_only, media.sizes, media.carried)

    assert len(scopes) == 2


async def test_read_cancelled_from_inside_neither_passes_nor_gets_a_proof(
    session: AsyncSession,
) -> None:
    """A TaskGroup ignores a child's own cancellation; the pass must still refuse."""
    media = _Media(4, width=2)
    unread, other = sorted(media.sizes)[:2]
    media.errors[unread] = asyncio.CancelledError()
    task = asyncio.create_task(
        verify_carried_generations(
            media, session_scope_for(session), media.sizes, media.carried
        )
    )
    try:
        assert set(await _get_readers(media.started, 2)) == {unread, other}
        media.release[unread].set()
        assert await _get_readers(media.closed, 1) == [unread]
        media.unblock()
        with pytest.raises(RuntimeError, match="without verifying"):
            await task
        assert sorted(media.opened) == [unread, other]
        assert await media.proofs(session) == {other}
    finally:
        task.cancel()
        media.unblock()
        await asyncio.gather(task, return_exceptions=True)


async def test_unconfirmed_inventory_refuses_before_any_read(
    session: AsyncSession,
) -> None:
    """A store that cannot confirm every object and size gets no pass and no reads."""
    media = _Media(4)
    media.unconfirmed = True
    media.unblock()

    assert not await verify_carried_generations(
        media, session_scope_for(session), media.sizes, media.carried
    )

    assert media.opened == []
    assert await media.proofs(session) == set()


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
