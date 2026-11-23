"""Held runner-image retry deadlines and their ownership."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from sqlalchemy import event
from temporalio.service import RPCError, RPCStatusCode
from test_preparation_awaiter import DIGEST, _jobs, _rows, _SignalClient

from ge_api.db.tables import JobSubmission
from ge_core.config import TemporalSettings
from ge_worker.activities import JobActivities

pytest_plugins = ["test_preparation_awaiter"]


async def test_two_image_holds_arm_only_the_oldest_head(lane, sessions) -> None:
    """Two concurrent held rows share one database-clock deadline."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    ids = await _jobs(sessions, 2)
    inspect = lane.runner.inspect_runner_image
    arrived = 0
    both_inspecting = asyncio.Event()

    async def inspect_together(reference=None):
        """Keep both database sessions in their registry look together."""
        nonlocal arrived
        arrived += 1
        if arrived == 2:
            both_inspecting.set()
        await asyncio.wait_for(both_inspecting.wait(), timeout=10)
        return await inspect(reference)

    lane.runner.inspect_runner_image = inspect_together
    async with sessions() as session:
        before = await session.scalar(sa.select(sa.func.clock_timestamp()))
    assert await asyncio.wait_for(
        asyncio.gather(*(lane.service.prepare_wait(job_id, "run-1") for job_id in ids)),
        timeout=20,
    ) == [True, True]
    async with sessions() as session:
        after = await session.scalar(sa.select(sa.func.clock_timestamp()))
    rows = await _rows(sessions, ids)
    head = min(rows, key=lambda row: (row.runner_image_held_at, row.job_id))
    assert all(row.runner_image_held_at is not None for row in rows)
    assert head.due_at is not None
    assert (
        before + timedelta(seconds=30) <= head.due_at <= after + timedelta(seconds=30)
    )
    assert all(row.due_at is None for row in rows if row.job_id != head.job_id)


async def test_late_commit_cannot_displace_a_registered_head(lane, sessions) -> None:
    """A failed hold commits late but registers behind the already elected head."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    slow, fast = await _jobs(sessions, 2)
    async with sessions() as slow_session:
        await slow_session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == slow)
            .values(
                runner_image_workflow_id=lane.identity,
                runner_image_retry_at=sa.func.clock_timestamp() + timedelta(seconds=30),
            )
        )
        assert await lane.service.prepare_wait(fast, "run-1") is True
        [before] = await _rows(sessions, [fast])
        assert before.due_at is not None
        await slow_session.commit()
    await lane.service._held_preparation_token(slow, "run-1", lane.identity)
    rows = {row.job_id: row for row in await _rows(sessions, [slow, fast])}
    assert rows[fast].runner_image_held_at < rows[slow].runner_image_held_at
    assert rows[fast].due_at == before.due_at
    assert rows[slow].due_at is None and rows[slow].runner_image_retry_at is None


async def test_a_successful_head_releases_a_pending_registration(
    lane, sessions
) -> None:
    """A hold interrupted between its failure and registration joins the release."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    head, pending = await _jobs(sessions, 2)
    assert await lane.service.prepare_wait(head, "run-1") is True
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == head)
            .values(
                runner_image_retry_at=sa.func.now() - timedelta(seconds=1),
                due_at=sa.func.now() - timedelta(seconds=1),
            )
        )
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == pending)
            .values(
                runner_image_workflow_id=lane.identity,
                runner_image_held_at=None,
                runner_image_retry_at=sa.func.now() + timedelta(seconds=30),
                look_at=None,
            )
        )
        await session.commit()
    lane.runner.reasons = []
    assert await lane.service.prepare_wait(head, "run-1") is False
    rows = {row.job_id: row for row in await _rows(sessions, [head, pending])}
    assert rows[head].due_at is None
    assert rows[pending].runner_image_held_at is None
    assert rows[pending].runner_image_retry_at is None
    assert rows[pending].look_at is not None


