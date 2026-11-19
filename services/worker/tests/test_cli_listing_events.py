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
import sqlalchemy.dialects.postgresql.asyncpg  # noqa: F401 -- the adapter the fixture translates through
import test_cli_model_listing as listing_doubles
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


async def test_startup_drains_pre_subscription_requests(queue):
    """Durable requests committed before consumer registration still finish."""
    await enqueue(queue)
    queue.start()
    await asyncio.wait_for(queue.completed.get(), HANG_GUARD)
    await idle(queue)
    async with queue.deps.sessions() as session:
        row = await read_listing(session, user_id="lister", harness="antigravity-cli")
    assert row.requested == []
    assert (
        row.versions["1.2.14"]["oauth_subscription"]["models"][0]["id"]
        == "gemini-3.8-flash"
    )
    assert queue.cli.calls == ["antigravity-cli"]


async def test_committed_requests_wake_with_data_parity_and_no_idle_reads(
    queue, monkeypatch
):
    """Committed notices drive claims before the guarded writer proceeds."""
    claimed = asyncio.Queue()
    release = asyncio.Event()
    original = listing._list_one

    async def list_after_claim(deps, claim):
        """Expose the real claim before allowing the existing CLI writer to run."""
        claimed.put_nowait(claim)
        await release.wait()
        return await original(deps, claim)

    monkeypatch.setattr(listing, "_list_one", list_after_claim)
    queue.start()
    await idle(queue)
    latencies = []
    outputs = []
    try:
        for _ in range(3):
            for _ in range(queue.notices.qsize()):
                queue.notices.get_nowait()
            release.clear()
            async with asyncio.timeout(10):
                committed = await enqueue(queue)
                assert await queue.notices.get() == listing.LISTING_QUEUE_SUBJECT
                claim = await claimed.get()
                assert claim.asked == (queue.credential,)
                assert queue.completed.empty()
                release.set()
                completed = await queue.completed.get()
            latencies.append((completed - committed) * 1000)
            await idle(queue)
            async with queue.deps.sessions() as session:
                row = await read_listing(
                    session, user_id="lister", harness="antigravity-cli"
                )
            assert row.requested == []
            outputs.append(row.versions["1.2.14"]["oauth_subscription"]["models"])
    finally:
        release.set()
    assert outputs[0] == outputs[1] == outputs[2]
    reads = queue.reads
    assert queue.waiting and queue.wait_delay is None
    assert not queue.wait_changed.is_set()
    queue.wakes.receive(None, 0, QUEUE_CHANNEL, "queue:other")
    assert queue.waiting and not queue.wait_changed.is_set()
    assert queue.reads == reads
    assert queue.cli.calls == ["antigravity-cli"] * 3
    print(
        "CLI_EVENT_RESULTS="
        + json.dumps(
            {
                "request_to_writer_ms": latencies,
                "idle_listing_reads": queue.reads - reads,
            }
        )
    )


async def test_request_commit_and_rollback_notifications(queue):
    """Only a committed SQL request change wakes the private queue."""
    async with queue.deps.sessions() as session:
        await request_listing(
            session,
            user_id="lister",
            harness="antigravity-cli",
            kind=CredentialKind.OAUTH_SUBSCRIPTION,
            version="1.2.14",
            asked=queue.credential,
        )
        assert queue.notices.empty()
        await session.rollback()
    assert queue.notices.empty()
    await enqueue(queue)
    assert (
        await asyncio.wait_for(queue.notices.get(), HANG_GUARD)
        == listing.LISTING_QUEUE_SUBJECT
    )
    async with queue.deps.sessions() as session, session.begin():
        await session.execute(sa.update(UserCliModels).values(versions={"fixture": {}}))
    async with queue.deps.sessions() as session, session.begin():
        await session.execute(
            sa.text("SELECT pg_notify('ge_worker_queues', 'barrier')")
        )
    assert await asyncio.wait_for(queue.notices.get(), HANG_GUARD) == "barrier"
    assert queue.notices.empty()
    async with queue.deps.sessions() as session, session.begin():
        await session.execute(sa.delete(UserCliModels))
    assert (
        await asyncio.wait_for(queue.notices.get(), HANG_GUARD)
        == listing.LISTING_QUEUE_SUBJECT
    )


