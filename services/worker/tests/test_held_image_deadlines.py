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
from test_preparation_awaiter import (
    DIGEST,
    _deliver_looks,
    _jobs,
    _rows,
    _SignalClient,
)

from ge_api.db.tables import HeldImageHandoffAsk, JobSubmission, PreparationBuild
from ge_core.config import TemporalSettings
from ge_core.ports.runner import RunStatus
from ge_worker.activities import JobActivities
from ge_worker.service import _held_image_group_of

pytest_plugins = ["test_preparation_awaiter"]


def _hold_pinned_on_probe_failure(lane) -> None:
    """Make the fake registry's outage apply to exact digest reads too."""
    inspect = lane.runner.inspect_runner_image

    async def inspect_pinned(reference=None):
        """Fail pinned reads only while the configured registry outage remains."""
        if reference is not None and any(
            reason.startswith("gcpbatch_probe_failed") for reason in lane.runner.reasons
        ):
            lane.runner.inspections.append(reference)
            return list(lane.runner.reasons), None
        return await inspect(reference)

    lane.runner.inspect_runner_image = inspect_pinned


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
    await lane.service._held_preparation_token(
        slow, "run-1", _held_image_group_of(before)
    )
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
            [held] = await _rows(sessions, [head])
            await lane.service._lock_held_preparation_group(
                holder, _held_image_group_of(held)
            )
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


@pytest.mark.parametrize(
    "proof_changed", [False, True], ids=["same-proof", "new-proof"]
)
async def test_repeated_prepare_during_release_still_wakes_followers(
    lane, sessions, proof_changed
) -> None:
    """A repeated look releases only the group whose completed proof still matches."""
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
        if proof_changed:
            async with sessions() as session:
                await session.execute(
                    sa.update(JobSubmission)
                    .where(JobSubmission.job_id == head)
                    .values(
                        runner_image_digest=DIGEST.rsplit(":", 1)[0] + ":" + "2" * 64
                    )
                )
                await session.commit()
        proceed.set()
        assert await asyncio.wait_for(first, timeout=10) is False
    finally:
        if not first.done():
            first.cancel()
            await asyncio.gather(first, return_exceptions=True)
    [row] = await _rows(sessions, [follower])
    if proof_changed:
        assert row.runner_image_held_at is not None
    else:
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


async def test_due_pass_does_not_wake_a_head_early(lane, sessions) -> None:
    """The dispatcher's due pass does not bypass a new head's deadline."""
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
    await _deliver_looks(activities, client, [job_id])
    wait = await activities.wake_due()
    assert wait is not None and wait > 0
    # Not redundant with `wait`, which is positive for any future deadline: a due
    # pass that treats a look or deadline as always due fails on this line.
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
    await activities.wake_due()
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
        session.add(
            PreparationBuild(
                deployment=lane.service.deployment,
                workflow_id=lane.request.workflow_id,
                kind="runner_image",
                environment="gcpbatch",
                state="ready",
                digest=DIGEST,
            )
        )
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
    assert all(row.runner_image_held_at is not None for row in rows)
    head = min(rows, key=lambda row: (row.runner_image_held_at, row.job_id))
    assert head.runner_image_retry_at is not None and head.due_at is not None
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


