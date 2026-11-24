"""Durable recovery when a held image head leaves before its successor is armed."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from temporalio import activity
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker
from test_job_workflow import FakeDispatch
from test_preparation_awaiter import DIGEST, _jobs, _rows, _SignalClient

from ge_api.db.tables import HeldImageHandoffAsk, JobSubmission
from ge_core.config import TemporalSettings
from ge_core.ports.runner import RunStatus
from ge_worker.activities import JobActivities
from ge_worker.runner_policy import preparation_identity
from ge_worker.schedules import housekeeping
from ge_worker.service import _held_image_group_of
from ge_worker.settings import WorkerSettings
from ge_worker.workflows.dispatcher import JobDispatcherWorkflow
from ge_worker.workflows.payloads import DispatcherInput

pytest_plugins = ["test_preparation_awaiter"]


@pytest.mark.parametrize("adoption", ["prepare", "ready_verdict"])
async def test_interrupted_ready_pin_recovers_its_old_followers(
    lane, sessions, monkeypatch, adoption
) -> None:
    """An interrupted pin releases the old group without restarting the worker."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    ids = await _jobs(sessions, 2)
    for job_id in ids:
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    head, follower = sorted(
        await _rows(sessions, ids),
        key=lambda row: (row.runner_image_held_at, row.job_id),
    )
    lane.service._settings = SimpleNamespace(activity_heartbeat_seconds=120.0)
    client = _SignalClient()
    activities = JobActivities(
        lane.service, client, TemporalSettings(), host_queue=None
    )
    await activities.wake_due()
    client.woken.clear()
    old_group = _held_image_group_of(head)
    await lane.service._authorize_held_preparations([head.job_id])
    lane.runner.reasons = []
    if adoption == "ready_verdict":
        async with sessions.begin() as session:
            await lane.service._start_shared_runner_image(
                session,
                lane.request,
                environment="gcpbatch",
                exemplar=head.job_id,
                inspection=([], DIGEST),
            )

    release = lane.service._release_held_group
    monkeypatch.setattr(
        lane.service, "_release_held_group", AsyncMock(side_effect=RuntimeError("lost"))
    )
    with pytest.raises(RuntimeError, match="lost"):
        if adoption == "prepare":
            await lane.service.prepare_wait(head.job_id, "run-1")
        else:
            await lane.service._consume_ready_held_verdict(
                head.job_id, "run-1", old_group
            )
    monkeypatch.setattr(lane.service, "_release_held_group", release)
    rows = {row.job_id: row for row in await _rows(sessions, ids)}
    assert rows[head.job_id].runner_image_digest == DIGEST
    assert _held_image_group_of(rows[head.job_id]) != old_group
    assert rows[follower.job_id].runner_image_held_at is not None
    assert rows[follower.job_id].runner_image_retry_at is None
    assert rows[follower.job_id].due_at is None
    assert rows[follower.job_id].look_at is None

    assert await lane.service.prepare_wait(head.job_id, "run-1") is False
    if "retry_held_preparation" in {
        row.method for row in housekeeping(WorkerSettings())
    }:
        await activities.retry_held_preparation()
    await activities.drain_held_image_handoffs()
    await activities.wake_due()
    assert f"job-{follower.job_id}" in client.woken


