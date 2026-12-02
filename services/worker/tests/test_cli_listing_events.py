"""Committed requests and actual leases drive the existing CLI listing writer."""

import asyncio
import contextlib
import json
import logging
import time
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import asyncpg
import pytest
import sqlalchemy as sa
import test_cli_model_listing as listing_doubles
from db_errors import asyncpg_error
from test_cli_model_listing import (
    FakeCli,
    _agy,
    _agy_listing,
    _deps,
)

from ge_api.db.tables import User, UserCliModels
from ge_api.services.task_share_invalidation import TaskShareAuthorizationListener
from ge_api.services.user_cli_models import (
    read_listing,
    request_listing,
)
from ge_api.services.worker_wakes import QUEUE_CHANNEL, WorkerWakes
from ge_core.models.credential import CredentialKind
from ge_worker import cli_model_listing as listing

http = listing_doubles.http
sessions = listing_doubles.sessions
store = listing_doubles.store
# Seconds before a wait on the consumer's own event counts as a hang (2026-11-16: 2 s
# timed out under CPU load). Review finding shown invalid: Code rule 12 requires a
# dated incident beside a limit constant, so the date stays.
HANG_GUARD = 30


@pytest.fixture
async def queue(isolated_engine, sessions, store, tmp_path, http, monkeypatch):
    """Run the real SQL listener and writer with the recorded CLI test double."""
    wakes = WorkerWakes()
    monkeypatch.setattr(listing, "worker_wakes", wakes)
    cli = FakeCli(tmp_path, _agy_listing(), "1.2.14")
    deps = _deps(isolated_engine, store, tmp_path, cli, http)
    credential = await _agy(sessions, store, request=False)
    state = SimpleNamespace(
        wakes=wakes,
        deps=deps,
        cli=cli,
        credential=credential,
        stop=asyncio.Event(),
        idle=asyncio.Queue(),
        completed=asyncio.Queue(),
        notices=asyncio.Queue(),
        running=None,
        reads=0,
        connections=0,
    )
    original_wait = listing._wait_for_listing_change

    async def waiting(changed, stop, delay):
        """Expose each wait after its database session has closed."""
        if not state.allow_held_connection:
            assert state.connections == 0
        token = object()
        state.wait_token = token
        state.waiting = True
        state.wait_changed = changed
        state.wait_delay = delay
        state.idle.put_nowait((delay, token, changed))
        try:
            await original_wait(changed, stop, delay)
        finally:
            state.waiting = False

    async def drain():
        """Call the production sweep with the same fake CLI used by its tests."""
        assert listing.LISTING_QUEUE_SUBJECT in wakes._waiters
        result = await listing.run_listing_sweep(deps, limit=2)
        if result:
            state.completed.put_nowait(time.perf_counter())
        return result

    def received(*args):
        """Route private notifications and expose their commit timing."""
        state.notices.put_nowait(args[-1])
        wakes.receive(*args)

    def executed(_connection, _cursor, statement, *_args):
        """Count listing reads so an idle interval can prove no repeated queries."""
        if statement.lstrip().startswith("SELECT") and "user_cli_models" in statement:
            state.reads += 1

    def checked_out(*_args):
        """Count active fixture-engine connections independently of SQL dispatch."""
        state.connections += 1

    def checked_in(*_args):
        """Release the count when each session returns its connection."""
        state.connections -= 1

    monkeypatch.setattr(listing, "_wait_for_listing_change", waiting)
    sa.event.listen(isolated_engine.sync_engine, "before_cursor_execute", executed)
    sa.event.listen(isolated_engine.sync_engine, "checkout", checked_out)
    sa.event.listen(isolated_engine.sync_engine, "checkin", checked_in)
    state.allow_held_connection = False
    listener = TaskShareAuthorizationListener(
        isolated_engine.url.render_as_string(hide_password=False),
        channels={QUEUE_CHANNEL: received},
        on_reconnect=(wakes.resync,),
        on_disconnect=(wakes.disconnect,),
    )
    state.listener = listener
    await listener.start()
    assert listener.connected
    wakes.resync()

    def start():
        """Subscribe before the consumer's first durable read."""
        state.running = asyncio.create_task(
            listing.run_listing_consumer(sessions, drain, state.stop)
        )

    state.start = start
    try:
        yield state
    finally:
        state.stop.set()
        if state.running is not None:
            await asyncio.wait_for(state.running, HANG_GUARD)
        await listener.close()
        sa.event.remove(isolated_engine.sync_engine, "before_cursor_execute", executed)
        sa.event.remove(isolated_engine.sync_engine, "checkout", checked_out)
        sa.event.remove(isolated_engine.sync_engine, "checkin", checked_in)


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

    async def start() -> int:
        """Fail twice, as a CLI whose version probe times out would, then pass."""
        calls.append("start")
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




def _fail_queue_read_once(monkeypatch, error: Exception) -> list[int]:
    """Make the first queue read raise `error`; return the list of read attempts."""
    original = listing.next_listing_delay
    attempts: list[int] = []

    async def delay(session):
        """Raise on the first read, then run the production read."""
        attempts.append(len(attempts) + 1)
        if len(attempts) == 1:
            raise error
        return await original(session)

    monkeypatch.setattr(listing, "next_listing_delay", delay)
    return attempts






