"""Prove the dispatcher delivers a held retry without its compatibility sweep."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from temporalio import activity, workflow
from temporalio.client import Client, WorkflowExecutionStatus
from temporalio.exceptions import ApplicationError
from temporalio.service import RPCError, RPCStatusCode
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker
from test_job_workflow import FakeDispatch
from test_preparation_awaiter import _jobs, _rows, _SignalClient

from ge_api.db.tables import JobSubmission
from ge_api.testing import HANG_GUARD_S
from ge_core.config import TemporalSettings
from ge_worker.activities import JobActivities, job_workflow_id
from ge_worker.schedules import HELD_PREPARATION_RETRY, housekeeping
from ge_worker.service import _held_image_group_of
from ge_worker.settings import WorkerSettings
from ge_worker.workflows.dispatcher import JobDispatcherWorkflow
from ge_worker.workflows.housekeeping import HousekeepingWorkflow
from ge_worker.workflows.payloads import DispatcherInput, ReconcileInput, ReconcileRow
from ge_worker.workflows.reconcile import ReconcileWorkflow

pytest_plugins = ["test_preparation_awaiter"]


@workflow.defn(name="CutoverHeldWakeProbe", sandboxed=False)
class HeldWakeProbe:
    """Wait for the real dispatcher signal and run one real preparation."""

    def __init__(self) -> None:
        """Keep the signal until the workflow consumes it."""
        self._woken = False

    @workflow.signal
    def wake(self) -> None:
        """Remember the dispatcher's wake."""
        self._woken = True

    @workflow.run
    async def run(self, job_id: str) -> None:
        """Prepare only after the dispatcher signals this workflow."""
        await workflow.wait_condition(lambda: self._woken)
        await workflow.execute_activity(
            "cutover_held_probe", job_id, start_to_close_timeout=timedelta(seconds=30)
        )