async def test_a_departed_heads_ask_arms_its_follower_for_the_due_pass(
    lane, sessions
) -> None:
    """A departed head's committed ask arms its unarmed successor, and the due pass
    wakes it."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    ids = await _jobs(sessions, 2)
    for job_id in ids:
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    rows = await _rows(sessions, ids)
    head = min(rows, key=lambda row: (row.runner_image_held_at, row.job_id))
    follower = next(row for row in rows if row.job_id != head.job_id)
    lane.service._settings = SimpleNamespace(activity_heartbeat_seconds=120.0)
    client = _SignalClient()
    activities = JobActivities(
        lane.service,
        client,
        TemporalSettings(),
        host_queue=None,  # type: ignore[arg-type]
    )
    await _deliver_looks(activities, client, ids)
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == head.job_id)
            .values(workflow_run_id=None)
        )
        session.add(
            HeldImageHandoffAsk(
                deployment=lane.service.deployment,
                group_key=_held_image_group_of(head),
            )
        )
        await session.commit()
    assert await lane.service.drain_held_image_handoffs() == 1
    await activities.wake_due()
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


@pytest.mark.parametrize("affected", ["all", "followers"])
async def test_authorization_visits_one_head_per_affected_group(
    lane, sessions, affected
) -> None:
    """An event affecting many waiters authorizes each actual group head once."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    _hold_pinned_on_probe_failure(lane)
    ids = await _jobs(sessions, 6)
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id.in_(ids[3:]))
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
    groups = [
        sorted(
            (row for row in rows if row.runner_image_digest == digest),
            key=lambda row: (row.runner_image_held_at, row.job_id),
        )
        for digest in (None, DIGEST)
    ]
    heads = {group[0].job_id for group in groups}
    followers = [row.job_id for group in groups for row in group[1:]]
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id.in_(followers))
            .values(
                runner_image_retry_at=sa.func.clock_timestamp() + timedelta(seconds=30),
                due_at=sa.func.clock_timestamp() + timedelta(seconds=30),
            )
        )
        await session.commit()
    selected = ids if affected == "all" else [group[-1].job_id for group in groups]
    original = lane.service._held_preparation_token
    lane.service._held_preparation_token = AsyncMock(wraps=original)
    await lane.service._authorize_held_preparations(selected)
    calls = lane.service._held_preparation_token.await_args_list
    assert len(calls) == 2
    assert {call.args[2] for call in calls} == {
        _held_image_group_of(group[0]) for group in groups
    }
    lane.service._held_preparation_token = original
    for job_id in followers:
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    rows = await _rows(sessions, ids)
    async with sessions() as session:
        now = await session.scalar(sa.select(sa.func.clock_timestamp()))
    assert all(
        row.runner_image_retry_at is not None and row.runner_image_retry_at <= now
        for row in rows
        if row.job_id in heads
    )
    assert all(
        row.runner_image_retry_at is None and row.due_at is None
        for row in rows
        if row.job_id in followers
    )


async def test_group_authorization_selects_head_after_taking_lock(
    lane, sessions
) -> None:
    """A head that departs while authorization waits cannot hide its successor."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    ids = await _jobs(sessions, 2)
    for job_id in ids:
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    rows = await _rows(sessions, ids)
    head = min(rows, key=lambda row: (row.runner_image_held_at, row.job_id))
    successor = next(row for row in rows if row.job_id != head.job_id)
    waiting = asyncio.Event()

    def watch_group(_conn, _cursor, statement, _parameters, _context, _many):
        """Mark the authorization's attempt to take the held-image group lock."""
        if "pg_advisory_xact_lock" in statement:
            waiting.set()

    engine = sessions.kw["bind"].sync_engine
    async with sessions() as holder:
        await lane.service._lock_held_preparation_group(
            holder, _held_image_group_of(head)
        )
        event.listen(engine, "before_cursor_execute", watch_group)
        task = asyncio.create_task(
            lane.service._authorize_held_preparations([head.job_id])
        )
        try:
            await asyncio.wait_for(waiting.wait(), timeout=10)
            await holder.execute(
                sa.update(JobSubmission)
                .where(JobSubmission.job_id == head.job_id)
                .values(workflow_run_id=None)
            )
            await holder.commit()
            await asyncio.wait_for(task, timeout=10)
        finally:
            event.remove(engine, "before_cursor_execute", watch_group)
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    [after] = await _rows(sessions, [successor.job_id])
    async with sessions() as session:
        now = await session.scalar(sa.select(sa.func.clock_timestamp()))
    assert (
        after.runner_image_retry_at is not None and after.runner_image_retry_at <= now
    )
    assert after.due_at == after.runner_image_retry_at