async def test_release_takes_group_lock_before_locking_rows(lane, sessions) -> None:
    """A release locks the group before touching the head and follower rows."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    head, follower = await _jobs(sessions, 2)
    for job_id in (head, follower):
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == head)
            .values(runner_image_retry_at=sa.func.now() - timedelta(seconds=1))
        )
        await session.commit()
    release = lane.service._release_held_group

    async def check_lock(session, job_id, group):
        """Check the backend that will update followers holds the group lock."""
        held = await session.scalar(
            sa.text(
                "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE pid = pg_backend_pid() "
                "AND locktype = 'advisory' AND granted)"
            )
        )
        assert held
        return await release(session, job_id, group)

    lane.service._release_held_group = check_lock
    lane.runner.reasons = []
    assert await lane.service.prepare_wait(head, "run-1") is False


async def test_release_waits_for_group_without_holding_head_row(lane, sessions) -> None:
    """A group holder can lock the head while its successful release waits."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    [head] = await _jobs(sessions, 1)
    assert await lane.service.prepare_wait(head, "run-1") is True
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == head)
            .values(runner_image_retry_at=sa.func.now() - timedelta(seconds=1))
        )
        await session.commit()
    entered = asyncio.Event()
    proceed = asyncio.Event()
    waiting_for_group = asyncio.Event()
    inspect = lane.runner.inspect_runner_image

    async def paused_inspection(reference=None):
        """Pause after the first group lock has been released."""
        entered.set()
        await proceed.wait()
        return await inspect(reference)

    def watch_group(_conn, _cursor, statement, _parameters, _context, _many):
        """Observe the release's group-lock attempt after inspection starts."""
        if proceed.is_set() and "pg_advisory_xact_lock" in statement:
            waiting_for_group.set()

    lane.runner.reasons = []
    lane.runner.inspect_runner_image = paused_inspection
    engine = sessions.kw["bind"].sync_engine
    event.listen(engine, "before_cursor_execute", watch_group)
    task = asyncio.create_task(lane.service.prepare_wait(head, "run-1"))
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        async with sessions() as holder:
            await lane.service._lock_held_preparation_group(holder, lane.identity)
            proceed.set()
            await asyncio.wait_for(waiting_for_group.wait(), timeout=10)
            locked = await holder.scalar(
                sa.select(JobSubmission.job_id)
                .where(JobSubmission.job_id == head)
                .with_for_update(nowait=True)
            )
            assert locked == head
            await holder.commit()
        assert await asyncio.wait_for(task, timeout=10) is False
    finally:
        event.remove(engine, "before_cursor_execute", watch_group)
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_repeated_prepare_during_release_still_wakes_followers(
    lane, sessions
) -> None:
    """A second look cannot clear the head before its group is released."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    head, follower = await _jobs(sessions, 2)
    for job_id in (head, follower):
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == head)
            .values(runner_image_retry_at=sa.func.now() - timedelta(seconds=1))
        )
        await session.commit()
    inspected = asyncio.Event()
    releasing = asyncio.Event()
    proceed = asyncio.Event()
    inspect = lane.runner.inspect_runner_image
    lock = lane.service._lock_held_preparation_group
    first = None

    async def mark_inspected(reference=None):
        """Mark the successful probe before the release takes its group lock."""
        result = await inspect(reference)
        inspected.set()
        return result

    async def pause_release(session, group):
        """Hold only the first look between its probe commit and group lock."""
        if asyncio.current_task() is first and inspected.is_set():
            releasing.set()
            await proceed.wait()
        await lock(session, group)

    lane.runner.reasons = []
    lane.runner.inspect_runner_image = mark_inspected
    lane.service._lock_held_preparation_group = pause_release
    first = asyncio.create_task(lane.service.prepare_wait(head, "run-1"))
    try:
        await asyncio.wait_for(releasing.wait(), timeout=10)
        assert await lane.service.prepare_wait(head, "run-1") is False
        proceed.set()
        assert await asyncio.wait_for(first, timeout=10) is False
    finally:
        if not first.done():
            first.cancel()
            await asyncio.gather(first, return_exceptions=True)
    [row] = await _rows(sessions, [follower])
    assert row.runner_image_held_at is None
    assert row.look_at is not None


async def test_an_early_follower_wake_does_not_probe(lane, sessions) -> None:
    """An unrelated wake cannot make a held follower retry the registry."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    ids = await _jobs(sessions, 2)
    for job_id in ids:
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    rows = await _rows(sessions, ids)
    head = min(rows, key=lambda row: (row.runner_image_held_at, row.job_id))
    follower = next(row for row in rows if row.job_id != head.job_id)
    attempts = len(lane.runner.inspections)

    assert await lane.service.prepare_wait(follower.job_id, "run-1") is True
    assert len(lane.runner.inspections) == attempts


