"""Source uploads do not refuse bodies for the retired admission limits."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ge_api.routers import harnesses


@pytest.fixture
def upload_target(monkeypatch):
    """Replace archive work and persistence while exercising the real route."""
    sizes = []

    def unpack(reader):
        """Consume the streamed body and record its full size."""
        total = 0
        while chunk := reader.read(65536):
            total += len(chunk)
        sizes.append(total)
        return {"se.toml": b"harness"}

    result = object()
    ingest = AsyncMock(return_value=result)
    monkeypatch.setattr(harnesses, "unpack", unpack)
    monkeypatch.setattr(harnesses, "ingest", ingest)
    return SimpleNamespace(
        principal=SimpleNamespace(user_id="author"),
        services=SimpleNamespace(
            settings=SimpleNamespace(identity=SimpleNamespace(api_key_prefix="ge-sk-"))
        ),
        sizes=sizes,
        result=result,
    )


async def _upload(target, stream, principal=None):
    """Pass a synthetic streaming request through the harness upload route."""
    return await harnesses.upload(
        principal or target.principal,
        None,
        None,
        SimpleNamespace(stream=stream),
        target.services,
        None,
    )


async def test_upload_accepts_more_than_the_old_32_mib_limit(upload_target):
    """The complete request reaches unpacking beyond the former body cap."""
    chunk = b"x" * (1024 * 1024)

    async def stream():
        """Deliver 33 MiB without a database or network connection."""
        for _ in range(33):
            yield chunk

    assert await _upload(upload_target, stream) is upload_target.result
    assert upload_target.sizes == [33 * 1024 * 1024]


@pytest.mark.parametrize("users", [("author",) * 3, ("alice", "bob", "carol")])
async def test_uploads_accept_more_than_two_streams(upload_target, users):
    """Three streams enter for one owner or for three different owners."""
    entered = 0
    all_entered = asyncio.Event()
    release = asyncio.Event()

    async def stream():
        """Hold each real route in body reading until all three have entered."""
        nonlocal entered
        entered += 1
        if entered == 3:
            all_entered.set()
        await release.wait()
        yield b"archive"

    tasks = [
        asyncio.create_task(
            _upload(upload_target, stream, SimpleNamespace(user_id=user))
        )
        for user in users
    ]
    try:
        await asyncio.wait_for(all_entered.wait(), 0.2)
    finally:
        release.set()
        results = await asyncio.gather(*tasks, return_exceptions=True)
    assert results == [upload_target.result] * 3


async def test_upload_has_no_absolute_body_deadline(upload_target, monkeypatch):
    """A body that yields control is not rejected by the old absolute deadline."""
    monkeypatch.setattr(harnesses, "UPLOAD_BODY_SECONDS", 0, raising=False)

    async def stream():
        """Yield to the event loop before delivering the body."""
        await asyncio.sleep(0)
        yield b"archive"

    assert await _upload(upload_target, stream) is upload_target.result


async def test_upload_work_does_not_require_a_source_read_slot(upload_target):
    """Busy archive readers do not reject an otherwise valid upload."""
    assert harnesses._SOURCE_SLOTS.acquire(blocking=False)
    assert harnesses._SOURCE_SLOTS.acquire(blocking=False)
    try:

        async def stream():
            """Deliver a single archive body."""
            yield b"archive"

        assert await _upload(upload_target, stream) is upload_target.result
    finally:
        harnesses._SOURCE_SLOTS.release()
        harnesses._SOURCE_SLOTS.release()
