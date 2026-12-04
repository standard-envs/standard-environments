"""Uploaded trace playback uses the shared projection slot after authorization."""

from __future__ import annotations

import asyncio
import json
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import TraceLane
from ge_api.services import traces, transcript_projection
from ge_core.layer_manifest import digest_bytes
from ge_core.ports.identity import Principal, Role
from ge_core.ports.storage import ObjectStorage

LANE_ID = UUID(int=1)
READER = Principal(user_id="reader", role=Role.CONTRIBUTOR)


async def test_verified_trace_parsing_and_playback_run_inside_projection_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Parsing, credential masking and fragmentation all belong to the slot work."""
    secret = "sk-proj-" + "A7b8C9d0E1f2G3h4" * 4
    data = json.dumps({"steps": [{"message": f"ready {secret}"}]}).encode()
    digest = digest_bytes(data)
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = TraceLane(lane_id=LANE_ID, atif_digest=digest)
    storage = AsyncMock(spec=ObjectStorage)
    storage.stat.return_value = len(data)
    storage.get_prefix.return_value = data
    loads = json.loads
    playback = traces.playback_chunks
    scrub = traces.scrub
    slots = asyncio.Semaphore(1)

    async def stat_in_slot(key: str) -> int:
        """Authorize and acquire admission before inspecting the stored object."""
        session.scalar.assert_awaited_once()
        assert slots.locked()
        return len(data)

    async def read_in_slot(key: str, cap: int) -> bytes:
        """Keep the verified bounded read under the same permit as playback."""
        assert slots.locked()
        return data

    def parse_in_slot(content: bytes) -> object:
        """Catch JSON decoding left on the event-loop path."""
        assert slots.locked()
        return loads(content)

    def playback_in_slot(document, scrubber):
        """Exercise the real fragmenter only as projection work."""
        assert slots.locked()
        return playback(document, scrubber)

    def scrub_in_slot(value: str) -> str:
        """Exercise credential masking within the same projection work."""
        assert slots.locked()
        return scrub(value)

    storage.stat.side_effect = stat_in_slot
    storage.get_prefix.side_effect = read_in_slot
    parser = Mock(side_effect=parse_in_slot)
    fragmenter = Mock(side_effect=playback_in_slot)
    masker = Mock(side_effect=scrub_in_slot)
    monkeypatch.setattr(transcript_projection, "PROJECTION_SLOTS", slots)
    monkeypatch.setattr(traces, "json", SimpleNamespace(loads=parser))
    monkeypatch.setattr(traces, "playback_chunks", fragmenter)
    monkeypatch.setattr(traces, "scrub", masker)

    async with asyncio.timeout(0.5):
        metadata, chunks, _ = await traces.read_trace_lane_display(
            session, READER, storage, LANE_ID
        )

    storage.stat.assert_awaited_once_with(digest)
    storage.get_prefix.assert_awaited_once_with(digest, len(data) + 1)
    assert not slots.locked()
    parser.assert_called_once_with(data)
    fragmenter.assert_called_once()
    assert masker.call_count > 0
    assert metadata["step_count"] == 1
    assert loads(chunks[0]["content"])["message"].startswith("ready [redacted:")
    assert secret not in chunks[0]["content"]


@pytest.mark.parametrize("access", ["denied", "operator", "no_atif"])
async def test_refused_trace_never_uses_storage_or_projection_slot(
    monkeypatch: pytest.MonkeyPatch, access: str
) -> None:
    """A rejected caller or absent ATIF cannot schedule any projection work."""
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = (
        None
        if access == "denied"
        else TraceLane(
            lane_id=LANE_ID,
            atif_digest=None if access == "no_atif" else "sha256:" + "a" * 64,
        )
    )
    principal = (
        Principal(user_id="operator", role=Role.ADMIN)
        if access == "operator"
        else READER
    )
    storage = AsyncMock(spec=ObjectStorage)
    slot = AsyncMock()
    monkeypatch.setattr(traces, "run_read_in_projection_slot", slot, raising=False)

    with pytest.raises(traces.TraceNotFound):
        await traces.read_trace_lane_display(session, principal, storage, LANE_ID)

    storage.stat.assert_not_awaited()
    storage.get_prefix.assert_not_awaited()
    slot.assert_not_awaited()
    if access == "operator":
        session.scalar.assert_not_awaited()
    else:
        session.scalar.assert_awaited_once()


async def test_trace_waits_for_projection_admission_before_stat_or_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One queued display cannot retain object bytes before a permit is available."""
    attempted = asyncio.Event()

    class ObservedSemaphore(asyncio.Semaphore):
        """Expose the single caller reaching admission without a timed wait."""

        async def acquire(self) -> bool:
            """Signal admission entry before waiting for the held permit."""
            attempted.set()
            return await super().acquire()

    slots = ObservedSemaphore(1)
    await slots.acquire()
    attempted.clear()
    monkeypatch.setattr(transcript_projection, "PROJECTION_SLOTS", slots)
    data = b'{"steps": []}'
    digest = digest_bytes(data)
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = TraceLane(lane_id=LANE_ID, atif_digest=digest)
    storage = AsyncMock(spec=ObjectStorage)
    storage.stat.return_value = len(data)
    storage.get_prefix.return_value = data
    request = asyncio.create_task(
        traces.read_trace_lane_display(session, READER, storage, LANE_ID)
    )
    try:
        async with asyncio.timeout(0.5):
            await attempted.wait()
        session.scalar.assert_awaited_once()
        storage.stat.assert_not_awaited()
        storage.get_prefix.assert_not_awaited()
        assert not request.done()
    finally:
        slots.release()
        async with asyncio.timeout(0.5):
            await request
    storage.stat.assert_awaited_once_with(digest)
    storage.get_prefix.assert_awaited_once_with(digest, len(data) + 1)