async def test_compatibility_sweep_does_not_wake_a_head_early(lane, sessions) -> None:
    """The old 30-second row does not bypass a new head's deadline."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    [job_id] = await _jobs(sessions, 1)
    assert await lane.service.prepare_wait(job_id, "run-1") is True
    lane.service._settings = SimpleNamespace(activity_heartbeat_seconds=120.0)
    client = _SignalClient()
    activities = JobActivities(
        lane.service,
        client,
        TemporalSettings(),
        host_queue=None,  # type: ignore[arg-type]
    )
    assert await activities.retry_held_preparation() == 0
    assert client.woken == []
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == job_id)
            .values(
                runner_image_retry_at=sa.func.now() - timedelta(seconds=1),
                due_at=sa.func.now() - timedelta(seconds=1),
            )
        )
        await session.commit()
    assert await activities.retry_held_preparation() == 1
    assert len(client.woken) == 1


async def test_startup_arms_old_and_pending_holds_once(lane, sessions) -> None:
    """Startup repairs old holds and interrupted registrations without a probe."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    ids = await _jobs(sessions, 2)
    for job_id in ids:
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    async with sessions() as session:
        future = await session.scalar(sa.select(sa.func.clock_timestamp()))
        future += timedelta(seconds=30)
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id.in_(ids))
            .values(runner_image_retry_at=None, due_at=None)
        )
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == ids[1])
            .values(runner_image_held_at=None, runner_image_retry_at=future)
        )
        await session.commit()
    attempts = len(lane.runner.inspections)
    await lane.service.recover_held_preparations()
    rows = await _rows(sessions, ids)
    head = min(rows, key=lambda row: (row.runner_image_held_at, row.job_id))
    assert head.runner_image_retry_at is not None and head.due_at is not None
    assert all(row.runner_image_held_at is not None for row in rows)
    assert all(row.due_at is None for row in rows if row.job_id != head.job_id)
    original = (head.runner_image_retry_at, head.due_at)
    await lane.service.recover_held_preparations()
    rows = {row.job_id: row for row in await _rows(sessions, ids)}
    assert (
        rows[head.job_id].runner_image_retry_at,
        rows[head.job_id].due_at,
    ) == original
    assert len(lane.runner.inspections) == attempts