@pytest.mark.parametrize("lose_registration_wake", [False, True])
async def test_pending_registration_future_retry_wakes_without_sweep(
    lane, sessions, monkeypatch, lose_registration_wake
) -> None:
    """The higher-ID registration's future due wakes its own real preparation."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    old_head, pending_a, pending_b = sorted(await _jobs(sessions, 3))
    assert await lane.service.prepare_wait(old_head, "run-1") is True
    lane.service._settings = SimpleNamespace(activity_heartbeat_seconds=120.0)
    fake = FakeDispatch()
    probed = asyncio.Event()
    observed: dict[str, object] = {}
    due_reads: list[datetime] = []

    @activity.defn(name="cutover_held_probe")
    async def probe(_job_id: str) -> None:
        """Record database time and execute the woken head's preparation."""
        async with sessions() as session:
            observed["probe_at"] = await session.scalar(
                sa.select(sa.func.clock_timestamp())
            )
        observed["waiting"] = await lane.service.prepare_wait(pending_b, "run-1")
        probed.set()

    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"held-cutover-{uuid4()}"

        class SignalObserver:
            """Observe the real workflow signal without changing its delivery."""

            def get_workflow_handle(self, workflow_id: str):
                """Return a handle that records the database time of its signal."""
                handle = env.client.get_workflow_handle(workflow_id)

                class Handle:
                    """Forward a wake to the actual local Temporal workflow."""

                    async def signal(self, name: str) -> None:
                        """Capture the signal time before forwarding it."""
                        async with sessions() as session:
                            observed["signal_at"] = await session.scalar(
                                sa.select(sa.func.clock_timestamp())
                            )
                        await handle.signal(name)

                return Handle()

        activities = JobActivities(
            lane.service,
            cast(Client, SignalObserver()),
            TemporalSettings(),
            host_queue=None,
        )

        @activity.defn(name="dispatch_held_image_handoffs")
        async def drain_handoffs() -> None:
            """Run the real durable drain without the compatibility sweep."""
            await activities.drain_held_image_handoffs()

        @activity.defn(name="dispatch_wake_due")
        async def wake_due() -> float | None:
            """Run the real due pass and retain its first future deadline."""
            async with sessions() as session:
                before = await session.scalar(sa.select(sa.func.clock_timestamp()))
            assert before is not None
            due_reads.append(before)
            wait = await activities.wake_due()
            if len(due_reads) == 1:
                async with sessions() as session:
                    after = await session.scalar(sa.select(sa.func.clock_timestamp()))
                observed.update(first_wait=wait, first_before=before, first_after=after)
            return wait

        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[JobDispatcherWorkflow, HeldWakeProbe],
            activities=[
                fake.start_workflows,
                fake.admit,
                fake.plugin_runs,
                fake.task_qa,
                fake.start_awaiters,
                drain_handoffs,
                wake_due,
                probe,
            ],
        ):
            async with sessions() as session:
                now = await session.scalar(sa.select(sa.func.clock_timestamp()))
                assert now is not None
                old_retry = now - timedelta(seconds=1)
                later_retry = now + timedelta(seconds=6)
                await session.execute(
                    sa.update(JobSubmission)
                    .where(JobSubmission.job_id == old_head)
                    .values(runner_image_retry_at=old_retry, due_at=old_retry)
                )
                await session.execute(
                    sa.update(JobSubmission)
                    .where(JobSubmission.job_id.in_([pending_a, pending_b]))
                    .values(
                        runner_image_workflow_id=lane.identity,
                        runner_image_held_at=None,
                        runner_image_retry_at=later_retry,
                        due_at=None,
                        look_at=None,
                    )
                )
                await session.commit()
            assert await lane.service.release_orphaned_job(old_head, "run-1")
            [a] = await _rows(sessions, [pending_a])
            assert a.runner_image_retry_at == old_retry
            async with sessions() as session:
                # Re-stamped after the slow release so setup cannot spend the 6 s; it
                # stays before registration, whose due_at write wakes the dispatcher.
                later_retry = await session.scalar(
                    sa.select(sa.func.clock_timestamp() + timedelta(seconds=6))
                )
                await session.execute(
                    sa.update(JobSubmission)
                    .where(JobSubmission.job_id == pending_b)
                    .values(runner_image_retry_at=later_retry, due_at=None)
                )
                await session.commit()
            group = _held_image_group_of(a)
            lost_wake = Mock()
            if lose_registration_wake:
                monkeypatch.setattr("ge_api.db.session.wake_dispatcher", lost_wake)
            await lane.service._held_preparation_token(pending_b, "run-1", group)
            if lose_registration_wake:
                assert lost_wake.called
            await lane.service._held_preparation_token(pending_a, "run-1", group)
            rows = {
                row.job_id: row for row in await _rows(sessions, [pending_a, pending_b])
            }
            registered_due = rows[pending_b].due_at
            assert rows[pending_a].runner_image_retry_at is None
            assert rows[pending_b].runner_image_retry_at == later_retry
            initial_probes = len(lane.runner.inspections)
            await env.client.start_workflow(
                HeldWakeProbe.run,
                str(pending_b),
                id=job_workflow_id(pending_b),
                task_queue=queue,
            )
            dispatcher = await env.client.start_workflow(
                JobDispatcherWorkflow.run,
                DispatcherInput(pass_seconds=30),
                id=f"job-dispatcher-{uuid4()}",
                task_queue=queue,
            )
            try:
                with env.auto_time_skipping_disabled():
                    await asyncio.wait_for(probed.wait(), timeout=HANG_GUARD_S)
            finally:
                await env.client.get_workflow_handle(dispatcher.id).terminate()

    assert registered_due == later_retry
    first_wait = observed["first_wait"]
    first_before = observed["first_before"]
    first_after = observed["first_after"]
    assert isinstance(first_wait, float) and isinstance(first_before, datetime)
    assert isinstance(first_after, datetime)
    # Zero is a look that came due in a slow pass; the bounds below and test_look_at's
    # `wait > 0` future-row tests still pin the value.
    assert first_wait >= 0
    assert (later_retry - first_after).total_seconds() - 1 <= first_wait
    assert first_wait <= (later_retry - first_before).total_seconds() + 1
    assert len(due_reads) == 2
    assert isinstance(observed["signal_at"], datetime)
    assert isinstance(observed["probe_at"], datetime)
    assert observed["signal_at"] >= later_retry
    assert observed["probe_at"] >= observed["signal_at"]
    assert observed["waiting"] is True
    assert len(lane.runner.inspections) == initial_probes + 1


