"""Held runner-image head handoff witnesses."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from temporalio.service import RPCError, RPCStatusCode
from test_preparation_awaiter import DIGEST, _jobs, _rows, _SignalClient

from ge_api.db.tables import JobSubmission
from ge_core.config import TemporalSettings
from ge_core.ports.runner import RunStatus
from ge_worker.activities import JobActivities
from ge_worker.runner_policy import preparation_identity
from ge_worker.service import _held_image_group_of

pytest_plugins = ["test_preparation_awaiter"]


async def test_departing_image_head_hands_off_its_retry(lane, sessions) -> None:
    """A definitively missing workflow transfers the old head's deadline."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    ids = await _jobs(sessions, 2)
    for job_id in ids:
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    rows = await _rows(sessions, ids)
    head = min(rows, key=lambda row: (row.runner_image_held_at, row.job_id))
    follower = next(row for row in rows if row.job_id != head.job_id)
    async with sessions() as session:
        deadline = await session.scalar(sa.select(sa.func.clock_timestamp()))
        deadline += timedelta(seconds=30)
        await session.execute(
            sa.update(type(head))
            .where(type(head).job_id == head.job_id)
            .values(due_at=deadline, runner_image_retry_at=deadline)
        )
        await session.commit()

    lane.service._settings = SimpleNamespace(activity_heartbeat_seconds=120.0)
    activities = JobActivities(
        lane.service,
        _SignalClient(),
        TemporalSettings(),
        host_queue=None,  # type: ignore[arg-type]
    )
    activities._workflow_running = AsyncMock(return_value=False)
    assert await activities._release_orphan((head.job_id, "run-1")) is True
    rows = {row.job_id: row for row in await _rows(sessions, ids)}
    assert rows[head.job_id].workflow_run_id is None
    assert rows[follower.job_id].due_at == deadline


@pytest.mark.parametrize("delivery_delay", [0, 15])
async def test_orphan_handoff_keeps_retry_and_delivery_deadlines(
    lane, sessions, delivery_delay
) -> None:
    """Transfer the probe deadline and any later transport retry independently."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    ids = await _jobs(sessions, 2)
    for job_id in ids:
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    rows = await _rows(sessions, ids)
    head = min(rows, key=lambda row: (row.runner_image_held_at, row.job_id))
    follower = next(row for row in rows if row.job_id != head.job_id)
    async with sessions() as session:
        retry_at = await session.scalar(sa.select(sa.func.clock_timestamp()))
        retry_at += timedelta(seconds=15)
        due_at = retry_at + timedelta(seconds=delivery_delay)
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == head.job_id)
            .values(runner_image_retry_at=retry_at, due_at=due_at)
        )
        await session.commit()
    lane.service._settings = SimpleNamespace(activity_heartbeat_seconds=120.0)
    activities = JobActivities(
        lane.service, _SignalClient(), TemporalSettings(), host_queue=None
    )
    activities._workflow_running = AsyncMock(return_value=False)
    assert await activities._release_orphan((head.job_id, "run-1")) is True
    rows = {row.job_id: row for row in await _rows(sessions, ids)}
    assert rows[follower.job_id].runner_image_retry_at == retry_at
    assert rows[follower.job_id].due_at == due_at


async def test_orphan_handoff_skips_a_cancelling_follower(lane, sessions) -> None:
    """The next eligible follower receives the departed head's deadline."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    ids = await _jobs(sessions, 3)
    for job_id in ids:
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    head, cancelling, successor = sorted(
        await _rows(sessions, ids),
        key=lambda row: (row.runner_image_held_at, row.job_id),
    )
    async with sessions() as session:
        deadline = await session.scalar(sa.select(sa.func.clock_timestamp()))
        deadline += timedelta(seconds=30)
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == head.job_id)
            .values(runner_image_retry_at=deadline, due_at=deadline)
        )
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == cancelling.job_id)
            .values(cancel_requested_at=sa.func.now())
        )
        await session.commit()
    lane.service._settings = SimpleNamespace(activity_heartbeat_seconds=120.0)
    activities = JobActivities(
        lane.service, _SignalClient(), TemporalSettings(), host_queue=None
    )
    activities._workflow_running = AsyncMock(return_value=False)
    assert await activities._release_orphan((head.job_id, "run-1")) is True
    rows = {row.job_id: row for row in await _rows(sessions, ids)}
    assert rows[cancelling.job_id].runner_image_retry_at is None
    assert rows[successor.job_id].due_at == deadline