@pytest.mark.parametrize(
    ("drain_before_release", "release_fails"),
    [(True, False), (False, False), (True, True)],
)
async def test_ready_pin_handoff_is_harmless_around_release(
    lane, sessions, monkeypatch, drain_before_release, release_fails
) -> None:
    """A pin's ask does not repeat a probe or rearm an already released group."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    ids = await _jobs(sessions, 2)
    for job_id in ids:
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    head, follower = sorted(
        await _rows(sessions, ids),
        key=lambda row: (row.runner_image_held_at, row.job_id),
    )
    lane.service._settings = SimpleNamespace(activity_heartbeat_seconds=120.0)
    client = _SignalClient()
    activities = JobActivities(
        lane.service, client, TemporalSettings(), host_queue=None
    )
    await activities.wake_due()
    client.woken.clear()
    await lane.service._authorize_held_preparations([head.job_id])
    lane.runner.reasons = []

    entered, proceed = asyncio.Event(), asyncio.Event()
    group_lock = lane.service._lock_held_preparation_group
    head_task = None
    calls = 0

    async def pause_after_pin(session, group, **kwargs):
        """Pause the head between its pin commit and its old-group lock."""
        nonlocal calls
        if asyncio.current_task() is head_task:
            calls += 1
            if calls == 2:
                entered.set()
                await proceed.wait()
        return await group_lock(session, group, **kwargs)

    monkeypatch.setattr(lane.service, "_lock_held_preparation_group", pause_after_pin)
    head_task = asyncio.create_task(lane.service.prepare_wait(head.job_id, "run-1"))
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        [pinned] = await _rows(sessions, [head.job_id])
        assert pinned.runner_image_digest == DIGEST
        probes = len(lane.runner.inspections)
        if not drain_before_release:
            proceed.set()
            assert await asyncio.wait_for(head_task, timeout=10) is False
            [released] = await _rows(sessions, [follower.job_id])
            assert released.runner_image_held_at is None
            assert released.runner_image_retry_at is None
        assert await lane.service.drain_held_image_handoffs() == 1
        if release_fails:
            [armed] = await _rows(sessions, [follower.job_id])
            assert armed.runner_image_retry_at is not None
            assert armed.due_at == armed.runner_image_retry_at
            monkeypatch.setattr(
                lane.service,
                "_release_held_group",
                AsyncMock(side_effect=RuntimeError("release failed")),
            )
            proceed.set()
            with pytest.raises(RuntimeError, match="release failed"):
                await asyncio.wait_for(head_task, timeout=10)
            [after_failure] = await _rows(sessions, [follower.job_id])
            assert after_failure.runner_image_retry_at == armed.runner_image_retry_at
            assert after_failure.due_at == armed.due_at
            await activities.wake_due()
            assert f"job-{follower.job_id}" in client.woken
            assert len(lane.runner.inspections) == probes
            return
        if not drain_before_release:
            [after_drain] = await _rows(sessions, [follower.job_id])
            assert after_drain.runner_image_held_at is None
            assert after_drain.runner_image_retry_at is None
        await activities.wake_due()
        assert f"job-{follower.job_id}" in client.woken
        assert await lane.service.prepare_wait(follower.job_id, "run-1") is False
        assert len(lane.runner.inspections) == probes
    finally:
        proceed.set()
        if not head_task.done():
            await asyncio.wait_for(head_task, timeout=10)
    assert await head_task is False
    await lane.service.drain_held_image_handoffs()
    [released] = await _rows(sessions, [follower.job_id])
    assert released.runner_image_held_at is None
    assert released.runner_image_retry_at is None
    assert len(lane.runner.inspections) == probes


async def test_dispatcher_recovers_handoff_after_departure_commit(
    lane, sessions, monkeypatch
) -> None:
    """A committed departure survives a crash before its successor is armed."""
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
    monkeypatch.setattr(
        lane.service, "_arm_held_group", AsyncMock(side_effect=RuntimeError("stopped"))
    )
    with pytest.raises(RuntimeError, match="stopped"):
        await lane.service.prepare_wait(head.job_id, "run-1")
    monkeypatch.setattr(lane.service, "_arm_held_group", arm)
    rows = {row.job_id: row for row in await _rows(sessions, ids)}
    assert rows[head.job_id].status is RunStatus.FAILED
    assert rows[follower.job_id].runner_image_retry_at is None

    lane.service._settings = SimpleNamespace(activity_heartbeat_seconds=120.0)
    client = _SignalClient()
    activities = JobActivities(
        lane.service, client, TemporalSettings(), host_queue=None
    )
    fake = FakeDispatch()
    completed = asyncio.Event()

    @activity.defn(name="dispatch_held_image_handoffs")
    async def drain_handoffs() -> None:
        """Run the real handoff drain in the dispatcher pass."""
        await activities.drain_held_image_handoffs()

    @activity.defn(name="dispatch_wake_due")
    async def wake_due() -> float | None:
        """Deliver the pass's due rows and report that it completed."""
        result = await activities.wake_due()
        completed.set()
        return result

    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"handoff-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[JobDispatcherWorkflow],
            activities=[
                fake.start_workflows,
                fake.admit,
                fake.plugin_runs,
                fake.task_qa,
                fake.start_awaiters,
                drain_handoffs,
                wake_due,
            ],
        ):
            handle = await env.client.start_workflow(
                JobDispatcherWorkflow.run,
                DispatcherInput(pass_seconds=30),
                id=f"job-dispatcher-{uuid4()}",
                task_queue=queue,
            )
            try:
                await asyncio.wait_for(completed.wait(), timeout=60)
            finally:
                await handle.terminate()
    [recovered] = await _rows(sessions, [follower.job_id])
    assert recovered.runner_image_retry_at is not None
    assert f"job-{follower.job_id}" in client.woken
    probes = len(lane.runner.inspections)
    assert await lane.service.prepare_wait(follower.job_id, "run-1") is True
    assert len(lane.runner.inspections) == probes + 1