async def test_existing_idle_row_request_update_wakes_and_claims(queue, monkeypatch):
    """A request on an existing idle row wakes the listener and is claimed."""
    await enqueue(queue)
    queue.start()
    await asyncio.wait_for(queue.completed.get(), HANG_GUARD)

    # PostgreSQL delivers this committed marker after the earlier row notices.
    async with queue.deps.sessions() as session, session.begin():
        await session.execute(
            sa.text("SELECT pg_notify('ge_worker_queues', 'barrier')")
        )
    while await asyncio.wait_for(queue.notices.get(), HANG_GUARD) != "barrier":
        pass
    await idle(queue)
    assert queue.notices.empty()
    async with queue.deps.sessions() as session:
        row = await read_listing(session, user_id="lister", harness="antigravity-cli")
        assert row is not None and row.requested == []

    claimed = asyncio.Queue()
    release = asyncio.Event()
    original = listing._list_one

    async def hold_claim(deps, claim):
        """Keep the writer from producing its own notice until the claim is seen."""
        claimed.put_nowait(claim)
        await release.wait()
        return await original(deps, claim)

    monkeypatch.setattr(listing, "_list_one", hold_claim)
    try:
        await enqueue(queue)
        assert (
            await asyncio.wait_for(queue.notices.get(), HANG_GUARD)
            == listing.LISTING_QUEUE_SUBJECT
        )
        claim = await asyncio.wait_for(claimed.get(), HANG_GUARD)
        assert claim.asked == (queue.credential,)
    finally:
        release.set()
    await asyncio.wait_for(queue.completed.get(), HANG_GUARD)


async def test_disconnect_waits_without_reads_and_reconnect_drains(queue, monkeypatch):
    """Reconnect recovers a request committed while all notifications were lost."""
    queue.start()
    await idle(queue)
    from ge_api.services import task_share_invalidation as invalidation

    reconnect = asyncio.Event()
    connect = invalidation.connect_one

    async def connect_after_gap(*args, **kwargs):
        """Keep the real listener disconnected until the missed request commits."""
        await reconnect.wait()
        return await connect(*args, **kwargs)

    monkeypatch.setattr(invalidation, "connect_one", connect_after_gap)
    queue.listener._connection.terminate()
    await idle(queue)
    assert not queue.wakes.available
    reads = queue.reads
    queue.wakes.disconnect()
    await idle(queue)
    assert queue.reads == reads
    await enqueue(queue)
    reads = queue.reads
    assert not queue.wakes.available
    assert queue.waiting and queue.wait_delay is None
    assert not queue.wait_changed.is_set()
    assert queue.reads == reads
    assert not queue.cli.calls
    reconnect.set()
    await asyncio.wait_for(queue.completed.get(), HANG_GUARD)
    assert queue.cli.calls == ["antigravity-cli"]


async def test_request_during_final_snapshot_is_not_lost(queue, monkeypatch):
    """A commit between the last snapshot and wait remains an actionable event."""
    original = listing.next_listing_delay
    inserted = False

    async def snapshot(session):
        """Write immediately after the empty durable snapshot, before its wait."""
        nonlocal inserted
        delay = await original(session)
        if not inserted:
            inserted = True
            await enqueue(queue)
            await asyncio.wait_for(queue.notices.get(), HANG_GUARD)
        return delay

    monkeypatch.setattr(listing, "next_listing_delay", snapshot)
    queue.start()
    await asyncio.wait_for(queue.completed.get(), HANG_GUARD)
    assert queue.cli.calls == ["antigravity-cli"]


async def test_duplicate_notices_cannot_duplicate_a_completed_listing(queue):
    """Repeated delivery changes no completed request or saved result."""
    await enqueue(queue)
    queue.start()
    await asyncio.wait_for(queue.completed.get(), HANG_GUARD)
    await idle(queue)
    for _ in range(3):
        queue.wakes.receive(None, 0, QUEUE_CHANNEL, listing.LISTING_QUEUE_SUBJECT)
    await idle(queue)
    assert queue.cli.calls == ["antigravity-cli"]


