"""Held runner-image head handoff witnesses."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from temporalio.client import Client
from temporalio.service import RPCError, RPCStatusCode
from test_preparation_awaiter import DIGEST, _jobs, _rows, _SignalClient

from ge_api.db.tables import JobSubmission
from ge_core.config import TemporalSettings
from ge_core.ports.runner import RunStatus
from ge_worker.activities import JobActivities
from ge_worker.runner_policy import preparation_identity
from ge_worker.service import _held_image_group_of

pytest_plugins = ["test_preparation_awaiter"]


async def test_departing_image_head_hands_off_its_retry(
    lane, sessions, monkeypatch
) -> None:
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
        host_queue=None,
    )
    monkeypatch.setattr(activities, "_workflow_running", AsyncMock(return_value=False))
    assert await activities._release_orphan((head.job_id, "run-1")) is True
    rows = {row.job_id: row for row in await _rows(sessions, ids)}
    assert rows[head.job_id].workflow_run_id is None
    assert rows[follower.job_id].due_at == deadline


@pytest.mark.parametrize("delivery_delay", [0, 15])
async def test_orphan_handoff_keeps_retry_and_delivery_deadlines(
    lane, sessions, delivery_delay, monkeypatch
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
    monkeypatch.setattr(activities, "_workflow_running", AsyncMock(return_value=False))
    assert await activities._release_orphan((head.job_id, "run-1")) is True
    rows = {row.job_id: row for row in await _rows(sessions, ids)}
    assert rows[follower.job_id].runner_image_retry_at == retry_at
    assert rows[follower.job_id].due_at == due_at


async def test_orphan_handoff_skips_a_cancelling_follower(
    lane, sessions, monkeypatch
) -> None:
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
    monkeypatch.setattr(activities, "_workflow_running", AsyncMock(return_value=False))
    assert await activities._release_orphan((head.job_id, "run-1")) is True
    rows = {row.job_id: row for row in await _rows(sessions, ids)}
    assert rows[cancelling.job_id].runner_image_retry_at is None
    assert rows[successor.job_id].due_at == deadline


async def test_handoff_rearms_existing_successor_retry(
    lane, sessions, monkeypatch
) -> None:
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
    monkeypatch.setattr(activities, "_workflow_running", AsyncMock(return_value=False))
    assert await activities._release_orphan((head.job_id, "run-1")) is True
    [after] = await _rows(sessions, [follower.job_id])
    assert after.runner_image_retry_at == head_retry
    assert after.due_at == head_retry


async def test_missing_due_wake_hands_off_exact_head(
    lane, sessions, monkeypatch
) -> None:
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
        lane.service, cast(Client, client), TemporalSettings(), host_queue=None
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
    monkeypatch.setattr(
        activities,
        "_workflow_running",
        AsyncMock(side_effect=lambda job_id: job_id != head.job_id),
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
        lane.service, cast(Client, client), TemporalSettings(), host_queue=None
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
        values = cast(
            dict[str, object],
            {
                "digest": {
                    "runner_image_digest": "registry.test/ge/runner@sha256:" + "c" * 64
                },
                "deadline": {
                    "due_at": sa.func.clock_timestamp() + timedelta(seconds=60)
                },
                "status": {"status": RunStatus.RUNNING},
            }[changed],
        )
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
        lane.service, cast(Client, client), TemporalSettings(), host_queue=None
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


async def test_bulk_cancel_follower_first_keeps_heads_retry(lane, sessions) -> None:
    """Cancelling siblings together keeps the oldest head's retry for a survivor."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    ids = await _jobs(sessions, 3)
    for job_id in ids:
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    head, sibling, survivor = sorted(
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
            .where(JobSubmission.job_id.in_([head.job_id, sibling.job_id]))
            .values(cancel_requested_at=sa.func.now())
        )
        await session.commit()
    lane.service._finish_cancellation = AsyncMock(return_value=None)
    lane.service._retire_live_if_terminal = lambda _job, _outcome: None
    await lane.service.cancel(sibling.job_id, "run-1")
    rows = {row.job_id: row for row in await _rows(sessions, ids)}
    assert rows[head.job_id].runner_image_retry_at == deadline
    assert rows[survivor.job_id].runner_image_retry_at is None
    assert rows[survivor.job_id].due_at is None
    await lane.service.cancel(head.job_id, "run-1")
    [after] = await _rows(sessions, [survivor.job_id])
    assert (after.runner_image_retry_at, after.due_at) == (deadline, deadline)