async def test_hold_commit_wakes_a_registration_interrupted_by_worker_loss(
    lane, sessions
) -> None:
    """The hold's committed look recovers a worker lost before group registration."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    [job_id] = await _jobs(sessions, 1)
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == job_id)
            .values(look_at=None)
        )
        await session.commit()
    register = lane.service._held_preparation_token
    lane.service._held_preparation_token = AsyncMock(side_effect=RuntimeError("lost"))
    with pytest.raises(RuntimeError, match="lost"):
        await lane.service.prepare_wait(job_id, "run-1")
    lane.service._held_preparation_token = register
    [interrupted] = await _rows(sessions, [job_id])
    assert interrupted.runner_image_held_at is None
    assert interrupted.runner_image_retry_at is not None
    assert interrupted.look_at is not None
    lane.service._settings = SimpleNamespace(activity_heartbeat_seconds=120.0)
    client = _SignalClient()
    activities = JobActivities(
        lane.service, client, TemporalSettings(), host_queue=None
    )
    await activities.wake_due()
    assert client.woken == [f"job-{job_id}"]
    attempts = len(lane.runner.inspections)
    assert await lane.service.prepare_wait(job_id, "run-1") is True
    [recovered] = await _rows(sessions, [job_id])
    assert recovered.runner_image_held_at is not None
    assert recovered.due_at == recovered.runner_image_retry_at
    assert len(lane.runner.inspections) == attempts


async def test_compatibility_sweep_recovers_a_departed_heads_follower(
    lane, sessions
) -> None:
    """Until handoffs ship, the old sweep gives an unarmed successor its wake."""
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
            .values(workflow_run_id=None)
        )
        await session.commit()
    lane.service._settings = SimpleNamespace(activity_heartbeat_seconds=120.0)
    client = _SignalClient()
    activities = JobActivities(
        lane.service,
        client,
        TemporalSettings(),
        host_queue=None,  # type: ignore[arg-type]
    )
    assert await activities.retry_held_preparation() == 1
    assert client.woken == [f"job-{follower.job_id}"]


async def test_a_policy_change_authorizes_the_held_head_now(lane, sessions) -> None:
    """A changed selected policy does not wait for the head's old deadline."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    [job_id] = await _jobs(sessions, 1)
    assert await lane.service.prepare_wait(job_id, "run-1") is True
    lane.service._control_lease = SimpleNamespace(
        publish_runner_policy=AsyncMock(return_value=True)
    )
    await lane.service.publish_runner_policy()
    async with sessions() as session:
        now = await session.scalar(sa.select(sa.func.clock_timestamp()))
    [row] = await _rows(sessions, [job_id])
    assert row.runner_image_retry_at is not None and row.runner_image_retry_at <= now
    lane.runner.reasons = []
    assert await lane.service.prepare_wait(job_id, "run-1") is False


async def test_a_settled_build_authorizes_the_held_head_now(lane, sessions) -> None:
    """A build verdict immediately authorizes a head previously held on the registry."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    [job_id] = await _jobs(sessions, 1)
    assert await lane.service.prepare_wait(job_id, "run-1") is True
    lane.runner.reasons = ["runner_image_behind_contract: old"]
    await lane.service.prepare_runner_images()
    lane.runner.reasons = []
    assert job_id in await lane.service.settle_preparation(
        lane.request.workflow_id, "ready", DIGEST
    )
    async with sessions() as session:
        now = await session.scalar(sa.select(sa.func.clock_timestamp()))
    [row] = await _rows(sessions, [job_id])
    assert row.runner_image_retry_at is not None and row.runner_image_retry_at <= now
    assert await lane.service.prepare_wait(job_id, "run-1") is False


async def test_failed_held_wake_is_rearmed_in_the_future(lane, sessions) -> None:
    """A transport error keeps the head's wake on a future retry deadline."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    [job_id] = await _jobs(sessions, 1)
    assert await lane.service.prepare_wait(job_id, "run-1") is True
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == job_id)
            .values(look_at=None, due_at=sa.func.now() - timedelta(seconds=1))
        )
        await session.commit()
    unavailable = RPCError("offline", RPCStatusCode.UNAVAILABLE, b"")
    handle = SimpleNamespace(signal=AsyncMock(side_effect=unavailable))
    client = SimpleNamespace(get_workflow_handle=lambda _id: handle)
    lane.service._settings = SimpleNamespace(activity_heartbeat_seconds=120.0)
    activities = JobActivities(
        lane.service,
        client,
        TemporalSettings(),
        host_queue=None,  # type: ignore[arg-type]
    )

    wait = await activities.wake_due()
    assert wait is not None and wait > 0
    async with sessions() as session:
        now = await session.scalar(sa.select(sa.func.clock_timestamp()))
    [row] = await _rows(sessions, [job_id])
    assert row.due_at is not None and row.due_at > now