async def test_drain_arms_only_unarmed_head_and_keeps_other_deployments(
    lane, sessions
) -> None:
    """A committed ask arms its group once and leaves another deployment alone."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    ids = await _jobs(sessions, 2)
    for job_id in ids:
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    head, follower = sorted(
        await _rows(sessions, ids),
        key=lambda row: (row.runner_image_held_at, row.job_id),
    )
    group = _held_image_group_of(head)
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == head.job_id)
            .values(runner_image_retry_at=None, due_at=None)
        )
        session.add_all(
            [
                HeldImageHandoffAsk(
                    deployment=lane.service.deployment, group_key=group
                ),
                HeldImageHandoffAsk(deployment="another-deployment", group_key=group),
            ]
        )
        await session.commit()
    assert await lane.service.drain_held_image_handoffs() == 1
    rows = {row.job_id: row for row in await _rows(sessions, ids)}
    assert rows[head.job_id].runner_image_retry_at is not None
    assert rows[head.job_id].due_at == rows[head.job_id].runner_image_retry_at
    assert rows[follower.job_id].runner_image_retry_at is None
    async with sessions() as session:
        remaining = list(
            await session.scalars(sa.select(HeldImageHandoffAsk.deployment))
        )
    assert remaining == ["another-deployment"]


async def test_drain_preserves_armed_head_deadlines(lane, sessions) -> None:
    """A late ask cannot advance an already armed probe or its delivery retry."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    [job_id] = await _jobs(sessions, 1)
    assert await lane.service.prepare_wait(job_id, "run-1") is True
    [head] = await _rows(sessions, [job_id])
    group = _held_image_group_of(head)
    async with sessions() as session:
        now = await session.scalar(sa.select(sa.func.clock_timestamp()))
        retry_at = now + timedelta(seconds=30)
        due_at = retry_at + timedelta(seconds=15)
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == job_id)
            .values(runner_image_retry_at=retry_at, due_at=due_at)
        )
        session.add(
            HeldImageHandoffAsk(deployment=lane.service.deployment, group_key=group)
        )
        await session.commit()
    assert await lane.service.drain_held_image_handoffs() == 1
    [after] = await _rows(sessions, [job_id])
    assert (after.runner_image_retry_at, after.due_at) == (retry_at, due_at)


