"""Committed queue changes and actual deadlines drive display preparation."""

import asyncio
import importlib.util
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_trial_artifacts_api import RUNNER, _task

from ge_api.db.tables import DisplayProjectionJob, Task, TaskDisplayProjection, User
from ge_api.services import display_preparation as preparation
from ge_api.services.task_share_invalidation import TaskShareAuthorizationListener
from ge_api.services.worker_wakes import LIVE_CHANNEL, WorkerWakes
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Role


def test_display_wake_migration_follows_worker_revision():
    """The display notification migration follows the worker wake migration."""
    path = Path("services/api/migrations/versions/20261105_display_queue_wakes.py")
    spec = importlib.util.spec_from_file_location("display_wake_migration", path)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    assert migration.revision == "5dc8b3a74e90"
    assert migration.down_revision == "6b8e2a41c9f0"


async def test_committed_work_wakes_before_the_old_poll_interval(monkeypatch):
    """A committed request starts immediately while an unchanged queue stays asleep."""
    wakes = WorkerWakes()
    wakes.resync()
    snapshot, claimed, stop = (asyncio.Event() for _ in range(3))
    queued = False

    async def prepare(*_args):
        """Expose the idle snapshot and claim only the test's committed request."""
        nonlocal queued
        snapshot.set()
        if queued:
            queued = False
            claimed.set()
            return True
        return False

    monkeypatch.setattr(preparation, "worker_wakes", wakes)
    monkeypatch.setattr(preparation, "prepare_one_display", prepare)
    monkeypatch.setattr(
        preparation, "_next_display_delay", AsyncMock(return_value=None)
    )
    running = asyncio.create_task(
        preparation.run_display_preparation(object(), object(), object(), stop)
    )
    try:
        await asyncio.wait_for(snapshot.wait(), 1)
        queued = True
        wakes.receive(None, 0, LIVE_CHANNEL, preparation.DISPLAY_QUEUE_SUBJECT)
        await asyncio.wait_for(claimed.wait(), 0.5)
    finally:
        stop.set()
        await asyncio.wait_for(running, 1)


@pytest.fixture
async def queue(isolated_engine, monkeypatch):
    """Run the production queue and LISTEN connection against committed test rows."""
    sessions = []

    class Session(AsyncSession):
        """Retain session references to check that idle waits hold no transaction."""

        def __init__(self, *args, **kwargs):
            """Track each consumer and writer session."""
            super().__init__(*args, **kwargs)
            sessions.append((asyncio.current_task(), self))

    factory = async_sessionmaker(
        isolated_engine, class_=Session, expire_on_commit=False
    )
    wakes = WorkerWakes()
    monkeypatch.setattr(preparation, "worker_wakes", wakes)
    monkeypatch.setattr(preparation, "_produce_projection", AsyncMock(return_value={}))
    monkeypatch.setattr(preparation, "store_task_display", AsyncMock())
    state = SimpleNamespace(
        factory=factory,
        wakes=wakes,
        idle=asyncio.Event(),
        worked=asyncio.Event(),
        stop=asyncio.Event(),
        reads=0,
        notices=asyncio.Queue(),
        waits=asyncio.Queue(),
        deadline_expired=None,
    )
    original_prepare = preparation.prepare_one_display
    original_wait = preparation._wait_for_display_change

    async def prepared(*args, **kwargs):
        """Expose completed real claims to the test without re-reading the queue."""
        assert preparation.DISPLAY_QUEUE_SUBJECT in wakes._waiters
        worked = await original_prepare(*args, **kwargs)
        if worked:
            state.idle.clear()
            state.worked.set()
        return worked

    async def waiting(event, stop, delay):
        """Verify connections close before the consumer waits for a commit."""
        assert all(
            not session.in_transaction()
            for task, session in sessions
            if task is asyncio.current_task()
        )
        state.delay = delay
        state.waits.put_nowait((delay, asyncio.get_running_loop().time()))
        state.idle.set()
        if delay is not None and state.deadline_expired is not None:
            # Expire the production timeout after the fixture makes its row due.
            await state.deadline_expired.wait()
            assert not event.is_set()
            delay = 0
        await original_wait(event, stop, delay)

    def executed(_connection, _cursor, statement, *_args):
        """Count actual queue reads issued by the consumer."""
        if (
            statement.lstrip().startswith("SELECT")
            and "display_projection_jobs" in statement
        ):
            state.reads += 1

    def received(*args):
        """Capture commit notifications and route them through the shared registry."""
        if args[-1] == preparation.DISPLAY_QUEUE_SUBJECT:
            state.notices.put_nowait(args[-1])
        wakes.receive(*args)

    sa.event.listen(isolated_engine.sync_engine, "before_cursor_execute", executed)
    listener = TaskShareAuthorizationListener(
        isolated_engine.url.render_as_string(hide_password=False),
        channels={LIVE_CHANNEL: received},
        on_reconnect=(wakes.resync,),
        on_disconnect=(wakes.disconnect,),
    )
    state.listener = listener
    async with factory() as session:
        session.add(User(user_id=RUNNER, role=Role.CONTRIBUTOR))
        await session.commit()
    await listener.start()
    assert listener.connected
    wakes.resync()
    monkeypatch.setattr(preparation, "prepare_one_display", prepared)
    monkeypatch.setattr(preparation, "_wait_for_display_change", waiting)
    state.running = None
    try:
        yield state
    finally:
        state.stop.set()
        if state.running:
            await asyncio.wait_for(state.running, 3)
        await listener.close()
        sa.event.remove(isolated_engine.sync_engine, "before_cursor_execute", executed)