async def test_handoff_rearms_existing_successor_retry(lane, sessions) -> None:
    """An already armed successor cannot postpone the departed head's retry."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    ids = await _jobs(sessions, 2)
    for job_id in ids:
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    rows = await _rows(sessions, ids)
    head = min(rows, key=lambda row: (row.runner_image_held_at, row.job_id))
    follower = next(row for row in rows if row.job_id != head.job_id)
    head_retry = head.runner_image_retry_at
    assert head_retry is not None
    async with sessions() as session:
        retry_at = await session.scalar(sa.select(sa.func.clock_timestamp()))
        retry_at += timedelta(seconds=60)
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == follower.job_id)
            .values(runner_image_retry_at=retry_at, due_at=None)
        )
        await session.commit()
    lane.service._settings = SimpleNamespace(activity_heartbeat_seconds=120.0)
    activities = JobActivities(
        lane.service, _SignalClient(), TemporalSettings(), host_queue=None
    )
    activities._workflow_running = AsyncMock(return_value=False)
    assert await activities._release_orphan((head.job_id, "run-1")) is True
    [after] = await _rows(sessions, [follower.job_id])
    assert after.runner_image_retry_at == head_retry
    assert after.due_at == head_retry


async def test_missing_due_wake_hands_off_exact_head(lane, sessions) -> None:
    """Reconcile transfers the exact deadline after a NOT_FOUND wake."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    ids = await _jobs(sessions, 2)
    for job_id in ids:
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    rows = await _rows(sessions, ids)
    head = min(rows, key=lambda row: (row.runner_image_held_at, row.job_id))
    follower = next(row for row in rows if row.job_id != head.job_id)
    async with sessions() as session:
        deadline = await session.scalar(sa.select(sa.func.clock_timestamp()))
        deadline -= timedelta(seconds=1)
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == head.job_id)
            .values(due_at=deadline, runner_image_retry_at=deadline)
        )
        await session.commit()
    handle = SimpleNamespace(
        signal=AsyncMock(side_effect=RPCError("missing", RPCStatusCode.NOT_FOUND, b""))
    )
    client = SimpleNamespace(get_workflow_handle=lambda _id: handle)
    lane.service._settings = SimpleNamespace(activity_heartbeat_seconds=120.0)
    activities = JobActivities(
        lane.service, client, TemporalSettings(), host_queue=None
    )
    async with sessions() as session:
        observed = (
            await session.execute(
                activities._looks().where(JobSubmission.job_id == head.job_id)
            )
        ).one()
    assert await activities._wake_held_preparation(observed) is False
    rows = {row.job_id: row for row in await _rows(sessions, ids)}
    assert rows[head.job_id].workflow_run_id == "run-1"
    assert rows[follower.job_id].runner_image_retry_at is None
    activities._workflow_running = AsyncMock(
        side_effect=lambda job_id: job_id != head.job_id
    )
    assert await activities.reconcile_orphans() == 1
    rows = {row.job_id: row for row in await _rows(sessions, ids)}
    assert rows[head.job_id].workflow_run_id is None
    assert rows[follower.job_id].runner_image_retry_at == deadline
    assert rows[follower.job_id].due_at == deadline