async def test_cancel_requested_head_no_longer_blocks_authorization(
    lane, sessions
) -> None:
    """A cancel-requested pending hold cannot block its successor's retry."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    ids = await _jobs(sessions, 2)
    for job_id in ids:
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    rows = await _rows(sessions, ids)
    head = min(rows, key=lambda row: (row.runner_image_held_at, row.job_id))
    successor = next(row for row in rows if row.job_id != head.job_id)
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == head.job_id)
            .values(cancel_requested_at=sa.func.clock_timestamp())
        )
        await session.commit()
    await lane.service._authorize_held_preparations(ids)
    [after] = await _rows(sessions, [successor.job_id])
    async with sessions() as session:
        now = await session.scalar(sa.select(sa.func.clock_timestamp()))
        selected = await lane.service._held_group_head(
            session, _held_image_group_of(head)
        )
    assert (
        after.runner_image_retry_at is not None and after.runner_image_retry_at <= now
    )
    assert after.due_at == after.runner_image_retry_at
    assert selected == successor.job_id


@pytest.mark.parametrize("already_due", [False, True])
async def test_due_pass_skips_cancel_requested_head(
    lane, sessions, already_due
) -> None:
    """The dispatcher arms or wakes the live successor of a cancelled hold."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    ids = await _jobs(sessions, 2)
    for job_id in ids:
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    rows = await _rows(sessions, ids)
    head = min(rows, key=lambda row: (row.runner_image_held_at, row.job_id))
    successor = next(row for row in rows if row.job_id != head.job_id)
    lane.service._settings = SimpleNamespace(activity_heartbeat_seconds=120.0)
    client = _SignalClient()
    activities = JobActivities(
        lane.service, client, TemporalSettings(), host_queue=None
    )
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == head.job_id)
            .values(cancel_requested_at=sa.func.clock_timestamp())
        )
        await session.commit()
    # The cancel marks the head's look; the dispatcher's first pass delivers it.
    await _deliver_looks(activities, client, ids)
    if already_due:
        async with sessions() as session:
            await session.execute(
                sa.update(JobSubmission)
                .where(JobSubmission.job_id == successor.job_id)
                .values(
                    runner_image_retry_at=sa.func.now() - timedelta(seconds=1),
                    due_at=sa.func.now() - timedelta(seconds=1),
                )
            )
            await session.commit()
        assert await lane.service.held_preparation_heads() == [successor.job_id]
    else:
        # The ask stands in for the one a cancelled head commits. The real `cancel`
        # runs in `test_cancelled_unarmed_head_arms_follower_immediately`
        # (test_held_image_handoffs.py); this test covers the due pass skipping the
        # cancelled head.
        async with sessions() as session:
            session.add(
                HeldImageHandoffAsk(
                    deployment=lane.service.deployment,
                    group_key=_held_image_group_of(head),
                )
            )
            await session.commit()
        assert await lane.service.drain_held_image_handoffs() == 1
    await activities.wake_due()
    assert client.woken == [f"job-{successor.job_id}"]
    probes = len(lane.runner.inspections)
    assert await lane.service.prepare_wait(successor.job_id, "run-1") is True
    assert len(lane.runner.inspections) == probes + 1
    [old_head] = await _rows(sessions, [head.job_id])
    assert (
        old_head.status is RunStatus.PENDING
        and old_head.cancel_requested_at is not None
    )


async def test_settlement_authorizes_head_when_only_follower_is_waiting(
    lane, sessions
) -> None:
    """A committed ready adoption can leave the held head outside settlement's list."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    ids = await _jobs(sessions, 2)
    for job_id in ids:
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    rows = await _rows(sessions, ids)
    head = min(rows, key=lambda row: (row.runner_image_held_at, row.job_id))
    follower = next(row for row in rows if row.job_id != head.job_id)
    lane.runner.reasons = ["runner_image_behind_contract: old"]
    await lane.service.prepare_runner_images()
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == head.job_id)
            .values(wait_reason=None)
        )
        await session.commit()
    lane.runner.reasons = []
    assert await lane.service.settle_preparation(
        lane.request.workflow_id, "ready", DIGEST
    ) == [follower.job_id]
    [after] = await _rows(sessions, [head.job_id])
    async with sessions() as session:
        now = await session.scalar(sa.select(sa.func.clock_timestamp()))
    assert after.runner_image_held_at == head.runner_image_held_at
    assert (
        after.runner_image_retry_at is not None and after.runner_image_retry_at <= now
    )
    assert after.due_at == after.runner_image_retry_at


async def test_settled_replacement_releases_unpinned_follower(lane, sessions) -> None:
    """A follower can use a settled build while an exact-digest head stays held."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    head, follower = await _jobs(sessions, 2)
    _hold_pinned_on_probe_failure(lane)
    old_digest = DIGEST.rsplit(":", 1)[0] + ":" + "1" * 64
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == head)
            .values(
                runner_image_workflow_id=lane.identity,
                runner_image_digest=old_digest,
                runner_image_run_id="old-build",
                runner_image_started_at=sa.func.clock_timestamp(),
            )
        )
        await session.commit()
    for job_id in (head, follower):
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    lane.runner.reasons = ["runner_image_behind_contract: old"]
    await lane.service.prepare_runner_images()
    assert sorted(
        await lane.service.settle_preparation(lane.request.workflow_id, "ready", DIGEST)
    ) == sorted([head, follower])
    probes = len(lane.runner.inspections)
    assert await lane.service.prepare_wait(follower, "run-1") is False
    assert len(lane.runner.inspections) == probes
    rows = {row.job_id: row for row in await _rows(sessions, [head, follower])}
    assert rows[follower].runner_image_digest == DIGEST
    assert rows[head].runner_image_digest == old_digest