def start(queue):
    """Start the real serial consumer under the fixture's listener."""
    queue.running = asyncio.create_task(
        preparation.run_display_preparation(
            queue.factory, object(), object(), queue.stop
        )
    )


async def enqueue(queue, *, delay=0, attempts=0, lease=False):
    """Commit a valid task request with an explicit retry or lease deadline."""
    async with queue.factory() as session:
        task = await _task(session, name=uuid4().hex, visibility=TaskVisibility.PRIVATE)
        request = DisplayProjectionJob(
            task_id=task.task_id,
            available_at=sa.func.clock_timestamp() + timedelta(seconds=delay),
            attempts=attempts,
            lease_id=uuid4() if lease else None,
        )
        session.add(request)
        await session.commit()
        return task.task_id, request.job_id


async def test_startup_drain_and_idle_sessions(queue):
    """A pre-subscription commit drains once and an empty queue holds no session."""
    await enqueue(queue)
    start(queue)
    await asyncio.wait_for(queue.worked.wait(), 2)
    await asyncio.wait_for(queue.idle.wait(), 2)
    assert queue.delay is None
    reads = queue.reads
    queue.wakes.receive(None, 0, LIVE_CHANNEL, "queue:other")
    await asyncio.sleep(0.05)
    assert queue.reads == reads
    async with queue.factory() as session:
        assert (
            await session.scalar(
                sa.select(sa.func.count()).select_from(DisplayProjectionJob)
            )
            == 0
        )


async def test_source_trigger_insert_and_generation_update_notify_only_on_commit(queue):
    """SQL enqueue triggers notify both inserts and conflict updates at commit."""
    start(queue)
    await asyncio.wait_for(queue.idle.wait(), 2)
    queue.wakes.disconnect()
    async with queue.factory() as session:
        task = await _task(session, name=uuid4().hex, visibility=TaskVisibility.PRIVATE)
        task.archive_digest = "sha256:" + "a" * 64
        await session.flush()
        assert queue.notices.empty()
        await session.commit()
        task_id = task.task_id
    await asyncio.wait_for(queue.notices.get(), 2)
    async with queue.factory() as session:
        await session.execute(
            sa.update(Task)
            .where(Task.task_id == task_id)
            .values(archive_digest="sha256:" + "b" * 64)
        )
        await session.commit()
    await asyncio.wait_for(queue.notices.get(), 2)
    reads = queue.reads
    await asyncio.sleep(0.05)
    assert queue.reads == reads
    queue.wakes.resync()
    await asyncio.wait_for(queue.worked.wait(), 2)
    preparation.store_task_display.assert_awaited_once()


