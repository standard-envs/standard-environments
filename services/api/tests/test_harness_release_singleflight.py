"""A release download shares only its in-flight work and holds no DB session."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ge_api.services import harness_releases


@pytest.mark.asyncio
async def test_registry_download_holds_no_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Close the clock session before making the external request."""
    active = 0

    @asynccontextmanager
    async def transaction():
        """Stand in for a session transaction."""
        yield

    @asynccontextmanager
    async def sessions():
        """Count live sessions across the clock, download and write."""
        nonlocal active
        active += 1
        try:
            yield SimpleNamespace(begin=transaction)
        finally:
            active -= 1

    async def fetch(*_args, **_kwargs):
        """Check the external read while it is happening."""
        assert active == 0
        return []

    monkeypatch.setattr(
        harness_releases,
        "database_now",
        AsyncMock(return_value=datetime(2026, 12, 7, tzinfo=UTC)),
    )
    monkeypatch.setattr(harness_releases, "fetch_releases", fetch)
    await harness_releases.sync_harness_releases(
        sessions, http=AsyncMock(), harnesses=("codex",)
    )


@pytest.mark.asyncio
async def test_request_connection_is_released_before_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The catalog lookup's transaction ends before the network read starts."""
    session = AsyncMock()
    monkeypatch.setattr(harness_releases, "is_cataloged", AsyncMock(return_value=False))

    async def refresh(_session, _harness):
        """Check the request session at the refresh boundary."""
        session.commit.assert_awaited_once()

    refresh_mock = AsyncMock(side_effect=refresh)
    monkeypatch.setattr(harness_releases, "refresh_harness_on_miss", refresh_mock)
    await harness_releases.refresh_missing_picks(
        session, [{"codex": "0.999.0"}], enabled=True
    )
    refresh_mock.assert_awaited_once_with(session, "codex")