@pytest.mark.parametrize("target_is_head", [True, False], ids=["head", "follower"])
@pytest.mark.parametrize("pinned", [True, False], ids=["pinned", "unpinned"])
async def test_settled_ready_verdict_parity(
    lane, sessions, target_is_head, pinned
) -> None:
    """A settled ready build lets every matching job leave its preparation hold."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    head, follower = await _jobs(sessions, 2)
    target = head if target_is_head else follower
    if pinned:
        _hold_pinned_on_probe_failure(lane)
        async with sessions() as session:
            await session.execute(
                sa.update(JobSubmission)
                .where(JobSubmission.job_id.in_([head, follower]))
                .values(
                    runner_image_workflow_id=lane.identity,
                    runner_image_digest=DIGEST,
                    runner_image_run_id="retained-run",
                    runner_image_started_at=sa.func.clock_timestamp(),
                )
            )
            await session.commit()
    for job_id in (head, follower):
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    lane.runner.reasons = ["runner_image_behind_contract: old"]
    await lane.service.prepare_runner_images()
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id.in_([head, follower]))
            .values(look_at=None)
        )
        await session.commit()
    woken = await lane.service.settle_preparation(
        lane.request.workflow_id, "ready", DIGEST
    )
    assert sorted(woken) == sorted([head, follower])
    rows = await _rows(sessions, [head, follower])
    assert all(row.look_at is not None for row in rows)
    lane.service._settings = SimpleNamespace(activity_heartbeat_seconds=120.0)
    client = _SignalClient()
    activities = JobActivities(
        lane.service, client, TemporalSettings(), host_queue=None
    )
    assert await activities._wake(woken) == 2
    assert sorted(client.woken) == sorted([f"job-{head}", f"job-{follower}"])
    assert await lane.service.prepare_wait(target, "run-1") is False
    [row] = await _rows(sessions, [target])
    assert row.runner_image_digest == DIGEST and row.wait_reason is None
    if pinned:
        assert row.runner_image_run_id == "retained-run"


async def test_mismatched_pinned_row_checks_its_own_digest(lane, sessions) -> None:
    """A different pinned digest is never replaced by a shared ready verdict."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    head, follower = await _jobs(sessions, 2)
    _hold_pinned_on_probe_failure(lane)
    old_digest = DIGEST.rsplit(":", 1)[0] + ":" + "1" * 64
    async with sessions() as session:
        for job_id, digest in ((head, DIGEST), (follower, old_digest)):
            await session.execute(
                sa.update(JobSubmission)
                .where(JobSubmission.job_id == job_id)
                .values(
                    runner_image_workflow_id=lane.identity,
                    runner_image_digest=digest,
                    runner_image_run_id="retained-run",
                    runner_image_started_at=sa.func.clock_timestamp(),
                )
            )
        await session.commit()
    for job_id in (head, follower):
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    lane.runner.reasons = ["runner_image_behind_contract: old"]
    await lane.service.prepare_runner_images()
    await lane.service.settle_preparation(lane.request.workflow_id, "ready", DIGEST)
    probes = len(lane.runner.inspections)
    assert await lane.service.prepare_wait(follower, "run-1") is False
    assert len(lane.runner.inspections) == probes + 1
    [row] = await _rows(sessions, [follower])
    assert row.runner_image_digest == old_digest
    assert row.runner_image_run_id == "retained-run"