async def test_locked_head_defers_its_group_without_blocking_other_groups(
    lane, sessions
) -> None:
    """A locked group keeps its ask while another group advances."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    locked, other = await _jobs(sessions, 2)
    for job_id in (locked, other):
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    identities = sorted(
        (
            lane.identity,
            preparation_identity(
                lane.request.workflow_id, "registry.example/other:tag"
            ),
        )
    )
    async with sessions() as session:
        for job_id, identity in zip((locked, other), identities, strict=True):
            await session.execute(
                sa.update(JobSubmission)
                .where(JobSubmission.job_id == job_id)
                .values(
                    runner_image_workflow_id=identity,
                    runner_image_retry_at=None,
                    due_at=None,
                )
            )
        await session.commit()
    rows = {row.job_id: row for row in await _rows(sessions, [locked, other])}
    groups = {job_id: _held_image_group_of(row) for job_id, row in rows.items()}
    async with sessions() as session:
        session.add_all(
            HeldImageHandoffAsk(deployment=lane.service.deployment, group_key=group)
            for group in groups.values()
        )
        await session.commit()

    async with sessions() as holder:
        await holder.execute(
            sa.select(JobSubmission)
            .where(JobSubmission.job_id == locked)
            .with_for_update()
        )
        assert (
            await asyncio.wait_for(lane.service.drain_held_image_handoffs(), timeout=2)
            == 1
        )
        rows = {row.job_id: row for row in await _rows(sessions, [locked, other])}
        assert rows[locked].runner_image_retry_at is None
        assert rows[other].runner_image_retry_at is not None
        async with sessions() as session:
            remaining = list(
                await session.scalars(sa.select(HeldImageHandoffAsk.group_key))
            )
        assert remaining == [groups[locked]]
        await holder.rollback()

    assert await lane.service.drain_held_image_handoffs() == 1
    [after] = await _rows(sessions, [locked])
    assert after.runner_image_retry_at is not None
    assert after.due_at == after.runner_image_retry_at
    async with sessions() as session:
        assert list(await session.scalars(sa.select(HeldImageHandoffAsk.ask_id))) == []


async def test_busy_group_does_not_delay_other_handoffs(
    lane, sessions, monkeypatch
) -> None:
    """A group lock waiting on a probing head leaves other groups free to drain."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    head, other = await _jobs(sessions, 2)
    for job_id in (head, other):
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    other_identity = preparation_identity(
        lane.request.workflow_id, lane.runner.runner_image_reference + "-other"
    )
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == head)
            .values(
                runner_image_retry_at=sa.func.clock_timestamp() - timedelta(seconds=1),
                due_at=sa.func.clock_timestamp() - timedelta(seconds=1),
            )
        )
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == other)
            .values(runner_image_workflow_id=other_identity)
        )
        await session.commit()
    rows = {row.job_id: row for row in await _rows(sessions, [head, other])}
    groups = {job_id: _held_image_group_of(row) for job_id, row in rows.items()}
    async with sessions() as session:
        session.add_all(
            HeldImageHandoffAsk(deployment=lane.service.deployment, group_key=group)
            for group in groups.values()
        )
        await session.commit()

    entered, release, waiting = asyncio.Event(), asyncio.Event(), asyncio.Event()
    inspect_image = lane.runner.inspect_runner_image

    async def blocked_inspection(reference=None):
        """Hold the real job row across the runner inspection."""
        entered.set()
        await release.wait()
        return await inspect_image(reference)

    monkeypatch.setattr(lane.runner, "inspect_runner_image", blocked_inspection)
    prepare = asyncio.create_task(lane.service.prepare_wait(head, "run-1"))
    authorize = None
    listening = False
    engine = sessions.kw["bind"].sync_engine

    def observe_authorization(_conn, _cursor, statement, _params, _context, _many):
        """Mark the authorization's row read after its group lock was taken."""
        if asyncio.current_task() is authorize and "FOR NO KEY UPDATE" in statement:
            waiting.set()

    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        sa.event.listen(engine, "before_cursor_execute", observe_authorization)
        listening = True
        authorize = asyncio.create_task(
            lane.service._authorize_held_preparations([head])
        )
        await asyncio.wait_for(waiting.wait(), timeout=10)
        assert (
            await asyncio.wait_for(lane.service.drain_held_image_handoffs(), timeout=2)
            == 1
        )
        async with sessions() as session:
            remaining = list(
                await session.scalars(sa.select(HeldImageHandoffAsk.group_key))
            )
        assert remaining == [groups[head]]
        [advanced] = await _rows(sessions, [other])
        assert advanced.runner_image_retry_at is not None
    finally:
        if listening:
            sa.event.remove(engine, "before_cursor_execute", observe_authorization)
        release.set()
        tasks = [prepare] if authorize is None else [prepare, authorize]
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=10)

    assert await lane.service.drain_held_image_handoffs() == 1
    async with sessions() as session:
        assert list(await session.scalars(sa.select(HeldImageHandoffAsk.ask_id))) == []


async def test_drain_defers_a_locked_pending_registration(lane, sessions) -> None:
    """A pending registration keeps its ask until its row lock is released."""
    [job_id] = await _jobs(sessions, 1)
    async with sessions() as session:
        now = await session.scalar(sa.select(sa.func.clock_timestamp()))
        retry_at = now + timedelta(seconds=30)
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == job_id)
            .values(
                runner_image_workflow_id=lane.identity,
                runner_image_held_at=None,
                runner_image_retry_at=retry_at,
                due_at=retry_at,
            )
        )
        await session.commit()
    [row] = await _rows(sessions, [job_id])
    group = _held_image_group_of(row)
    async with sessions() as session:
        session.add(
            HeldImageHandoffAsk(deployment=lane.service.deployment, group_key=group)
        )
        await session.commit()

    async with sessions() as holder:
        await holder.execute(
            sa.select(JobSubmission)
            .where(JobSubmission.job_id == job_id)
            .with_for_update()
        )
        assert await asyncio.wait_for(lane.service.drain_held_image_handoffs(), 2) == 0
        async with sessions() as session:
            assert list(
                await session.scalars(sa.select(HeldImageHandoffAsk.group_key))
            ) == [group]
        await holder.rollback()

    assert await asyncio.wait_for(lane.service.drain_held_image_handoffs(), 2) == 1
    [after] = await _rows(sessions, [job_id])
    assert after.runner_image_held_at is None
    assert (after.runner_image_retry_at, after.due_at) == (retry_at, retry_at)
    async with sessions() as session:
        assert list(await session.scalars(sa.select(HeldImageHandoffAsk.ask_id))) == []