async def test_stale_missing_wake_cannot_handoff_a_replacement(lane, sessions) -> None:
    """A NOT_FOUND from the old workflow cannot release its replacement."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    ids = await _jobs(sessions, 2)
    for job_id in ids:
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    rows = await _rows(sessions, ids)
    head = min(rows, key=lambda row: (row.runner_image_held_at, row.job_id))
    follower = next(row for row in rows if row.job_id != head.job_id)

    async def replace_then_fail(_name):
        """Replace the workflow after the old wake was read."""
        async with sessions() as session:
            await session.execute(
                sa.update(JobSubmission)
                .where(JobSubmission.job_id == head.job_id)
                .values(workflow_run_id="run-2")
            )
            await session.commit()
        raise RPCError("missing", RPCStatusCode.NOT_FOUND, b"")

    handle = SimpleNamespace(signal=replace_then_fail)
    client = SimpleNamespace(get_workflow_handle=lambda _id: handle)
    lane.service._settings = SimpleNamespace(activity_heartbeat_seconds=120.0)
    activities = JobActivities(
        lane.service, client, TemporalSettings(), host_queue=None
    )
    async with sessions() as session:
        observed = (
            await session.execute(
                activities._looks().where(JobSubmission.job_id == head.job_id)
            )
        ).one()
    assert await activities._wake_held_preparation(observed) is False
    rows = {row.job_id: row for row in await _rows(sessions, ids)}
    assert rows[head.job_id].workflow_run_id == "run-2"
    assert rows[follower.job_id].due_at is None


@pytest.mark.parametrize("changed", ["digest", "deadline", "status"])
async def test_stale_missing_wake_keeps_a_changed_generation(
    lane, sessions, changed
) -> None:
    """A late missing response cannot release a changed hold of the same owner."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    ids = await _jobs(sessions, 2)
    for job_id in ids:
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    rows = await _rows(sessions, ids)
    head = min(rows, key=lambda row: (row.runner_image_held_at, row.job_id))
    follower = next(row for row in rows if row.job_id != head.job_id)

    async def change_then_fail(_name):
        """Change one observed generation field before the RPC returns."""
        values = {
            "digest": {
                "runner_image_digest": "registry.test/ge/runner@sha256:" + "c" * 64
            },
            "deadline": {"due_at": sa.func.clock_timestamp() + timedelta(seconds=60)},
            "status": {"status": RunStatus.RUNNING},
        }[changed]
        async with sessions() as session:
            await session.execute(
                sa.update(JobSubmission)
                .where(JobSubmission.job_id == head.job_id)
                .values(**values)
            )
            await session.commit()
        raise RPCError("missing", RPCStatusCode.NOT_FOUND, b"")

    handle = SimpleNamespace(signal=change_then_fail)
    client = SimpleNamespace(get_workflow_handle=lambda _id: handle)
    lane.service._settings = SimpleNamespace(activity_heartbeat_seconds=120.0)
    activities = JobActivities(
        lane.service, client, TemporalSettings(), host_queue=None
    )
    async with sessions() as session:
        observed = (
            await session.execute(
                activities._looks().where(JobSubmission.job_id == head.job_id)
            )
        ).one()
    assert await activities._wake_held_preparation(observed) is False
    rows = {row.job_id: row for row in await _rows(sessions, ids)}
    assert rows[head.job_id].workflow_run_id == "run-1"
    assert rows[follower.job_id].runner_image_retry_at is None
    assert rows[follower.job_id].due_at is None