async def test_actual_lease_deadline_retries_without_another_write(queue, monkeypatch):
    """A crashed listing retains the two-attempt contract without periodic sweeps."""
    original = listing._list_one
    attempts = []

    async def list_one(deps, claim):
        """Fail the first claimed operation before running the existing writer."""
        attempts.append(claim.attempts)
        if claim.attempts == 1:
            raise RuntimeError("simulated process failure")
        return await original(deps, claim)

    monkeypatch.setattr(listing, "_list_one", list_one)
    monkeypatch.setattr(listing, "LISTING_LEASE", timedelta(seconds=0.2))
    await enqueue(queue)
    queue.start()
    await asyncio.wait_for(queue.completed.get(), HANG_GUARD)
    await idle(queue)
    assert attempts == [1, 2]
    assert queue.cli.calls == ["antigravity-cli"]


async def test_two_failed_leases_retire_request_without_cli_call(queue, monkeypatch):
    """An exhausted request becomes listing_timed_out and then waits indefinitely."""
    monkeypatch.setattr(
        listing, "_list_one", AsyncMock(side_effect=RuntimeError("lost"))
    )
    monkeypatch.setattr(listing, "LISTING_LEASE", timedelta(seconds=0.1))
    await enqueue(queue)
    queue.start()
    await idle(queue)
    async with queue.deps.sessions() as session:
        row = await read_listing(session, user_id="lister", harness="antigravity-cli")
    assert row.requested == []
    assert row.versions["1.2.14"]["oauth_subscription"]["reason"] == "listing_timed_out"
    assert listing._list_one.await_count == 2
    assert not queue.cli.calls


@pytest.mark.parametrize("locked", [User, UserCliModels])
async def test_locked_ready_request_uses_failure_backoff_then_recovers(queue, locked):
    """A principal or request lock cannot cause a zero-deadline busy loop; its waits end
    on the consumer's events, never on a deadline the test races."""
    await enqueue(queue)
    queue.allow_held_connection = True
    async with queue.deps.sessions() as holder:
        await holder.execute(sa.select(locked).with_for_update(key_share=True))
        queue.start()
        delay, _, _ = await asyncio.wait_for(queue.idle.get(), HANG_GUARD)
        assert delay == 1.0
        assert not queue.cli.calls
        await holder.rollback()
    await asyncio.wait_for(queue.completed.get(), HANG_GUARD)
    assert queue.cli.calls == ["antigravity-cli"]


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


async def test_a_new_request_ends_a_failure_wait_before_it_expires(queue, monkeypatch):
    """No reconcile row remains, so a committed request's notice is what ends a long
    failure wait and starts the next sweep."""
    original = listing.run_listing_sweep
    original_wait = listing._wait_for_listing_change
    failed = False

    async def fail_once(*args, **kwargs):
        """Fail the first sweep, then list requests as production does."""
        nonlocal failed
        if not failed:
            failed = True
            raise RuntimeError("queue gone")
        return await original(*args, **kwargs)

    async def long_wait(changed, stop, delay):
        """Stretch a failure wait to 60 s so only a notice can end it in time."""
        await original_wait(changed, stop, None if delay is None else 60.0)

    monkeypatch.setattr(listing, "run_listing_sweep", fail_once)
    monkeypatch.setattr(listing, "_wait_for_listing_change", long_wait)
    queue.start()
    delay, _, _ = await asyncio.wait_for(queue.idle.get(), HANG_GUARD)
    assert delay == 60.0
    await enqueue(queue)
    await asyncio.wait_for(queue.completed.get(), HANG_GUARD)
    assert queue.cli.calls == ["antigravity-cli"]


def _queue_read_error(driver_error: Exception) -> sa.exc.DBAPIError:
    """A queue read's error as SQLAlchemy's asyncpg adapter raises it: the driver's
    error translated to its DBAPI class, with the SQLSTATE copied onto it."""
    dbapi = sa.dialects.postgresql.asyncpg.PGDialect_asyncpg.import_dbapi()
    translated = dbapi._asyncpg_error_translate[asyncpg.PostgresError](
        f"{type(driver_error)}: {driver_error}"
    )
    translated.pgcode = translated.sqlstate = driver_error.sqlstate
    return sa.exc.DBAPIError("SELECT ... FOR UPDATE NOWAIT", {}, translated)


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