async def test_successful_head_release_wakes_dispatcher_on_commit(
    lane, sessions, monkeypatch
) -> None:
    """A successful same-group release wakes the dispatcher after its commit."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    head, follower = await _jobs(sessions, 2)
    for job_id in (head, follower):
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == head)
            .values(
                runner_image_retry_at=sa.func.clock_timestamp() - timedelta(seconds=1),
                due_at=sa.func.clock_timestamp() - timedelta(seconds=1),
            )
        )
        await session.commit()
    [before] = await _rows(sessions, [head])
    group = _held_image_group_of(before)
    snapshots: list[tuple[bool, bool]] = []
    sync_engine = sa.create_engine(
        sessions.kw["bind"].url.set(drivername="postgresql+psycopg")
    )

    def read_release() -> None:
        """Read the follower from another transaction at the wake callback."""
        with sync_engine.connect() as connection:
            row = connection.execute(
                sa.select(
                    JobSubmission.runner_image_held_at, JobSubmission.look_at
                ).where(JobSubmission.job_id == follower)
            ).one()
            ask_visible = connection.scalar(
                sa.select(
                    sa.exists().where(
                        HeldImageHandoffAsk.deployment == lane.service.deployment,
                        HeldImageHandoffAsk.group_key == group,
                    )
                )
            )
            snapshots.append(
                (
                    ask_visible,
                    row.runner_image_held_at is None and row.look_at is not None,
                )
            )

    wake = Mock(side_effect=read_release)
    monkeypatch.setattr("ge_api.db.session.wake_dispatcher", wake)
    lane.runner.reasons = []
    try:
        assert await lane.service.prepare_wait(head, "run-1") is False
    finally:
        sync_engine.dispose()
    assert wake.call_count == 2
    assert snapshots == [(True, False), (True, True)]
    [after] = await _rows(sessions, [follower])
    assert after.runner_image_held_at is None
    assert after.look_at is not None


async def test_drain_does_not_delete_an_ask_committed_after_its_snapshot(
    lane, sessions, monkeypatch
) -> None:
    """A concurrent departure gets its own later pass through the group lock."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    [job_id] = await _jobs(sessions, 1)
    assert await lane.service.prepare_wait(job_id, "run-1") is True
    [head] = await _rows(sessions, [job_id])
    group = _held_image_group_of(head)
    async with sessions() as session:
        session.add(
            HeldImageHandoffAsk(deployment=lane.service.deployment, group_key=group)
        )
        await session.commit()
    original = lane.service._held_group_head
    inserted = False

    async def add_later_ask(session, group_key, **kwargs):
        """Commit a second ask after the first pass has read its ids."""
        nonlocal inserted
        if not inserted:
            inserted = True
            async with sessions() as other:
                other.add(
                    HeldImageHandoffAsk(
                        deployment=lane.service.deployment, group_key=group
                    )
                )
                await other.commit()
        return await original(session, group_key, **kwargs)

    monkeypatch.setattr(lane.service, "_held_group_head", add_later_ask)
    assert await lane.service.drain_held_image_handoffs() == 2
    async with sessions() as session:
        assert list(await session.scalars(sa.select(HeldImageHandoffAsk.ask_id))) == []