@pytest.mark.parametrize("pinned", [False, True], ids=["unpinned", "pinned"])
@pytest.mark.parametrize("delivery_delay", [0, 15])
async def test_cancelled_image_head_hands_off_its_retry(
    lane, sessions, pinned, delivery_delay
) -> None:
    """When cancellation takes a held head, its follower keeps the deadline."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    ids = await _jobs(sessions, 2)
    if pinned:
        inspect = lane.runner.inspect_runner_image

        async def inspect_pinned(reference=None):
            """Keep an already pinned digest held while the registry is unavailable."""
            if reference is not None and lane.runner.reasons:
                return list(lane.runner.reasons), None
            return await inspect(reference)

        lane.runner.inspect_runner_image = inspect_pinned
        async with sessions() as session:
            await session.execute(
                sa.update(JobSubmission)
                .where(JobSubmission.job_id.in_(ids))
                .values(
                    runner_image_workflow_id=lane.identity,
                    runner_image_digest=DIGEST,
                    runner_image_run_id="retained-run",
                    runner_image_started_at=sa.func.clock_timestamp(),
                )
            )
            await session.commit()
    for job_id in ids:
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    rows = await _rows(sessions, ids)
    head = min(rows, key=lambda row: (row.runner_image_held_at, row.job_id))
    follower = next(row for row in rows if row.job_id != head.job_id)
    async with sessions() as session:
        deadline = await session.scalar(sa.select(sa.func.clock_timestamp()))
        deadline += timedelta(seconds=30)
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == head.job_id)
            .values(
                due_at=deadline + timedelta(seconds=delivery_delay),
                runner_image_retry_at=deadline,
                cancel_requested_at=sa.func.now(),
            )
        )
        await session.commit()

    lane.service._finish_cancellation = AsyncMock(return_value=None)
    lane.service._retire_live_if_terminal = lambda _job, _outcome: None
    await lane.service.cancel(head.job_id, "run-1")
    rows = {row.job_id: row for row in await _rows(sessions, ids)}
    assert rows[follower.job_id].runner_image_retry_at == deadline
    assert rows[follower.job_id].due_at == deadline + timedelta(seconds=delivery_delay)


async def test_cancelled_unarmed_head_arms_follower_immediately(lane, sessions) -> None:
    """An unarmed departing head transfers an immediate retry to its follower."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    ids = await _jobs(sessions, 2)
    for job_id in ids:
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    head, follower = sorted(
        await _rows(sessions, ids),
        key=lambda row: (row.runner_image_held_at, row.job_id),
    )
    async with sessions() as session:
        before = await session.scalar(sa.select(sa.func.clock_timestamp()))
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == head.job_id)
            .values(
                runner_image_retry_at=None,
                due_at=None,
                cancel_requested_at=sa.func.now(),
            )
        )
        await session.commit()
    lane.service._finish_cancellation = AsyncMock(return_value=None)
    lane.service._retire_live_if_terminal = lambda _job, _outcome: None
    await lane.service.cancel(head.job_id, "run-1")
    [after] = await _rows(sessions, [follower.job_id])
    async with sessions() as session:
        now = await session.scalar(sa.select(sa.func.clock_timestamp()))
    assert before is not None and now is not None
    assert after.runner_image_retry_at is not None
    assert before <= after.runner_image_retry_at <= now
    assert after.due_at == after.runner_image_retry_at


async def test_cancel_waits_for_group_without_holding_job_row(lane, sessions) -> None:
    """Cancellation waits group-first, then runs cleanup outside that lock."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    [job_id] = await _jobs(sessions, 1)
    assert await lane.service.prepare_wait(job_id, "run-1") is True
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == job_id)
            .values(cancel_requested_at=sa.func.now())
        )
        await session.commit()
    [head] = await _rows(sessions, [job_id])
    waiting = asyncio.Event()

    def watch_group(_conn, _cursor, statement, _parameters, _context, _many):
        """Observe the cancellation's group-lock attempt."""
        if "pg_advisory_xact_lock" in statement:
            waiting.set()

    async def cleanup(session, _job):
        """Cleanup may perform I/O only after the group lock is released."""
        held = await session.scalar(
            sa.text(
                "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE pid = pg_backend_pid() "
                "AND locktype = 'advisory' AND granted)"
            )
        )
        assert not held
        return None

    lane.service._finish_cancellation = cleanup
    lane.service._retire_live_if_terminal = lambda _job, _outcome: None
    engine = sessions.kw["bind"].sync_engine
    async with sessions() as holder:
        await lane.service._lock_held_preparation_group(
            holder, _held_image_group_of(head)
        )
        sa.event.listen(engine, "before_cursor_execute", watch_group)
        task = asyncio.create_task(lane.service.cancel(job_id, "run-1"))
        try:
            await asyncio.wait_for(waiting.wait(), timeout=10)
            locked = await holder.scalar(
                sa.select(JobSubmission.job_id)
                .where(JobSubmission.job_id == job_id)
                .with_for_update(nowait=True)
            )
            assert locked == job_id
            await holder.commit()
            await asyncio.wait_for(task, timeout=10)
        finally:
            sa.event.remove(engine, "before_cursor_execute", watch_group)
            if not task.done():
                task.cancel()