async def test_delivered_deadline_authorizes_one_probe(lane, sessions) -> None:
    """Acknowledging the due wake keeps its probe authorization for the job."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    [job_id] = await _jobs(sessions, 1)
    assert await lane.service.prepare_wait(job_id, "run-1") is True
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == job_id)
            .values(
                runner_image_retry_at=sa.func.now() - timedelta(seconds=1),
                due_at=sa.func.now() - timedelta(seconds=1),
            )
        )
        await session.commit()
    lane.service._settings = SimpleNamespace(activity_heartbeat_seconds=120.0)
    client = _SignalClient()
    activities = JobActivities(
        lane.service,
        client,
        TemporalSettings(),
        host_queue=None,  # type: ignore[arg-type]
    )
    attempts = len(lane.runner.inspections)
    await activities.wake_due()
    [delivered] = await _rows(sessions, [job_id])
    assert delivered.due_at is None and delivered.runner_image_retry_at is not None
    assert await lane.service.prepare_wait(job_id, "run-1") is True
    assert len(lane.runner.inspections) == attempts + 1
    [retried] = await _rows(sessions, [job_id])
    assert (
        retried.due_at is not None and retried.runner_image_retry_at == retried.due_at
    )


async def test_early_head_check_restores_an_uncleared_future_authorization(
    lane, sessions
) -> None:
    """A future retry with no due time is restored before the head returns early."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    [job_id] = await _jobs(sessions, 1)
    assert await lane.service.prepare_wait(job_id, "run-1") is True
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == job_id)
            .values(due_at=None, look_at=None)
        )
        await session.commit()
    attempts = len(lane.runner.inspections)
    assert await lane.service.prepare_wait(job_id, "run-1") is True
    [row] = await _rows(sessions, [job_id])
    assert row.runner_image_retry_at is not None
    assert row.due_at == row.runner_image_retry_at
    assert len(lane.runner.inspections) == attempts


async def test_delivered_wake_rearms_even_for_legacy_prepare(lane, sessions) -> None:
    """The old prepare activity restores the deadline after dispatcher delivery."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    [job_id] = await _jobs(sessions, 1)
    assert await lane.service.prepare_wait(job_id, "run-1") is True
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == job_id)
            .values(
                look_at=None,
                due_at=sa.func.now() - timedelta(seconds=1),
                runner_image_retry_at=sa.func.now() - timedelta(seconds=1),
            )
        )
        await session.commit()
    lane.service._settings = SimpleNamespace(activity_heartbeat_seconds=120.0)
    client = _SignalClient()
    activities = JobActivities(
        lane.service, client, TemporalSettings(), host_queue=None
    )
    await activities.wake_due()
    [delivered] = await _rows(sessions, [job_id])
    assert delivered.look_at is None and delivered.due_at is None
    assert client.woken == [f"job-{job_id}"]
    assert await lane.service.prepare(job_id, "run-1") == 10
    [retried] = await _rows(sessions, [job_id])
    assert retried.runner_image_retry_at is not None
    assert retried.due_at == retried.runner_image_retry_at


async def test_interrupted_head_rehold_preserves_a_new_look(lane, sessions) -> None:
    """A lost worker after re-hold leaves a dispatcher wake before registration."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    [job_id] = await _jobs(sessions, 1)
    assert await lane.service.prepare_wait(job_id, "run-1") is True
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == job_id)
            .values(
                look_at=None,
                due_at=sa.func.now() - timedelta(seconds=1),
                runner_image_retry_at=sa.func.now() - timedelta(seconds=1),
            )
        )
        await session.commit()
    lane.service._settings = SimpleNamespace(activity_heartbeat_seconds=120.0)
    client = _SignalClient()
    activities = JobActivities(
        lane.service, client, TemporalSettings(), host_queue=None
    )
    await activities.wake_due()
    [delivered] = await _rows(sessions, [job_id])
    assert delivered.due_at is None and delivered.look_at is None
    register = lane.service._held_preparation_token
    calls = 0

    async def lose_after_commit(*args, **kwargs):
        """Let the preflight succeed, then lose the post-commit registration."""
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("lost")
        return await register(*args, **kwargs)

    lane.service._held_preparation_token = lose_after_commit
    with pytest.raises(RuntimeError, match="lost"):
        await lane.service.prepare_wait(job_id, "run-1")
    lane.service._held_preparation_token = register
    [interrupted] = await _rows(sessions, [job_id])
    assert interrupted.runner_image_retry_at is not None
    assert interrupted.due_at is None and interrupted.look_at is not None
    client.woken.clear()
    await activities.wake_due()
    assert client.woken == [f"job-{job_id}"]
    assert await lane.service.prepare_wait(job_id, "run-1") is True
    [recovered] = await _rows(sessions, [job_id])
    assert recovered.due_at == recovered.runner_image_retry_at