async def test_reconcile_nudge_recovers_lost_wake_of_idle_dispatcher(
    lane, sessions, monkeypatch
) -> None:
    """A lost registration wake is recovered by a real reconcile nudge."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    lane.service._settings = SimpleNamespace(activity_heartbeat_seconds=120.0)
    passes: asyncio.Queue[float | None] = asyncio.Queue()
    probed = asyncio.Event()
    observed: dict[str, object] = {}
    fake = FakeDispatch()

    @activity.defn(name="cutover_held_probe")
    async def probe(job_id: str) -> None:
        """Record the probe time and run the real preparation step."""
        async with sessions() as session:
            observed["probe_at"] = await session.scalar(
                sa.select(sa.func.clock_timestamp())
            )
        observed["waiting"] = await lane.service.prepare_wait(UUID(job_id), "run-1")
        probed.set()

    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"held-nudge-{uuid4()}"
        activities = JobActivities(
            lane.service, env.client, TemporalSettings(), host_queue=None
        )

        @activity.defn(name="dispatch_held_image_handoffs")
        async def drain_handoffs() -> None:
            """Run the real handoff drain for each full dispatcher pass."""
            await activities.drain_held_image_handoffs()

        @activity.defn(name="dispatch_wake_due")
        async def wake_due() -> float | None:
            """Report each actual due pass to the test."""
            wait = await activities.wake_due()
            passes.put_nowait(wait)
            return wait

        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[JobDispatcherWorkflow, ReconcileWorkflow, HeldWakeProbe],
            activities=[
                fake.start_workflows,
                fake.admit,
                fake.plugin_runs,
                fake.task_qa,
                fake.start_awaiters,
                drain_handoffs,
                wake_due,
                probe,
            ],
        ):
            dispatcher_id = f"job-dispatcher-{uuid4()}"
            await env.client.start_workflow(
                JobDispatcherWorkflow.run,
                DispatcherInput(pass_seconds=30),
                id=dispatcher_id,
                task_queue=queue,
            )
            reconcile_id: str | None = None
            try:
                with env.auto_time_skipping_disabled():
                    assert (
                        await asyncio.wait_for(passes.get(), timeout=HANG_GUARD_S)
                        is None
                    )
                    [job_id] = await _jobs(sessions, 1)
                    await env.client.start_workflow(
                        HeldWakeProbe.run,
                        str(job_id),
                        id=job_workflow_id(job_id),
                        task_queue=queue,
                    )
                    async with sessions() as session:
                        now = await session.scalar(sa.select(sa.func.clock_timestamp()))
                        assert now is not None
                        retry_at = now + timedelta(seconds=6)
                        await session.execute(
                            sa.update(JobSubmission)
                            .where(JobSubmission.job_id == job_id)
                            .values(
                                runner_image_workflow_id=lane.identity,
                                runner_image_held_at=None,
                                runner_image_retry_at=retry_at,
                                due_at=None,
                                look_at=None,
                            )
                        )
                        await session.commit()
                    [pending] = await _rows(sessions, [job_id])
                    lost_wake = Mock()
                    monkeypatch.setattr("ge_api.db.session.wake_dispatcher", lost_wake)
                    await lane.service._held_preparation_token(
                        job_id, "run-1", _held_image_group_of(pending)
                    )
                    assert lost_wake.called and passes.empty() and not probed.is_set()
                    probes = len(lane.runner.inspections)
                    reconcile_id = f"held-reconcile-{uuid4()}"
                    await env.client.start_workflow(
                        ReconcileWorkflow.run,
                        ReconcileInput(
                            tick_seconds=1,
                            deployment=lane.service.deployment,
                            rows=[],
                            dispatcher_id=dispatcher_id,
                            wake_every_ticks=1,
                        ),
                        id=reconcile_id,
                        task_queue=queue,
                    )
                    nudge_wait = await asyncio.wait_for(
                        passes.get(), timeout=HANG_GUARD_S
                    )
                    assert nudge_wait is not None and nudge_wait > 0
                    await env.client.get_workflow_handle(reconcile_id).terminate()
                    reconcile_id = None
                    await asyncio.wait_for(probed.wait(), timeout=HANG_GUARD_S)
            finally:
                if reconcile_id is not None:
                    await env.client.get_workflow_handle(reconcile_id).terminate()
                await env.client.get_workflow_handle(dispatcher_id).terminate()

    assert isinstance(observed["probe_at"], datetime)
    assert observed["probe_at"] >= retry_at
    assert observed["waiting"] is True
    assert len(lane.runner.inspections) == probes + 1


async def test_lower_id_registration_keeps_inherited_retry_without_sweep(
    lane, sessions
) -> None:
    """The inverse registration order preserves and delivers the old deadline."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    old_head, pending_a, pending_b = sorted(await _jobs(sessions, 3))
    assert await lane.service.prepare_wait(old_head, "run-1") is True
    async with sessions() as session:
        now = await session.scalar(sa.select(sa.func.clock_timestamp()))
        assert now is not None
        old_retry = now - timedelta(seconds=1)
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == old_head)
            .values(runner_image_retry_at=old_retry, due_at=old_retry, look_at=None)
        )
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id.in_([pending_a, pending_b]))
            .values(
                runner_image_workflow_id=lane.identity,
                runner_image_held_at=None,
                runner_image_retry_at=now + HELD_PREPARATION_RETRY,
                due_at=None,
                look_at=None,
            )
        )
        await session.commit()
    assert await lane.service.release_orphaned_job(old_head, "run-1")
    [a] = await _rows(sessions, [pending_a])
    group = _held_image_group_of(a)
    await lane.service._held_preparation_token(pending_a, "run-1", group)
    await lane.service._held_preparation_token(pending_b, "run-1", group)
    rows = {row.job_id: row for row in await _rows(sessions, [pending_a, pending_b])}
    assert (rows[pending_a].runner_image_retry_at, rows[pending_a].due_at) == (
        old_retry,
        old_retry,
    )
    assert rows[pending_b].runner_image_retry_at is None
    client = _SignalClient()
    activities = JobActivities(
        lane.service, client, TemporalSettings(), host_queue=None
    )
    probes = len(lane.runner.inspections)
    await activities.wake_due()
    assert client.woken == [job_workflow_id(pending_a)]
    assert await lane.service.prepare_wait(pending_a, "run-1") is True
    assert len(lane.runner.inspections) == probes + 1


