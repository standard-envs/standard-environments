"""Focused retained review artifact, passive display or lifecycle contracts."""

from uuid import uuid4

import pytest
from human_review_artifact_fixtures import _owned_resolved, descriptor

from ge_api.services import human_review_artifacts as review


@pytest.fixture(autouse=True)
def _captured_context(monkeypatch):
    """Keep lifecycle tests on an empty canonical context without adding a database."""
    from ge_api.services import human_review_credentials as credentials
    from ge_api.services.job_logs import scrubber_for_materials

    scrubber, fingerprint = scrubber_for_materials([])
    context = credentials.ReviewScrubContext(uuid4(), None, 0, fingerprint, scrubber)

    async def authorized(*_args, **_kwargs):
        """Supply the same captured certificate before retained storage is acquired."""
        return context

    async def validate(*_args, **_kwargs):
        """Keep this unit seam independent of source-job SQL and material loading."""
        return context

    monkeypatch.setattr(credentials, "authorized_review_scrub_context", authorized)
    monkeypatch.setattr(credentials, "validate_review_scrub_context", validate)


async def test_cancelled_executor_keeps_retained_storage_until_thread_exits(
    monkeypatch,
):
    """Request cancellation cannot close a provider tree while its executor reads it."""
    import asyncio
    import threading
    from types import SimpleNamespace

    started, release, exited = (threading.Event() for _ in range(3))
    closed = False

    async def close():
        """Expose cleanup order without using any provider or artifact service."""
        nonlocal closed
        closed = True

    async def resolve(*_args, **_kwargs):
        """Return one retained tree whose lifetime is owned by the wrapper."""
        return SimpleNamespace(aclose=close)

    async def close_session():
        """Match the transaction-free artifact wrapper's session boundary."""

    def prepare(*_args, **_kwargs):
        """Block inside a worker thread until the test permits the read to end."""
        started.set()
        try:
            assert release.wait(timeout=5)
            assert not closed
            return "prepared"
        finally:
            exited.set()

    monkeypatch.setattr(review, "resolve_trial_artifacts", resolve)
    monkeypatch.setattr(review, "prepare_review_artifacts", prepare)
    task = asyncio.create_task(
        review.prepare_trial_review_artifacts(
            SimpleNamespace(close=close_session), None, uuid4(), descriptor()
        )
    )
    try:
        assert await asyncio.to_thread(started.wait, 2)
        task.cancel()
        await asyncio.sleep(0)
        assert not closed
        assert not task.done()
        task.cancel()
        await asyncio.sleep(0)
        assert not closed
    finally:
        release.set()
        assert await asyncio.to_thread(exited.wait, 2)
        await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled()
    assert closed


async def test_cancellation_during_session_close_releases_owned_storage_once(
    tmp_path, monkeypatch
):
    """Cleanup covers session closure and drains repeated cancellation."""
    import asyncio
    from types import SimpleNamespace

    session_closing, storage_closing, release = (asyncio.Event() for _ in range(3))
    closes = 0
    closed = False

    async def close_storage():
        """Hold owned cleanup through a second request cancellation."""
        nonlocal closes, closed
        closes += 1
        storage_closing.set()
        await release.wait()
        closed = True

    source = _owned_resolved(tmp_path, close_storage)

    async def resolve(*_args, **_kwargs):
        """Transfer one real retained reference into the preparation wrapper."""
        return source

    async def close_session():
        """Expose cancellation before the wrapper starts a worker."""
        session_closing.set()
        await asyncio.Future()

    def prepare(*_args, **_kwargs):
        """Refuse to start bulk I/O after transaction closure was interrupted."""
        raise AssertionError("cancelled session close started artifact work")

    monkeypatch.setattr(review, "resolve_trial_artifacts", resolve)
    monkeypatch.setattr(review, "prepare_review_artifacts", prepare)
    task = asyncio.create_task(
        review.prepare_trial_review_artifacts(
            SimpleNamespace(close=close_session), None, uuid4(), descriptor()
        )
    )
    cleanup_started = asyncio.create_task(storage_closing.wait())
    try:
        await asyncio.wait_for(session_closing.wait(), timeout=2)
        task.cancel()
        await asyncio.wait_for(
            asyncio.wait({task, cleanup_started}, return_when=asyncio.FIRST_COMPLETED),
            timeout=2,
        )
        assert storage_closing.is_set(), "resolved storage was abandoned during close"
        assert closes == 1 and not closed and not task.done()
        task.cancel()
        await asyncio.sleep(0)
        assert not closed and not task.done()
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        cleanup_started.cancel()
        await asyncio.gather(cleanup_started, return_exceptions=True)
    assert task.cancelled()
    assert closed and closes == 1


@pytest.mark.parametrize("failure", ["none", "session", "preparation"])
async def test_resolved_storage_closes_once_on_every_preparation_exit(
    tmp_path, monkeypatch, failure
):
    """Success and either failure boundary release exactly one owned storage client."""
    from types import SimpleNamespace

    closes = 0

    async def close_storage():
        """Count the cleanup owner rather than relying on an idempotent fake close."""
        nonlocal closes
        closes += 1

    source = _owned_resolved(tmp_path, close_storage)

    async def resolve(*_args, **_kwargs):
        """Transfer the retained reference before any later await can fail."""
        return source

    async def close_session():
        """Fail only at the transaction-release boundary for its parameter case."""
        if failure == "session":
            raise RuntimeError("synthetic transaction close failure")

    def prepare(*_args, **_kwargs):
        """Fail only inside the drained worker for its parameter case."""
        if failure == "preparation":
            raise RuntimeError("synthetic artifact preparation failure")
        return "prepared"

    monkeypatch.setattr(review, "resolve_trial_artifacts", resolve)
    monkeypatch.setattr(review, "prepare_review_artifacts", prepare)
    session = SimpleNamespace(close=close_session)
    if failure == "none":
        assert (
            await review.prepare_trial_review_artifacts(
                session, None, uuid4(), descriptor()
            )
            == "prepared"
        )
    else:
        with pytest.raises(RuntimeError, match="synthetic"):
            await review.prepare_trial_review_artifacts(
                session, None, uuid4(), descriptor()
            )
    assert closes == 1