async def test_relock_miss_after_delivery_does_not_strand_replacement(
    lane, sessions
) -> None:
    """A replacement bind clears the old retry before the old look can re-lock."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    [job_id] = await _jobs(sessions, 1)
    assert await lane.service.prepare_wait(job_id, "run-1") is True
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == job_id)
            .values(
                look_at=None,
                due_at=sa.func.now() - timedelta(seconds=1),
                runner_image_retry_at=sa.func.now() - timedelta(seconds=1),
            )
        )
        await session.commit()
    lane.service._settings = SimpleNamespace(activity_heartbeat_seconds=120.0)
    client = _SignalClient()
    activities = JobActivities(
        lane.service, client, TemporalSettings(), host_queue=None
    )
    await activities.wake_due()
    [delivered] = await _rows(sessions, [job_id])
    assert delivered.due_at is None and delivered.look_at is None
    take_token = lane.service._held_preparation_token

    async def replace_after_check(*args, **kwargs):
        """Release the old owner and bind the new one after the token check."""
        token = await take_token(*args, **kwargs)
        async with sessions() as session:
            await session.execute(
                sa.update(JobSubmission)
                .where(JobSubmission.job_id == job_id)
                .values(workflow_run_id=None)
            )
            await session.commit()
        assert await lane.service.bind(job_id, "run-2") is True
        return token

    lane.service._held_preparation_token = replace_after_check
    attempts = len(lane.runner.inspections)
    assert await lane.service.prepare_wait(job_id, "run-1") is True
    [replacement] = await _rows(sessions, [job_id])
    assert replacement.workflow_run_id == "run-2"
    assert replacement.runner_image_held_at is None
    assert replacement.runner_image_retry_at is None and replacement.due_at is None
    assert len(lane.runner.inspections) == attempts


async def test_old_sweep_and_deadline_consume_only_one_probe(lane, sessions) -> None:
    """Concurrent old and new wakes authorize only one inspection of a head."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    [job_id] = await _jobs(sessions, 1)
    assert await lane.service.prepare_wait(job_id, "run-1") is True
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == job_id)
            .values(
                runner_image_retry_at=sa.func.now() - timedelta(seconds=1),
                due_at=sa.func.now() - timedelta(seconds=1),
            )
        )
        await session.commit()
    lane.service._settings = SimpleNamespace(activity_heartbeat_seconds=120.0)
    client = _SignalClient()
    activities = JobActivities(
        lane.service, client, TemporalSettings(), host_queue=None
    )
    attempts = len(lane.runner.inspections)
    await asyncio.gather(activities.wake_due(), activities.retry_held_preparation())
    assert client.woken
    take_token = lane.service._held_preparation_token
    checked = 0
    both_checked = asyncio.Event()

    async def check_together(*args, **kwargs):
        """Let both looks obtain the same authorization before either probes."""
        nonlocal checked
        token = await take_token(*args, **kwargs)
        checked += 1
        if checked == 2:
            both_checked.set()
        await asyncio.wait_for(both_checked.wait(), timeout=10)
        return token

    lane.service._held_preparation_token = check_together
    assert await asyncio.gather(
        lane.service.prepare_wait(job_id, "run-1"),
        lane.service.prepare_wait(job_id, "run-1"),
    ) == [True, True]
    assert len(lane.runner.inspections) == attempts + 1
    [row] = await _rows(sessions, [job_id])
    assert (
        row.runner_image_retry_at is not None
        and row.due_at == row.runner_image_retry_at
    )