@pytest.mark.parametrize("lease", [False, True])
async def test_future_retry_or_foreign_lease_uses_actual_deadline(queue, lease):
    """Retry and foreign-lease deadlines claim real due rows after controlled expiry."""
    queue.deadline_expired = asyncio.Event()
    _, request_id = await enqueue(queue, delay=60, lease=lease)
    assert (
        await asyncio.wait_for(queue.notices.get(), 2)
        == preparation.DISPLAY_QUEUE_SUBJECT
    )
    start(queue)
    try:
        delay, _ = await asyncio.wait_for(queue.waits.get(), 2)
        assert delay is not None and 0 < delay <= 60
        assert not queue.worked.is_set()
        reads = queue.reads
        async with queue.factory() as session, session.begin():
            await session.execute(
                sa.text(
                    "ALTER TABLE display_projection_jobs "
                    "DISABLE TRIGGER display_preparation_update"
                )
            )
            await session.execute(
                sa.update(DisplayProjectionJob)
                .where(DisplayProjectionJob.job_id == request_id)
                .values(available_at=sa.func.clock_timestamp())
            )
            await session.execute(
                sa.text(
                    "ALTER TABLE display_projection_jobs "
                    "ENABLE TRIGGER display_preparation_update"
                )
            )
        assert queue.notices.empty()
        assert queue.reads == reads
        assert not queue.worked.is_set()
    finally:
        queue.deadline_expired.set()
    await asyncio.wait_for(queue.worked.wait(), 2)


async def test_earlier_committed_deadline_replaces_existing_timer(queue):
    """A queue update cancels its old deadline so newly due work is not stranded."""
    _, request_id = await enqueue(queue, delay=60)
    start(queue)
    await asyncio.wait_for(queue.idle.wait(), 2)
    assert queue.delay > 50
    async with queue.factory() as session:
        await session.execute(
            sa.update(DisplayProjectionJob)
            .where(DisplayProjectionJob.job_id == request_id)
            .values(available_at=sa.func.clock_timestamp())
        )
        await session.commit()
    await asyncio.wait_for(queue.worked.wait(), 2)


async def test_deleting_the_only_future_request_cancels_its_deadline(queue):
    """A committed deletion parks the consumer before its now-stale deadline."""
    _, request_id = await enqueue(queue, delay=5)
    await asyncio.wait_for(queue.notices.get(), 5)
    start(queue)
    delay, waiting_at = await asyncio.wait_for(queue.waits.get(), 5)
    assert delay is not None and delay > 0
    deadline = waiting_at + delay

    async with queue.factory() as session, session.begin():
        await session.execute(
            sa.delete(DisplayProjectionJob).where(
                DisplayProjectionJob.job_id == request_id
            )
        )
    assert (
        await asyncio.wait_for(queue.notices.get(), 5)
        == preparation.DISPLAY_QUEUE_SUBJECT
    )
    next_delay, _ = await asyncio.wait_for(queue.waits.get(), 5)
    assert next_delay is None
    assert asyncio.get_running_loop().time() < deadline
    assert not queue.worked.is_set()

    reads = queue.reads
    await asyncio.sleep(max(0, deadline - asyncio.get_running_loop().time()) + 0.05)
    assert queue.reads == reads
    preparation.store_task_display.assert_not_awaited()