async def test_drain_reselects_a_head_cancelled_during_handoff(
    lane, sessions, monkeypatch
) -> None:
    """Cancel after election, then arm the next head before consuming the ask."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    ids = await _jobs(sessions, 2)
    for job_id in ids:
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    head, follower = sorted(
        await _rows(sessions, ids),
        key=lambda row: (row.runner_image_held_at, row.job_id),
    )
    group = _held_image_group_of(head)
    async with sessions() as session:
        session.add(
            HeldImageHandoffAsk(deployment=lane.service.deployment, group_key=group)
        )
        await session.commit()
    original = lane.service._held_group_head
    cancelled = False

    async def cancel_after_read(session, group_key, **kwargs):
        """Commit the head's cancellation between election and its row lock."""
        nonlocal cancelled
        result = await original(session, group_key, **kwargs)
        if not cancelled:
            cancelled = True
            async with sessions() as other:
                await other.execute(
                    sa.update(JobSubmission)
                    .where(JobSubmission.job_id == head.job_id)
                    .values(cancel_requested_at=sa.func.now())
                )
                await other.commit()
        return result

    monkeypatch.setattr(lane.service, "_held_group_head", cancel_after_read)
    assert await lane.service.drain_held_image_handoffs() == 1
    [after] = await _rows(sessions, [follower.job_id])
    assert after.runner_image_retry_at is not None
    assert after.due_at == after.runner_image_retry_at
    async with sessions() as session:
        assert list(await session.scalars(sa.select(HeldImageHandoffAsk.ask_id))) == []


async def test_departure_ask_is_removed_when_group_is_empty(lane, sessions) -> None:
    """The final departure's ask is consumed when no eligible hold remains."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    [job_id] = await _jobs(sessions, 1)
    assert await lane.service.prepare_wait(job_id, "run-1") is True
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == job_id)
            .values(
                runner_image_error="publication failed",
                runner_image_retry_at=sa.func.clock_timestamp() - timedelta(seconds=1),
                due_at=sa.func.clock_timestamp() - timedelta(seconds=1),
            )
        )
        await session.commit()
    assert await lane.service.prepare_wait(job_id, "run-1") is False
    async with sessions() as session:
        asks = list(await session.scalars(sa.select(HeldImageHandoffAsk.ask_id)))
    assert len(asks) == 1
    assert await lane.service.drain_held_image_handoffs() == 1
    async with sessions() as session:
        assert list(await session.scalars(sa.select(HeldImageHandoffAsk.ask_id))) == []
    [after] = await _rows(sessions, [job_id])
    assert after.status is RunStatus.FAILED


async def test_identity_change_handoff_survives_interrupted_arm(
    lane, sessions, monkeypatch
) -> None:
    """A pending head's changed identity leaves a durable ask for its old group."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    ids = await _jobs(sessions, 2)
    for job_id in ids:
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    head, follower = sorted(
        await _rows(sessions, ids),
        key=lambda row: (row.runner_image_held_at, row.job_id),
    )
    old_identity = preparation_identity(
        lane.request.workflow_id, "registry.test/ge/old:main"
    )
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id.in_(ids))
            .values(runner_image_workflow_id=old_identity)
        )
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == head.job_id)
            .values(
                runner_image_retry_at=sa.func.clock_timestamp() - timedelta(seconds=1),
                due_at=sa.func.clock_timestamp() - timedelta(seconds=1),
            )
        )
        await session.commit()
    arm = lane.service._arm_held_group
    monkeypatch.setattr(
        lane.service, "_arm_held_group", AsyncMock(side_effect=RuntimeError("stopped"))
    )
    with pytest.raises(RuntimeError, match="stopped"):
        await lane.service.prepare_wait(head.job_id, "run-1")
    monkeypatch.setattr(lane.service, "_arm_held_group", arm)
    rows = {row.job_id: row for row in await _rows(sessions, ids)}
    assert rows[head.job_id].status is RunStatus.PENDING
    assert rows[head.job_id].runner_image_workflow_id == lane.identity
    assert rows[follower.job_id].runner_image_workflow_id == old_identity
    assert rows[follower.job_id].runner_image_retry_at is None
    async with sessions() as session:
        asks = list(await session.scalars(sa.select(HeldImageHandoffAsk.group_key)))
    assert asks == [_held_image_group_of(rows[follower.job_id])]
    assert await lane.service.drain_held_image_handoffs() == 1
    [after] = await _rows(sessions, [follower.job_id])
    assert after.runner_image_retry_at is not None
    assert after.due_at == after.runner_image_retry_at
    async with sessions() as session:
        assert list(await session.scalars(sa.select(HeldImageHandoffAsk.ask_id))) == []