async def test_deadline_and_release_wakes_are_logged(lane, sessions, caplog) -> None:
    """The release gate can identify delivered deadline and follower wakes."""
    import logging

    caplog.set_level(logging.INFO, logger="ge_worker.activities")
    caplog.set_level(logging.INFO, logger="ge_worker.service")
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    head, follower = await _jobs(sessions, 2)
    for job_id in (head, follower):
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == head)
            .values(
                runner_image_retry_at=sa.func.now() - timedelta(seconds=1),
                due_at=sa.func.now() - timedelta(seconds=1),
                look_at=None,
            )
        )
        await session.commit()
    lane.service._settings = SimpleNamespace(activity_heartbeat_seconds=120.0)
    client = _SignalClient()
    activities = JobActivities(
        lane.service, client, TemporalSettings(), host_queue=None
    )
    await activities.wake_due()
    assert f"held runner image wake delivered job-{head}" in caplog.text
    caplog.clear()
    lane.runner.reasons = []
    assert await lane.service.prepare_wait(head, "run-1") is False
    assert f"held runner image group released head={head} followers=1" in caplog.text
    await activities.wake([follower])
    assert f"runner image wake delivered job-{follower}" in caplog.text


async def test_legacy_prepare_cannot_probe_a_failed_head_early(lane, sessions) -> None:
    """Old activity calls consume the same failure deadline as the new path."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    [job_id] = await _jobs(sessions, 1)
    assert await lane.service.prepare_wait(job_id, "run-1") is True
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == job_id)
            .values(
                runner_image_retry_at=sa.func.now() - timedelta(seconds=1),
                due_at=sa.func.now() - timedelta(seconds=1),
            )
        )
        await session.commit()
    attempts = len(lane.runner.inspections)
    assert await lane.service.prepare(job_id, "run-1") == 10
    assert len(lane.runner.inspections) == attempts + 1
    async with sessions() as session:
        now = await session.scalar(sa.select(sa.func.clock_timestamp()))
    [row] = await _rows(sessions, [job_id])
    assert row.runner_image_retry_at is not None and row.runner_image_retry_at > now
    assert await lane.service.prepare(job_id, "run-1") == 10
    assert len(lane.runner.inspections) == attempts + 1


async def test_replaced_owner_cannot_use_an_old_probe_token(lane, sessions) -> None:
    """A replacement between the head check and row relock gets no stale probe."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    [job_id] = await _jobs(sessions, 1)
    assert await lane.service.prepare_wait(job_id, "run-1") is True
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == job_id)
            .values(
                runner_image_retry_at=sa.func.now() - timedelta(seconds=1),
                due_at=sa.func.now() - timedelta(seconds=1),
            )
        )
        await session.commit()
    take_token = lane.service._held_preparation_token

    async def replace_after_check(*args, **kwargs):
        """Let the real check finish, then bind a replacement before relock."""
        token = await take_token(*args, **kwargs)
        async with sessions() as session:
            await session.execute(
                sa.update(JobSubmission)
                .where(JobSubmission.job_id == job_id)
                .values(workflow_run_id="run-2")
            )
            await session.commit()
        return token

    lane.service._held_preparation_token = replace_after_check
    attempts = len(lane.runner.inspections)
    assert await lane.service.prepare_wait(job_id, "run-1") is True
    assert len(lane.runner.inspections) == attempts
    [row] = await _rows(sessions, [job_id])
    assert row.workflow_run_id == "run-2"