async def test_new_authorization_is_not_delayed_by_head_cancellation(
    lane, sessions
) -> None:
    """A policy or build authorization keeps its due time during a later handoff."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    ids = await _jobs(sessions, 2)
    for job_id in ids:
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    head, follower = sorted(
        await _rows(sessions, ids),
        key=lambda row: (row.runner_image_held_at, row.job_id),
    )
    async with sessions() as session:
        old_due = await session.scalar(sa.select(sa.func.clock_timestamp()))
        old_due += timedelta(seconds=60)
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == head.job_id)
            .values(
                runner_image_retry_at=old_due,
                due_at=old_due,
                cancel_requested_at=sa.func.now(),
            )
        )
        await session.commit()
    await lane.service._authorize_held_preparations([follower.job_id])
    [authorized] = await _rows(sessions, [follower.job_id])
    assert authorized.runner_image_retry_at is not None
    assert authorized.due_at == authorized.runner_image_retry_at
    assert authorized.due_at < old_due
    lane.service._finish_cancellation = AsyncMock(return_value=None)
    lane.service._retire_live_if_terminal = lambda _job, _outcome: None
    await lane.service.cancel(head.job_id, "run-1")
    [after] = await _rows(sessions, [follower.job_id])
    assert after.runner_image_retry_at == authorized.runner_image_retry_at
    assert after.due_at == authorized.due_at


async def test_cancelling_follower_preserves_current_head_deadlines(
    lane, sessions
) -> None:
    """Cancelling an unarmed follower leaves the head's retry and delivery unchanged."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    ids = await _jobs(sessions, 2)
    for job_id in ids:
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    head, follower = sorted(
        await _rows(sessions, ids),
        key=lambda row: (row.runner_image_held_at, row.job_id),
    )
    async with sessions() as session:
        deadline = await session.scalar(sa.select(sa.func.clock_timestamp()))
        deadline += timedelta(seconds=30)
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == head.job_id)
            .values(
                runner_image_retry_at=deadline, due_at=deadline + timedelta(seconds=15)
            )
        )
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == follower.job_id)
            .values(cancel_requested_at=sa.func.now())
        )
        await session.commit()
    lane.service._finish_cancellation = AsyncMock(return_value=None)
    lane.service._retire_live_if_terminal = lambda _job, _outcome: None
    await lane.service.cancel(follower.job_id, "run-1")
    [after] = await _rows(sessions, [head.job_id])
    assert after.runner_image_retry_at == deadline
    assert after.due_at == deadline + timedelta(seconds=15)


@pytest.mark.parametrize("changed", ["status", "digest", "deadline"])
async def test_orphan_handoff_rechecks_generation_after_group_lock_wait(
    lane, sessions, changed
) -> None:
    """An orphan observed before a lock wait cannot release a newer hold."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    ids = await _jobs(sessions, 2)
    for job_id in ids:
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    head, follower = sorted(
        await _rows(sessions, ids),
        key=lambda row: (row.runner_image_held_at, row.job_id),
    )
    waiting = asyncio.Event()

    def watch_group(_conn, _cursor, statement, _parameters, _context, _many):
        """Notice the orphan's attempt to acquire the already-held group lock."""
        if "pg_advisory_xact_lock" in statement:
            waiting.set()

    engine = sessions.kw["bind"].sync_engine
    async with sessions() as holder:
        await lane.service._lock_held_preparation_group(
            holder, _held_image_group_of(head)
        )
        sa.event.listen(engine, "before_cursor_execute", watch_group)
        task = asyncio.create_task(
            lane.service.release_orphaned_job(head.job_id, "run-1")
        )
        try:
            await asyncio.wait_for(waiting.wait(), timeout=10)
            # Digest remains fenced by the group check without the generation check.
            values = cast(
                dict[str, object],
                {
                    "status": {"status": RunStatus.RUNNING},
                    "digest": {
                        "runner_image_digest": "registry.test/ge/runner@sha256:"
                        + "c" * 64
                    },
                    "deadline": {
                        "due_at": sa.func.clock_timestamp() + timedelta(seconds=60)
                    },
                }[changed],
            )
            await holder.execute(
                sa.update(JobSubmission)
                .where(JobSubmission.job_id == head.job_id)
                .values(**values)
            )
            await holder.commit()
            assert await asyncio.wait_for(task, timeout=10) is False
        finally:
            sa.event.remove(engine, "before_cursor_execute", watch_group)
            if not task.done():
                task.cancel()
    rows = {row.job_id: row for row in await _rows(sessions, ids)}
    assert rows[head.job_id].workflow_run_id == "run-1"
    assert rows[follower.job_id].runner_image_retry_at is None
    assert rows[follower.job_id].due_at is None