@pytest.mark.asyncio
async def test_shutdown_cancels_and_awaits_orphaned_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancelled waiter leaves no sync running past engine shutdown."""
    started, stopped = asyncio.Event(), asyncio.Event()

    async def sync_one(*_args, **_kwargs):
        """Block until shutdown cancels the download."""
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr(harness_releases, "_sync_one", sync_one)
    waiter = asyncio.create_task(
        harness_releases.sync_harness_releases(lambda: None, harnesses=("codex",))
    )
    await started.wait()
    waiter.cancel()
    await asyncio.gather(waiter, return_exceptions=True)
    assert not stopped.is_set()
    try:
        await harness_releases.cancel_inflight_harness_syncs()
    finally:
        tasks = list(harness_releases._inflight.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert stopped.is_set()
    assert not harness_releases._inflight


@pytest.mark.asyncio
async def test_distinct_missing_harnesses_refresh_together(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Independent downloads overlap after one request transaction closes."""
    both_started, finish = asyncio.Event(), asyncio.Event()
    started: set[str] = set()
    session = AsyncMock()

    async def refresh(_session, harness):
        """Hold each download until both have started."""
        session.commit.assert_awaited_once()
        started.add(harness)
        if len(started) == 2:
            both_started.set()
        await finish.wait()

    monkeypatch.setattr(harness_releases, "is_cataloged", AsyncMock(return_value=False))
    monkeypatch.setattr(harness_releases, "refresh_harness_on_miss", refresh)
    task = asyncio.create_task(
        harness_releases.refresh_missing_picks(
            session, [{"codex": "0.999.0", "claude-code": "1.0.0"}], enabled=True
        )
    )
    try:
        await asyncio.wait_for(both_started.wait(), 0.2)
    finally:
        finish.set()
        await task
    assert started == {"codex", "claude-code"}
    session.commit.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cancel_first", [False, True], ids=["two-misses", "cancel-one"]
)
async def test_concurrent_misses_share_download(
    monkeypatch: pytest.MonkeyPatch, cancel_first: bool
) -> None:
    """Overlapping misses share one task even if one waiter disconnects."""
    started = asyncio.Event()
    second_checked = asyncio.Event()
    finish = asyncio.Event()
    checks = 0
    calls = 0

    async def cataloged(*_args):
        """Let both callers arrive before the download is released."""
        nonlocal checks
        checks += 1
        if checks == 2:
            second_checked.set()
        return False

    async def sync_one(*_args, **_kwargs):
        """Hold a synthetic registry fetch until both callers have arrived."""
        nonlocal calls
        calls += 1
        started.set()
        await finish.wait()
        return harness_releases.HarnessSyncOutcome("codex", 1)

    @asynccontextmanager
    async def transaction():
        """Provide a mocked write transaction."""
        yield

    @asynccontextmanager
    async def sessions():
        """Avoid creating a real database session."""
        yield SimpleNamespace(begin=transaction)

    monkeypatch.setattr(harness_releases, "is_cataloged", cataloged)
    monkeypatch.setattr(harness_releases, "_sync_one", sync_one)
    monkeypatch.setattr(
        harness_releases, "async_sessionmaker", lambda *_args, **_kwargs: sessions
    )
    first_session, second_session = AsyncMock(), AsyncMock()
    first_session.bind = second_session.bind = None
    first = asyncio.create_task(
        harness_releases.refresh_missing_picks(
            first_session, [{"codex": "0.999.0"}], enabled=True
        )
    )
    await asyncio.wait_for(started.wait(), 0.5)
    second = asyncio.create_task(
        harness_releases.refresh_missing_picks(
            second_session, [{"codex": "0.998.0"}], enabled=True
        )
    )
    await asyncio.wait_for(second_checked.wait(), 0.5)
    if cancel_first:
        first.cancel()
    finish.set()
    results = await asyncio.wait_for(
        asyncio.gather(first, second, return_exceptions=True), 0.5
    )
    assert (
        isinstance(results[0], asyncio.CancelledError)
        if cancel_first
        else results[0] is None
    )
    assert results[1] is None
    assert calls == 1
    await harness_releases.refresh_missing_picks(
        second_session, [{"codex": "0.997.0"}], enabled=True
    )
    assert calls == 2


@pytest.mark.asyncio
async def test_admin_refresh_joins_an_inflight_miss(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The admin control and a missing pick do not fetch the same feed twice."""
    from ge_api.routers.agents import refresh_harness_release

    started, second_entered, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original = harness_releases._shared_sync
    calls = 0
    entrants = 0

    async def sync_one(*_args, **_kwargs):
        """Hold a feed fetch until the other route joins."""
        nonlocal calls
        calls += 1
        started.set()
        await finish.wait()
        return harness_releases.HarnessSyncOutcome("codex", 1)

    async def shared(*args, **kwargs):
        """Observe when both callers reach the shared operation."""
        nonlocal entrants
        entrants += 1
        if entrants == 2:
            second_entered.set()
        return await original(*args, **kwargs)

    def sessions():
        """Identify the shared fake database."""
        return None

    monkeypatch.setattr(
        harness_releases, "async_sessionmaker", lambda *_args, **_kwargs: sessions
    )
    monkeypatch.setattr(harness_releases, "is_cataloged", AsyncMock(return_value=False))
    monkeypatch.setattr(harness_releases, "_sync_one", sync_one)
    monkeypatch.setattr(harness_releases, "_shared_sync", shared)
    session = AsyncMock()
    session.bind = None
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(sessionmaker=sessions))
    )
    miss = asyncio.create_task(
        harness_releases.refresh_missing_picks(
            session, [{"codex": "0.999.0"}], enabled=True
        )
    )
    await asyncio.wait_for(started.wait(), 0.5)
    admin = asyncio.create_task(refresh_harness_release("codex", request, None))
    await asyncio.wait_for(second_entered.wait(), 0.5)
    finish.set()
    await asyncio.wait_for(asyncio.gather(miss, admin), 0.5)
    assert calls == 1