async def test_exhausted_foreign_lease_publishes_failure_then_stays_idle(queue):
    """The final expired lease records failure; exhausted unleased rows stay put."""
    task_id, request_id = await enqueue(
        queue, delay=0.15, attempts=preparation.MAX_ATTEMPTS, lease=True
    )
    async with queue.factory() as session:
        await session.execute(
            sa.update(Task)
            .where(Task.task_id == task_id)
            .values(archive_digest="sha256:" + "a" * 64)
        )
        await session.commit()
        await session.execute(
            sa.update(DisplayProjectionJob)
            .where(DisplayProjectionJob.job_id == request_id)
            .values(generation=1)
        )
        await session.commit()
    start(queue)
    await asyncio.wait_for(queue.worked.wait(), 2)
    await asyncio.wait_for(queue.idle.wait(), 2)
    assert queue.delay is None
    async with queue.factory() as session:
        request = await session.get(DisplayProjectionJob, request_id)
        projection = await session.get(TaskDisplayProjection, task_id)
        assert request.attempts == preparation.MAX_ATTEMPTS
        assert request.lease_id is None
        assert projection.state == "failed"


async def test_disconnect_parks_reads_and_reconnect_drains_missed_commit(queue):
    """Disconnect parks queue reads until reconnect drains durable work."""
    start(queue)
    await asyncio.wait_for(queue.idle.wait(), 2)
    queue.idle.clear()
    assert queue.listener._connection is not None
    queue.listener._connection.terminate()
    await asyncio.wait_for(queue.idle.wait(), 2)
    reads = queue.reads
    await enqueue(queue)
    await asyncio.sleep(0.05)
    assert queue.reads == reads
    assert not queue.running.done()
    await asyncio.wait_for(queue.worked.wait(), 3)


@pytest.mark.parametrize(
    "field", ["available_at", "generation", "lease_id", "attempts"]
)
async def test_committed_scheduling_updates_notify_and_rollback_does_not(queue, field):
    """Each scheduling field wakes all consumers only when its transaction commits."""
    _, request_id = await enqueue(queue, delay=60)
    await asyncio.wait_for(queue.notices.get(), 2)
    value = {
        "available_at": sa.func.clock_timestamp(),
        "generation": 2,
        "lease_id": uuid4(),
        "attempts": 2,
    }[field]
    async with queue.factory() as session:
        statement = (
            sa.update(DisplayProjectionJob)
            .where(DisplayProjectionJob.job_id == request_id)
            .values(**{field: value})
        )
        await session.execute(statement)
        await session.rollback()
        await asyncio.sleep(0.02)
        assert queue.notices.empty()
        await session.execute(statement)
        await session.commit()
    await asyncio.wait_for(queue.notices.get(), 2)


async def test_failed_database_operation_retries_without_a_new_notification(
    queue, monkeypatch
):
    """A failed query keeps doubling its backoff, with no ceiling, while the
    notification listener stays up."""
    await enqueue(queue)
    original = preparation.prepare_one_display
    original_wait = preparation._wait_for_display_change
    attempts = 0
    delays = []

    async def transient_failure(*args):
        """Fail seven database operations before claiming the persisted request."""
        nonlocal attempts
        attempts += 1
        if attempts <= 7:
            raise OSError("connection refused")
        return await original(*args)

    async def capture_backoff(event, stop, delay):
        """Capture failure delays without sleeping; retain the normal idle wait."""
        if delay is None:
            await original_wait(event, stop, delay)
        else:
            delays.append(delay)

    monkeypatch.setattr(preparation, "prepare_one_display", transient_failure)
    monkeypatch.setattr(preparation, "_wait_for_display_change", capture_backoff)
    start(queue)
    await asyncio.wait_for(queue.worked.wait(), 3)
    assert attempts >= 8
    assert delays == [1, 2, 4, 8, 16, 32, 64]


async def test_a_failed_retry_delay_doubles_with_no_ceiling(queue, monkeypatch):
    """A request on its tenth attempt waits 2**10 s, not a capped 300 (Code rule 12)."""
    monkeypatch.setattr(preparation, "MAX_ATTEMPTS", 12)
    task_id, request_id = await enqueue(queue)
    async with queue.factory() as session:
        await session.execute(
            sa.update(Task)
            .where(Task.task_id == task_id)
            .values(archive_digest="sha256:" + "a" * 64)
        )
        # The task update resets the request, so its attempts are set after it.
        await session.execute(
            sa.update(DisplayProjectionJob)
            .where(DisplayProjectionJob.job_id == request_id)
            .values(attempts=9)
        )
        await session.commit()
    preparation._produce_projection.side_effect = OSError("storage unavailable")
    start(queue)
    await asyncio.wait_for(queue.worked.wait(), 2)
    queue.worked.clear()
    await asyncio.wait_for(queue.idle.wait(), 2)
    assert 2**10 - 5 < queue.delay <= 2**10