async def test_permanent_head_refusal_arms_the_old_group(lane, sessions) -> None:
    """A failed preparation leaves its next held sibling with the expired retry."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    ids = await _jobs(sessions, 2)
    for job_id in ids:
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    rows = await _rows(sessions, ids)
    head = min(rows, key=lambda row: (row.runner_image_held_at, row.job_id))
    follower = next(row for row in rows if row.job_id != head.job_id)
    async with sessions() as session:
        deadline = await session.scalar(sa.select(sa.func.clock_timestamp()))
        deadline -= timedelta(seconds=1)
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == head.job_id)
            .values(
                runner_image_error="publication failed",
                runner_image_retry_at=deadline,
                due_at=deadline,
            )
        )
        await session.commit()
    assert await lane.service.prepare_wait(head.job_id, "run-1") is False
    rows = {row.job_id: row for row in await _rows(sessions, ids)}
    assert rows[head.job_id].status is RunStatus.FAILED
    assert rows[follower.job_id].runner_image_held_at is not None
    assert rows[follower.job_id].runner_image_retry_at == deadline
    assert rows[follower.job_id].due_at == deadline


async def test_policy_change_hands_retry_to_old_identity(lane, sessions) -> None:
    """A new policy's held retry cannot leave the old identity without a head."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    ids = await _jobs(sessions, 2)
    for job_id in ids:
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    rows = await _rows(sessions, ids)
    head = min(rows, key=lambda row: (row.runner_image_held_at, row.job_id))
    follower = next(row for row in rows if row.job_id != head.job_id)
    old_identity = preparation_identity(
        lane.request.workflow_id, "registry.test/ge/old:main"
    )
    async with sessions() as session:
        deadline = await session.scalar(sa.select(sa.func.clock_timestamp()))
        deadline -= timedelta(seconds=1)
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id.in_(ids))
            .values(runner_image_workflow_id=old_identity)
        )
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == head.job_id)
            .values(runner_image_retry_at=deadline, due_at=deadline)
        )
        await session.commit()
    assert await lane.service.prepare_wait(head.job_id, "run-1") is True
    rows = {row.job_id: row for row in await _rows(sessions, ids)}
    assert rows[head.job_id].runner_image_workflow_id == lane.identity
    assert rows[follower.job_id].runner_image_workflow_id == old_identity
    assert rows[follower.job_id].runner_image_held_at is not None
    assert rows[follower.job_id].runner_image_retry_at == deadline
    assert rows[follower.job_id].due_at == deadline


@pytest.mark.parametrize("recovery", ["start", "event", "sweep"])
async def test_interrupted_postcommit_handoff_recovers(
    lane, sessions, recovery
) -> None:
    """An unarmed successor is recovered by each existing recovery path."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    ids = await _jobs(sessions, 2)
    for job_id in ids:
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    rows = await _rows(sessions, ids)
    head = min(rows, key=lambda row: (row.runner_image_held_at, row.job_id))
    follower = next(row for row in rows if row.job_id != head.job_id)
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == head.job_id)
            .values(
                runner_image_error="publication failed",
                runner_image_retry_at=sa.func.clock_timestamp() - timedelta(seconds=1),
                due_at=sa.func.clock_timestamp() - timedelta(seconds=1),
            )
        )
        await session.commit()
    arm = lane.service._arm_held_group
    lane.service._arm_held_group = AsyncMock(side_effect=RuntimeError("stopped"))
    with pytest.raises(RuntimeError, match="stopped"):
        await lane.service.prepare_wait(head.job_id, "run-1")
    lane.service._arm_held_group = arm
    rows = {row.job_id: row for row in await _rows(sessions, ids)}
    assert rows[head.job_id].status is RunStatus.FAILED
    assert rows[follower.job_id].runner_image_held_at is not None
    assert rows[follower.job_id].runner_image_retry_at is None
    assert rows[follower.job_id].due_at is None
    if recovery == "start":
        await lane.service.recover_held_preparations()
    elif recovery == "event":
        await lane.service._authorize_held_preparations([follower.job_id])
    else:
        await lane.service.recover_unarmed_held_heads()
    [recovered] = await _rows(sessions, [follower.job_id])
    assert recovered.runner_image_retry_at is not None
    assert recovered.due_at == recovered.runner_image_retry_at