async def test_distinct_pinned_digest_does_not_wait_for_missing_head(
    lane, sessions
) -> None:
    """A present pinned digest proceeds after one missing-digest head pass."""
    head, follower = await _jobs(sessions, 2)
    missing_digest = DIGEST.rsplit(":", 1)[0] + ":" + "1" * 64
    present_digest = DIGEST.rsplit(":", 1)[0] + ":" + "2" * 64
    unavailable = True
    inspections = []

    async def inspect(reference=None):
        """Start both rows held, then return one missing and one present digest."""
        inspections.append(reference)
        if unavailable:
            return ["gcpbatch_probe_failed: ImageResolveError: unavailable"], None
        if reference == missing_digest:
            return [f"runner_image_missing: {missing_digest}"], None
        return [], reference

    lane.runner.inspect_runner_image = inspect
    async with sessions() as session:
        for job_id, digest in ((head, missing_digest), (follower, present_digest)):
            await session.execute(
                sa.update(JobSubmission)
                .where(JobSubmission.job_id == job_id)
                .values(
                    runner_image_workflow_id=lane.identity,
                    runner_image_digest=digest,
                    runner_image_run_id="retained-run",
                    runner_image_started_at=sa.func.clock_timestamp(),
                )
            )
        await session.commit()
    for job_id in (head, follower):
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    unavailable = False
    held = await _rows(sessions, [head, follower])
    assert all(row.due_at == row.runner_image_retry_at for row in held)
    assert all(row.due_at is not None for row in held)
    lane.service._settings = SimpleNamespace(activity_heartbeat_seconds=120.0)
    client = _SignalClient()
    activities = JobActivities(
        lane.service, client, TemporalSettings(), host_queue=None
    )
    await _deliver_looks(activities, client, [head, follower])
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id.in_([head, follower]))
            .values(
                runner_image_retry_at=sa.func.now() - timedelta(seconds=1),
                due_at=sa.func.now() - timedelta(seconds=1),
            )
        )
        await session.commit()
    await activities.wake_due()
    assert sorted(client.woken) == sorted([f"job-{head}", f"job-{follower}"])
    assert await lane.service.prepare_wait(head, "run-1") is True
    assert await lane.service.prepare_wait(follower, "run-1") is False
    [row] = await _rows(sessions, [follower])
    assert row.runner_image_digest == present_digest
    assert row.runner_image_run_id == "retained-run"
    assert missing_digest in inspections and present_digest in inspections


async def test_same_pinned_digest_shares_one_retry_head(lane, sessions) -> None:
    """Rows with one pinned digest still elect only one retry head."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    ids = await _jobs(sessions, 2)

    async def unavailable(reference=None):
        """Hold the exact digest without substituting a shared verdict."""
        return ["gcpbatch_probe_failed: ImageResolveError: unavailable"], None

    lane.runner.inspect_runner_image = unavailable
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
    [head] = await lane.service.held_preparation_heads()
    lane.service._settings = SimpleNamespace(activity_heartbeat_seconds=120.0)
    client = _SignalClient()
    activities = JobActivities(
        lane.service, client, TemporalSettings(), host_queue=None
    )
    await _deliver_looks(activities, client, ids)
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == head)
            .values(
                runner_image_retry_at=sa.func.now() - timedelta(seconds=1),
                due_at=sa.func.now() - timedelta(seconds=1),
            )
        )
        await session.commit()
    await activities.wake_due()
    assert client.woken == [f"job-{head}"]


async def test_ready_follower_waits_for_build_before_locking_job(
    lane, sessions
) -> None:
    """A build writer can take the group and follower while a ready read waits."""
    from ge_api.db.tables import PreparationBuild

    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    head, follower = await _jobs(sessions, 2)
    for job_id in (head, follower):
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    lane.runner.reasons = ["runner_image_behind_contract: old"]
    await lane.service.prepare_runner_images()
    await lane.service.settle_preparation(lane.request.workflow_id, "ready", DIGEST)
    waiting = asyncio.Event()

    def watch_build(_conn, _cursor, statement, _parameters, _context, _many):
        """Observe the ready verdict's shared-lock attempt."""
        if "preparation_builds" in statement and "FOR SHARE" in statement:
            waiting.set()

    engine = sessions.kw["bind"].sync_engine
    event.listen(engine, "before_cursor_execute", watch_build)
    task = None
    try:
        async with sessions() as holder:
            await holder.execute(
                sa.select(PreparationBuild.workflow_id)
                .where(
                    PreparationBuild.deployment == lane.service.deployment,
                    PreparationBuild.workflow_id == lane.request.workflow_id,
                )
                .with_for_update()
            )
            task = asyncio.create_task(lane.service.prepare_wait(follower, "run-1"))
            await asyncio.wait_for(waiting.wait(), timeout=10)
            [held] = await _rows(sessions, [follower])
            await lane.service._lock_held_preparation_group(
                holder, _held_image_group_of(held)
            )
            locked = await holder.scalar(
                sa.select(JobSubmission.job_id)
                .where(JobSubmission.job_id == follower)
                .with_for_update(nowait=True)
            )
            assert locked == follower
            await holder.commit()
        assert await asyncio.wait_for(task, timeout=10) is False
    finally:
        event.remove(engine, "before_cursor_execute", watch_build)
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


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