@pytest.mark.parametrize("stage", ["stat", "get_prefix"])
async def test_cancelled_trace_waits_for_storage_before_releasing_admission(
    monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    """Retain admission when the storage operation can outlive the caller."""
    slots = asyncio.Semaphore(1)
    monkeypatch.setattr(transcript_projection, "PROJECTION_SLOTS", slots)
    data = b'{"steps": []}'
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = TraceLane(
        lane_id=LANE_ID, atif_digest=digest_bytes(data)
    )
    storage = AsyncMock(spec=ObjectStorage)
    storage.stat.return_value = len(data)
    storage.get_prefix.return_value = data
    entered, released, stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def held_read(*args: object) -> int | bytes:
        """Hold one mocked storage operation until its completion is signalled."""
        assert slots.locked()
        entered.set()
        try:
            await released.wait()
        finally:
            stopped.set()
        return len(data) if stage == "stat" else data

    getattr(storage, stage).side_effect = held_read
    project = Mock()
    monkeypatch.setattr(traces, "_trace_playback", project)
    request = asyncio.create_task(
        traces.read_trace_lane_display(session, READER, storage, LANE_ID)
    )
    try:
        async with asyncio.timeout(0.5):
            await entered.wait()
            request.cancel()
            await asyncio.sleep(0)
            assert not request.done()
            assert not stopped.is_set()
            assert slots.locked()
            released.set()
            with pytest.raises(asyncio.CancelledError):
                await request
        assert stopped.is_set()
        assert not slots.locked()
        project.assert_not_called()
    finally:
        released.set()
        request.cancel()
        await asyncio.gather(request, return_exceptions=True)


async def test_cancelled_trace_keeps_admission_until_projection_thread_finishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repeated cancellation cannot release a permit still owned by playback."""
    slots = asyncio.Semaphore(1)
    monkeypatch.setattr(transcript_projection, "PROJECTION_SLOTS", slots)
    data = b'{"steps": []}'
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = TraceLane(
        lane_id=LANE_ID, atif_digest=digest_bytes(data)
    )
    storage = AsyncMock(spec=ObjectStorage)
    storage.stat.return_value = len(data)
    storage.get_prefix.return_value = data
    entered, finished = asyncio.Event(), asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def held_projection(content: bytes) -> tuple[dict, list, int]:
        """Keep one synthetic playback worker alive until explicitly released."""
        assert content == data
        assert slots.locked()
        loop.call_soon_threadsafe(entered.set)
        try:
            assert release.wait(0.5)
            return {}, [], 0
        finally:
            loop.call_soon_threadsafe(finished.set)

    monkeypatch.setattr(traces, "_trace_playback", held_projection)
    request = asyncio.create_task(
        traces.read_trace_lane_display(session, READER, storage, LANE_ID)
    )
    try:
        async with asyncio.timeout(0.5):
            await entered.wait()
            for _ in range(2):
                request.cancel()
                checkpoint = asyncio.Event()
                loop.call_soon(checkpoint.set)
                await checkpoint.wait()
            assert not request.done()
            assert slots.locked()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await request
            await finished.wait()
        assert not slots.locked()
    finally:
        release.set()
        await asyncio.gather(request, return_exceptions=True)