async def test_failed_delivery_retries_the_due_head_without_sweep(
    lane, sessions
) -> None:
    """A transport failure sets one later due, whose delivery permits the probe."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    [job_id] = await _jobs(sessions, 1)
    assert await lane.service.prepare_wait(job_id, "run-1") is True
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == job_id)
            .values(
                runner_image_retry_at=sa.func.clock_timestamp() - timedelta(seconds=1),
                due_at=sa.func.clock_timestamp() - timedelta(seconds=1),
                look_at=None,
            )
        )
        before = await session.scalar(sa.select(sa.func.clock_timestamp()))
        await session.commit()
    handle = SimpleNamespace(
        signal=AsyncMock(
            side_effect=[RPCError("offline", RPCStatusCode.UNAVAILABLE, b""), None]
        )
    )
    client = SimpleNamespace(get_workflow_handle=lambda _id: handle)
    activities = JobActivities(
        lane.service, cast(Client, client), TemporalSettings(), host_queue=None
    )
    assert (await activities.wake_due()) is not None
    async with sessions() as session:
        after = await session.scalar(sa.select(sa.func.clock_timestamp()))
    [failed] = await _rows(sessions, [job_id])
    assert before is not None and after is not None and failed.due_at is not None
    assert before + HELD_PREPARATION_RETRY <= failed.due_at
    assert failed.due_at <= after + HELD_PREPARATION_RETRY
    await activities.wake_due()
    assert handle.signal.await_count == 1
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == job_id)
            .values(due_at=sa.func.clock_timestamp() - timedelta(seconds=1))
        )
        await session.commit()
    probes = len(lane.runner.inspections)
    await activities.wake_due()
    assert handle.signal.await_count == 2
    assert await lane.service.prepare_wait(job_id, "run-1") is True
    assert len(lane.runner.inspections) == probes + 1


async def test_orphan_reconcile_hands_off_to_due_wake_without_sweep(
    lane, sessions, monkeypatch
) -> None:
    """A missing head's confirmed release wakes its successor at the due time."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    ids = await _jobs(sessions, 2)
    for job_id in ids:
        assert await lane.service.prepare_wait(job_id, "run-1") is True
    held = await _rows(sessions, ids)
    head = min(held, key=lambda row: (row.runner_image_held_at, row.job_id))
    follower = next(row for row in held if row.job_id != head.job_id)
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == head.job_id)
            .values(
                runner_image_retry_at=sa.func.clock_timestamp() - timedelta(seconds=1),
                due_at=sa.func.clock_timestamp() - timedelta(seconds=1),
                look_at=None,
            )
        )
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == follower.job_id)
            .values(look_at=None)
        )
        await session.commit()
    client = _SignalClient()
    missing = SimpleNamespace(
        signal=AsyncMock(side_effect=RPCError("missing", RPCStatusCode.NOT_FOUND, b""))
    )
    get_handle = client.get_workflow_handle
    monkeypatch.setattr(
        client,
        "get_workflow_handle",
        lambda workflow_id: (
            missing
            if workflow_id == job_workflow_id(head.job_id)
            else get_handle(workflow_id)
        ),
    )
    activities = JobActivities(
        lane.service, client, TemporalSettings(), host_queue=None
    )
    monkeypatch.setattr(
        activities,
        "_workflow_running",
        AsyncMock(side_effect=lambda job_id: job_id == follower.job_id),
    )
    await activities.wake_due()
    [unconfirmed] = await _rows(sessions, [head.job_id])
    assert unconfirmed.workflow_run_id == "run-1"
    assert await activities.reconcile_orphans() == 1
    [released, successor] = sorted(
        await _rows(sessions, ids), key=lambda row: row.job_id == follower.job_id
    )
    assert released.workflow_run_id is None
    assert successor.job_id == follower.job_id and successor.due_at is not None
    probes = len(lane.runner.inspections)
    await activities.wake_due()
    assert client.woken == [job_workflow_id(follower.job_id)]
    assert await lane.service.prepare_wait(follower.job_id, "run-1") is True
    assert len(lane.runner.inspections) == probes + 1