async def test_live_head_departure_skips_older_cancelling_hold(lane, sessions) -> None:
    """An orphaned live head hands off its retry despite an older cancelling hold."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    ids = await _jobs(sessions, 3)
    for job_id in ids:
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    old, head, follower = sorted(
        await _rows(sessions, ids),
        key=lambda row: (row.runner_image_held_at, row.job_id),
    )
    async with sessions() as session:
        now = await session.scalar(sa.select(sa.func.clock_timestamp()))
        stale = now + timedelta(seconds=60)
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == old.job_id)
            .values(
                cancel_requested_at=sa.func.now(),
                runner_image_retry_at=stale,
                due_at=stale,
            )
        )
        await session.commit()
    await lane.service._authorize_held_preparations([head.job_id])
    [before] = await _rows(sessions, [head.job_id])
    assert before.runner_image_retry_at is not None
    assert before.due_at == before.runner_image_retry_at
    assert before.due_at < stale
    assert await lane.service.release_orphaned_job(head.job_id, "run-1") is True
    [after] = await _rows(sessions, [follower.job_id])
    assert after.runner_image_retry_at == before.runner_image_retry_at
    assert after.due_at == before.due_at


async def test_bulk_cancel_head_first_keeps_heads_retry(lane, sessions) -> None:
    """Processing the older cancelled sibling first cannot advance its handoff."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    ids = await _jobs(sessions, 3)
    for job_id in ids:
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    head, sibling, survivor = sorted(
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
            .where(JobSubmission.job_id.in_([head.job_id, sibling.job_id]))
            .values(cancel_requested_at=sa.func.now())
        )
        await session.commit()
    lane.service._finish_cancellation = AsyncMock(return_value=None)
    lane.service._retire_live_if_terminal = lambda _job, _outcome: None
    await lane.service.cancel(head.job_id, "run-1")
    [after_head] = await _rows(sessions, [survivor.job_id])
    assert (after_head.runner_image_retry_at, after_head.due_at) == (deadline, deadline)
    await lane.service.cancel(sibling.job_id, "run-1")
    [after_sibling] = await _rows(sessions, [survivor.job_id])
    assert (after_sibling.runner_image_retry_at, after_sibling.due_at) == (
        deadline,
        deadline,
    )