async def test_a_locked_held_ack_does_not_block_an_unrelated_wake(
    lane, sessions
) -> None:
    """A busy held job cannot hold up another job's dispatcher signal."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    head, other = await _jobs(sessions, 2)
    assert await lane.service.prepare_wait(head, "run-1") is True
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id.in_([head, other]))
            .values(look_at=sa.func.clock_timestamp())
        )
        await session.commit()
    seen = []
    other_woken = asyncio.Event()

    def get_handle(workflow_id):
        """Record each signal and notify when the other job is reached."""

        async def signal(_name):
            """Record the signal and release the unrelated-job waiter."""
            seen.append(workflow_id)
            if workflow_id == f"job-{other}":
                other_woken.set()

        return SimpleNamespace(signal=signal)

    lane.service._settings = SimpleNamespace(activity_heartbeat_seconds=120.0)
    activities = JobActivities(
        lane.service,
        SimpleNamespace(get_workflow_handle=get_handle),
        TemporalSettings(),
        host_queue=None,
    )
    async with sessions() as holder:
        await holder.execute(
            sa.select(JobSubmission.job_id)
            .where(JobSubmission.job_id == head)
            .with_for_update(key_share=True)
        )
        task = asyncio.create_task(activities.wake_due())
        try:
            await asyncio.wait_for(other_woken.wait(), timeout=2)
            await asyncio.wait_for(asyncio.shield(task), timeout=2)
            [still_pending] = await _rows(sessions, [head])
            assert still_pending.look_at is not None
        finally:
            await holder.commit()
            await asyncio.wait_for(task, timeout=10)
    assert f"job-{head}" in seen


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


async def test_concurrent_looks_of_a_woken_head_consume_one_probe(
    lane, sessions
) -> None:
    """Concurrent looks of a woken head authorize only one inspection of it."""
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
    await activities.wake_due()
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
    assert row.status is RunStatus.PENDING and row.wait_reason == "runner_image"
    assert row.workflow_run_id == "run-1" and row.runner_image_digest is None
    assert row.runner_image_workflow_id == lane.identity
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


async def test_deadline_log_distinguishes_a_due_wake_from_a_look_wake(
    lane, sessions, caplog
) -> None:
    """A due pass labels a held wake `deadline` once it is due, else `look`."""
    import logging

    caplog.set_level(logging.INFO, logger="ge_worker.activities")
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    [job_id] = await _jobs(sessions, 1)
    assert await lane.service.prepare_wait(job_id, "run-1") is True

    async def make_due():
        """Make the committed retry eligible without a look wake."""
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
    activities = JobActivities(
        lane.service, _SignalClient(), TemporalSettings(), host_queue=None
    )
    await make_due()
    await activities.wake_due()
    assert (
        f"held runner image wake delivered job-{job_id} source=deadline" in caplog.text
    )
    caplog.clear()
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == job_id)
            .values(
                look_at=sa.func.clock_timestamp(),
                due_at=sa.func.clock_timestamp() + timedelta(seconds=30),
            )
        )
        await session.commit()
    await activities.wake_due()
    assert "source=look" in caplog.text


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


async def test_missing_held_wake_is_recovered_by_orphan_reconcile(
    lane, sessions
) -> None:
    """NOT_FOUND clears its delivered wake; reconciliation releases the dead owner."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    [job_id] = await _jobs(sessions, 1)
    assert await lane.service.prepare_wait(job_id, "run-1") is True
    [held] = await _rows(sessions, [job_id])
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == job_id)
            .values(
                look_at=sa.func.clock_timestamp() - timedelta(seconds=1),
                due_at=sa.func.clock_timestamp() - timedelta(seconds=1),
            )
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
    await activities.wake_due()
    [after] = await _rows(sessions, [job_id])
    assert after.workflow_run_id == "run-1"
    assert after.runner_image_held_at == held.runner_image_held_at
    assert after.runner_image_retry_at == held.runner_image_retry_at
    assert after.look_at is None and after.due_at is None
    activities._workflow_running = AsyncMock(return_value=False)
    assert await activities.reconcile_orphans() == 1
    [released] = await _rows(sessions, [job_id])
    assert released.workflow_run_id is None
    assert await lane.service.bind(job_id, "run-2") is True
    [rebound] = await _rows(sessions, [job_id])
    assert rebound.workflow_run_id == "run-2"
    assert rebound.runner_image_held_at is None
    assert rebound.runner_image_retry_at is None and rebound.due_at is None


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