async def test_stale_retry_row_fails_its_child_and_the_loop_keeps_firing(lane) -> None:
    """An old reconcile input still lists the removed row: its child fails each tick,
    and the loop keeps running its other rows."""
    removed, survivor = "retry_held_preparation", "recover_held_preparations"
    assert removed not in {row.method for row in housekeeping(WorkerSettings())}
    activities = JobActivities(
        lane.service, _SignalClient(), TemporalSettings(), host_queue=None
    )
    outcomes: asyncio.Queue[tuple[str, str | None]] = asyncio.Queue()

    @activity.defn(name="housekeeping")
    async def housekeeping_activity(name: str) -> None:
        """Run the real handler and record its method and the error that ended it."""
        try:
            await activities.housekeeping(name)
        except ApplicationError as error:
            outcomes.put_nowait((name, error.message))
            raise
        outcomes.put_nowait((name, None))

    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"held-stale-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[ReconcileWorkflow, HousekeepingWorkflow],
            activities=[housekeeping_activity],
        ):
            handle = await env.client.start_workflow(
                ReconcileWorkflow.run,
                ReconcileInput(
                    tick_seconds=1,
                    deployment=lane.service.deployment,
                    rows=[
                        ReconcileRow("held-preparation-retry", 1, removed),
                        ReconcileRow("held-recovery", 1, survivor),
                    ],
                ),
                id=f"held-stale-reconcile-{uuid4()}",
                task_queue=queue,
            )
            seen: list[tuple[str, str | None]] = []

            def runs(name: str) -> int:
                """Outcomes recorded so far for the row that runs *name*."""
                return sum(1 for ran, _ in seen if ran == name)

            try:
                # Real time on purpose, as in this file's other loop tests;
                # each wait is bounded by its own 20 s timeout.
                with env.auto_time_skipping_disabled():
                    # A stale child still running skips a tick, so wait for its
                    # second failure, within six survivor runs.
                    while runs(survivor) < 6 and (
                        runs(survivor) < 3 or runs(removed) < 2
                    ):
                        seen.append(await asyncio.wait_for(outcomes.get(), timeout=20))
                    status = (await handle.describe()).status
            finally:
                await handle.terminate()

    stale = [i for i, (name, _) in enumerate(seen) if name == removed]
    fired = [i for i, (name, _) in enumerate(seen) if name == survivor]
    # Reconcile starts the removed row again after its first failure.
    assert len(stale) >= 2
    for i in stale:
        error = seen[i][1]
        assert error is not None
        assert "AttributeError" in error and removed in error
    assert all(seen[i][1] is None for i in fired)
    assert fired[-1] > stale[0]
    assert status == WorkflowExecutionStatus.RUNNING