async def test_a_replacement_bind_does_not_inherit_a_stale_retry(
    lane, sessions
) -> None:
    """A newly bound workflow cannot inherit a dead chain's probe authority."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    [job_id] = await _jobs(sessions, 1)
    assert await lane.service.prepare_wait(job_id, "run-1") is True
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == job_id)
            .values(workflow_run_id=None)
        )
        await session.commit()
    assert await lane.service.bind(job_id, "run-2") is True
    [row] = await _rows(sessions, [job_id])
    assert row.workflow_run_id == "run-2"
    assert row.runner_image_held_at is None
    assert row.runner_image_retry_at is None and row.due_at is None


async def test_stale_missing_wake_does_not_clear_a_replacement(lane, sessions) -> None:
    """A NOT_FOUND for an old owner cannot acknowledge its replacement's due time."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    [job_id] = await _jobs(sessions, 1)
    assert await lane.service.prepare_wait(job_id, "run-1") is True
    async with sessions() as session:
        due = await session.scalar(sa.select(sa.func.clock_timestamp()))
        due -= timedelta(seconds=1)
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == job_id)
            .values(look_at=None, due_at=due)
        )
        await session.commit()

    async def replace_owner(_signal: str) -> None:
        """Make the observed run stale before Temporal returns NOT_FOUND."""
        async with sessions() as session:
            await session.execute(
                sa.update(JobSubmission)
                .where(JobSubmission.job_id == job_id)
                .values(workflow_run_id="run-2")
            )
            await session.commit()
        raise RPCError("old run missing", RPCStatusCode.NOT_FOUND, b"")

    handle = SimpleNamespace(signal=replace_owner)
    client = SimpleNamespace(get_workflow_handle=lambda _id: handle)
    lane.service._settings = SimpleNamespace(activity_heartbeat_seconds=120.0)
    activities = JobActivities(
        lane.service,
        client,
        TemporalSettings(),
        host_queue=None,  # type: ignore[arg-type]
    )
    await activities.wake_due()
    [row] = await _rows(sessions, [job_id])
    assert row.workflow_run_id == "run-2"
    assert row.due_at == due


async def test_fifty_ready_preparations_take_no_group_lock(lane, sessions) -> None:
    """Fifty ready jobs prepare together without a held-group lock or deadline."""
    lane.runner.reasons = []
    await lane.service.prepare_runner_images()
    ids = await _jobs(sessions, 50)
    statements: list[str] = []
    select_policy = lane.service._selected_runner_policy
    arrived = 0
    all_preparing = asyncio.Event()

    async def select_together(*args, **kwargs):
        """Hold each ready job until all fifty have entered preparation."""
        nonlocal arrived
        arrived += 1
        if arrived == 50:
            all_preparing.set()
        await asyncio.wait_for(all_preparing.wait(), timeout=30)
        return await select_policy(*args, **kwargs)

    lane.service._selected_runner_policy = select_together

    def record(_conn, _cursor, statement, _parameters, _context, _many) -> None:
        """Capture the SQL issued while all fifty jobs prepare."""
        statements.append(statement)

    engine = sessions.kw["bind"].sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        results = await asyncio.wait_for(
            asyncio.gather(
                *(lane.service.prepare_wait(job_id, "run-1") for job_id in ids)
            ),
            timeout=40,
        )
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert results == [False] * 50
    rows = await _rows(sessions, ids)
    assert all(row.due_at is None and row.runner_image_held_at is None for row in rows)
    assert not any("pg_advisory" in statement.lower() for statement in statements)
