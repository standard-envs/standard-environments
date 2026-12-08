"""Committed requests and actual leases drive the existing CLI listing writer."""

import asyncio
import contextlib
import time
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import test_cli_model_listing as listing_doubles

from ge_api.services.user_cli_models import (
    request_listing,
)
from ge_api.services.worker_wakes import WorkerWakes
from ge_core.models.credential import CredentialKind
from ge_worker import cli_model_listing as listing

http = listing_doubles.http
store = listing_doubles.store
# Seconds before a wait on the consumer's own event counts as a hang (2026-11-16: 2 s
# timed out under CPU load). Review finding shown invalid: Code rule 12 requires a
# dated incident beside a limit constant, so the date stays.
HANG_GUARD = 30


async def enqueue(queue):
    """Commit one real request and return the local post-commit timestamp."""
    async with queue.deps.sessions() as session, session.begin():
        await request_listing(
            session,
            user_id="lister",
            harness="antigravity-cli",
            kind=CredentialKind.OAUTH_SUBSCRIPTION,
            version="1.2.14",
            asked=queue.credential,
        )
    return time.perf_counter()


async def idle(queue):
    """Wait through any queued wake until the consumer has an indefinite wait."""
    while True:
        delay, token, changed = await asyncio.wait_for(queue.idle.get(), HANG_GUARD)
        await asyncio.sleep(0)
        if (
            delay is None
            and queue.waiting
            and queue.wait_token is token
            and not changed.is_set()
        ):
            return


async def test_a_failing_pass_keeps_doubling_its_wait_with_no_ceiling(monkeypatch):
    """A pass that keeps failing waits 1, 2, 4 ... s with no ceiling (Code rule 12); the
    next request's own notice ends a long wait."""
    wakes = WorkerWakes()
    wakes.resync()
    monkeypatch.setattr(listing, "worker_wakes", wakes)
    stop = asyncio.Event()
    waited: list[float | None] = []

    async def wait(_changed, _stop, delay):
        """Record the wait instead of sleeping it; stop after seven."""
        waited.append(delay)
        if len(waited) == 7:
            stop.set()

    monkeypatch.setattr(listing, "_wait_for_listing_change", wait)
    failing = AsyncMock(side_effect=RuntimeError("queue gone"))
    await asyncio.wait_for(
        listing.run_listing_consumer(object(), failing, stop), HANG_GUARD
    )
    assert waited == [1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 64.0]


async def test_the_start_pass_retries_beside_the_drains_until_it_passes_once(
    monkeypatch,
):
    """Review (2026-11-18): the start pass runs beside the drains, so a CLI whose probe
    keeps failing delays no drain; it retries with doubling waits until it passes."""
    wakes = WorkerWakes()
    wakes.resync()
    monkeypatch.setattr(listing, "worker_wakes", wakes)
    monkeypatch.setattr(listing, "next_listing_delay", AsyncMock(return_value=None))
    stop = asyncio.Event()
    calls: list[str] = []
    retried: list[float] = []
    stamps: list[datetime | None] = []
    db_stamp = datetime(2026, 12, 7, tzinfo=UTC)
    read_clock = AsyncMock(return_value=db_stamp)
    monkeypatch.setattr(listing, "database_now", read_clock, raising=False)

    async def start(started_at: datetime | None = None) -> int:
        """Fail twice, as a CLI whose version probe times out would, then pass."""
        calls.append("start")
        stamps.append(started_at)
        if calls.count("start") < 3:
            raise RuntimeError("codex --version timed out")
        return 0

    async def drain() -> int:
        """Record the drain."""
        calls.append("drain")
        return 0

    async def wait(_changed, _stop, _delay):
        """Give the start pass its turn instead of sleeping; stop once it has passed."""
        await asyncio.sleep(0)
        if calls.count("start") == 3:
            stop.set()

    async def retry(_stop, delay):
        """Record the start pass's wait and give the drains their turn."""
        retried.append(delay)
        await asyncio.sleep(0)

    @contextlib.asynccontextmanager
    async def no_session():
        """The queue read is stubbed, so no session is needed."""
        yield None

    monkeypatch.setattr(listing, "_wait_for_listing_change", wait)
    monkeypatch.setattr(listing, "_wait_to_retry_start", retry)
    await asyncio.wait_for(
        listing.run_listing_consumer(no_session, drain, stop, start=start), HANG_GUARD
    )
    assert calls == ["drain", "start", "drain", "start", "drain", "start"]
    assert retried == [1.0, 2.0]
    assert stamps == [db_stamp] * 3
    read_clock.assert_awaited_once_with(None)