async def test_refused_queue_row_lock_logs_warning_and_retries(
    queue, monkeypatch, caplog
):
    """A NOWAIT refusal is contention: no ERROR record, and the read is retried."""
    attempts = _fail_queue_read_once(
        monkeypatch,
        _queue_read_error(asyncpg.exceptions.LockNotAvailableError("row locked")),
    )
    with caplog.at_level(logging.WARNING, logger="ge_worker.cli_model_listing"):
        queue.start()
        await idle(queue)
    records = [r for r in caplog.records if r.name == listing.logger.name]
    assert [r.levelno for r in records] == [logging.WARNING]
    assert records[0].exc_info is None
    assert attempts == [1, 2]
    assert not queue.cli.calls


async def test_other_queue_read_error_still_logs_error(queue, monkeypatch, caplog):
    """Any other failure of the queue read keeps its ERROR record with a traceback."""
    attempts = _fail_queue_read_once(monkeypatch, RuntimeError("queue gone"))
    with caplog.at_level(logging.WARNING, logger="ge_worker.cli_model_listing"):
        queue.start()
        await idle(queue)
    records = [r for r in caplog.records if r.name == listing.logger.name]
    assert [r.levelno for r in records] == [logging.ERROR]
    assert records[0].exc_info is not None
    assert attempts == [1, 2]


async def test_a_long_group_in_one_lane_holds_back_no_other_users_request(
    queue, isolated_engine, sessions, store, tmp_path, http, monkeypatch
):
    """Review (2026-11-18): while one user's group of failing sign-ins is in flight in
    one lane, another user's request queued meanwhile is listed by the other lane."""
    queue.allow_held_connection = True
    cli = listing_doubles._failing_agy(tmp_path, listing=_agy_listing())
    deps = _deps(isolated_engine, store, tmp_path, cli, http)
    slow = [
        await _agy(
            sessions,
            store,
            secret=listing_doubles._agy_token(f"{word}-dead"),
            user_id="slow",
            label=f"{word} agy",
        )
        for word in ("one", "two", "three")
    ]
    in_flight, release = asyncio.Event(), asyncio.Event()
    written = {"slow": asyncio.Event(), "lister": asyncio.Event()}
    attempt, write = listing._attempt, listing._write

    async def held_attempt(deps, claim, row, binary, credential_id):
        """Hold the slow user's group in flight until the test releases it."""
        if claim.user_id == "slow":
            in_flight.set()
            await release.wait()
        return await attempt(deps, claim, row, binary, credential_id)

    async def noted_write(sessions, claim, result, attempts):
        """Note each user's write once the sweep has stored it."""
        await write(sessions, claim, result, attempts)
        written[claim.user_id].set()

    monkeypatch.setattr(listing, "_attempt", held_attempt)
    monkeypatch.setattr(listing, "_write", noted_write)
    consumer = asyncio.create_task(
        listing.run_listing_consumer(
            sessions,
            lambda: listing.run_listing_sweep(deps, limit=1),
            queue.stop,
            lanes=2,
        )
    )
    try:
        await asyncio.wait_for(in_flight.wait(), HANG_GUARD)
        await enqueue(queue)
        await asyncio.wait_for(written["lister"].wait(), HANG_GUARD)
        assert not written["slow"].is_set()
    finally:
        release.set()
        queue.stop.set()
        await asyncio.wait_for(consumer, HANG_GUARD)

    async with sessions() as session:
        theirs = await read_listing(session, user_id="slow", harness="antigravity-cli")
        mine = await read_listing(session, user_id="lister", harness="antigravity-cli")
    refused = theirs.versions["1.2.14"]["oauth_subscription"]["unusable"]
    assert sorted(refused) == sorted(str(sign_in) for sign_in in slow)
    assert mine.versions["1.2.14"]["oauth_subscription"]["models"]