async def test_the_reconcile_wakes_the_consumer_only_while_a_request_is_due(queue):
    """The `display-preparation-asks` pass sends the queue's notice for a due request,
    so work a long failure backoff left drains within one reconcile period."""

    async def quiet() -> bool:
        """Whether the pass sent no notice, once any the setup committed is drained."""
        await asyncio.sleep(0.2)
        return queue.notices.empty()

    async def settle() -> None:
        """Drain the notices a setup write committed."""
        await asyncio.wait_for(queue.notices.get(), 2)
        await asyncio.sleep(0.2)
        while not queue.notices.empty():
            queue.notices.get_nowait()

    assert await preparation.wake_for_due_display_jobs(queue.factory) is False
    assert await quiet()
    await enqueue(queue, delay=3600)
    await settle()
    await enqueue(queue, attempts=preparation.MAX_ATTEMPTS)
    await settle()
    assert await preparation.wake_for_due_display_jobs(queue.factory) is False
    assert await quiet()
    await enqueue(queue, attempts=preparation.MAX_ATTEMPTS, lease=True)
    await settle()
    assert await preparation.wake_for_due_display_jobs(queue.factory) is True
    await asyncio.wait_for(queue.notices.get(), 2)


async def test_failed_preparation_retries_at_its_persisted_deadline(queue):
    """A preparation failure retries after its actual available_at without a writer."""
    task_id, _ = await enqueue(queue)
    async with queue.factory() as session:
        await session.execute(
            sa.update(Task)
            .where(Task.task_id == task_id)
            .values(archive_digest="sha256:" + "a" * 64)
        )
        await session.commit()
    preparation._produce_projection.side_effect = [OSError("storage unavailable"), {}]
    start(queue)
    await asyncio.wait_for(queue.worked.wait(), 2)
    queue.worked.clear()
    await asyncio.wait_for(queue.idle.wait(), 2)
    assert 0 < queue.delay <= 2
    await asyncio.wait_for(queue.worked.wait(), 3)
    preparation.store_task_display.assert_awaited_once()


async def test_locked_due_row_recovers_after_unlock_without_a_notification(queue):
    """A real row-lock failure backs off and recovers after an unchanged unlock."""
    _, request_id = await enqueue(queue)
    await asyncio.wait_for(queue.notices.get(), 2)
    async with AsyncSession(queue.factory.kw["bind"]) as blocker:
        assert (
            await blocker.scalar(
                sa.select(DisplayProjectionJob.job_id)
                .where(DisplayProjectionJob.job_id == request_id)
                .with_for_update()
            )
            == request_id
        )
        start(queue)
        await asyncio.wait_for(queue.idle.wait(), 2)
        assert queue.delay == 1
        assert not queue.worked.is_set()
        await blocker.rollback()
    await asyncio.wait_for(queue.worked.wait(), 3)


async def test_commit_during_empty_snapshot_is_drained_without_another_notice(
    queue, monkeypatch
):
    """A commit arriving during the initial snapshot stays pending through its wait."""
    original = preparation._next_display_delay
    snapshots = 0

    async def changed_snapshot(factory):
        """Commit work after an empty deadline read but before the consumer waits."""
        nonlocal snapshots
        delay = await original(factory)
        snapshots += 1
        if snapshots == 1:
            await enqueue(queue)
        return delay

    monkeypatch.setattr(preparation, "_next_display_delay", changed_snapshot)
    start(queue)
    await asyncio.wait_for(queue.worked.wait(), 2)