async def test_cancelled_authorized_follower_hands_off_before_old_head(
    lane, sessions
) -> None:
    """A newer authorization survives both cancellations and an older wake backoff."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    ids = await _jobs(sessions, 3)
    for job_id in ids:
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    old, authorized, survivor = sorted(
        await _rows(sessions, ids),
        key=lambda row: (row.runner_image_held_at, row.job_id),
    )
    async with sessions() as session:
        now = await session.scalar(sa.select(sa.func.clock_timestamp()))
        old_retry = now - timedelta(seconds=5)
        old_due = now + timedelta(seconds=25)
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == old.job_id)
            .values(
                cancel_requested_at=sa.func.now(),
                runner_image_retry_at=old_retry,
                due_at=old_due,
            )
        )
        await session.commit()
    await lane.service._authorize_held_preparations([authorized.job_id])
    [before] = await _rows(sessions, [authorized.job_id])
    assert before.runner_image_retry_at is not None
    assert before.due_at == before.runner_image_retry_at
    assert old_retry < before.runner_image_retry_at < old_due
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == authorized.job_id)
            .values(cancel_requested_at=sa.func.now())
        )
        await session.commit()
    lane.service._finish_cancellation = AsyncMock(return_value=None)
    lane.service._retire_live_if_terminal = lambda _job, _outcome: None
    await lane.service.cancel(authorized.job_id, "run-1")
    [first] = await _rows(sessions, [survivor.job_id])
    assert first.runner_image_retry_at == before.runner_image_retry_at
    assert first.due_at == before.due_at
    await lane.service.cancel(old.job_id, "run-1")
    [after] = await _rows(sessions, [survivor.job_id])
    assert after.runner_image_retry_at == old_retry
    assert after.due_at == before.due_at


async def test_pending_registration_keeps_departing_heads_due(lane, sessions) -> None:
    """An in-flight registration inherits a departing head's already-due retry."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    head, pending = await _jobs(sessions, 2)
    assert await lane.service.prepare_wait(head, "run-1") is True
    async with sessions() as session:
        now = await session.scalar(sa.select(sa.func.clock_timestamp()))
        old_due = now - timedelta(seconds=1)
        later = now + timedelta(seconds=30)
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == head)
            .values(
                runner_image_retry_at=old_due,
                due_at=old_due,
                cancel_requested_at=sa.func.now(),
            )
        )
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == pending)
            .values(
                runner_image_workflow_id=lane.identity,
                runner_image_held_at=None,
                runner_image_retry_at=later,
                look_at=sa.func.clock_timestamp(),
            )
        )
        await session.commit()
    lane.service._finish_cancellation = AsyncMock(return_value=None)
    lane.service._retire_live_if_terminal = lambda _job, _outcome: None
    await lane.service.cancel(head, "run-1")
    [departed] = await _rows(sessions, [head])
    await lane.service._held_preparation_token(
        pending, "run-1", _held_image_group_of(departed)
    )
    [after] = await _rows(sessions, [pending])
    assert after.runner_image_retry_at == old_due
    assert after.due_at == old_due


async def test_registered_follower_precedes_pending_registration(
    lane, sessions
) -> None:
    """A registered follower inherits before an in-flight registration."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    head, pending, follower = sorted(await _jobs(sessions, 3))
    assert await lane.service.prepare_wait(head, "run-1") is True
    assert await lane.service.prepare_wait(follower, "run-1") is True
    async with sessions() as session:
        now = await session.scalar(sa.select(sa.func.clock_timestamp()))
        old_due = now - timedelta(seconds=1)
        later = now + timedelta(seconds=30)
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == head)
            .values(
                runner_image_retry_at=old_due,
                due_at=old_due,
                cancel_requested_at=sa.func.now(),
            )
        )
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == pending)
            .values(
                runner_image_workflow_id=lane.identity,
                runner_image_held_at=None,
                runner_image_retry_at=later,
                due_at=None,
            )
        )
        await session.commit()
    lane.service._finish_cancellation = AsyncMock(return_value=None)
    lane.service._retire_live_if_terminal = lambda _job, _outcome: None
    await lane.service.cancel(head, "run-1")
    rows = {row.job_id: row for row in await _rows(sessions, [follower, pending])}
    assert rows[follower].runner_image_retry_at == old_due
    assert rows[pending].runner_image_retry_at == later
    assert rows[pending].due_at is None


@pytest.mark.parametrize("ineligible", ["cancelling", "ownerless"])
async def test_pending_handoff_excludes_ineligible_registration(
    lane, sessions, ineligible
) -> None:
    """A cancelled or ownerless in-flight registration is never a head."""
    [pending] = await _jobs(sessions, 1)
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == pending)
            .values(
                runner_image_workflow_id=lane.identity,
                runner_image_held_at=None,
                runner_image_retry_at=sa.func.clock_timestamp(),
                cancel_requested_at=sa.func.now()
                if ineligible == "cancelling"
                else None,
                workflow_run_id=None if ineligible == "ownerless" else "run-1",
            )
        )
        await session.commit()
    [row] = await _rows(sessions, [pending])
    async with sessions() as session:
        assert (
            await lane.service._held_group_head(session, _held_image_group_of(row))
            is None
        )
