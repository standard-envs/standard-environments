"""Parity of held runner-image rows across lifecycle events."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from temporalio.service import RPCError, RPCStatusCode
from test_preparation_awaiter import (
    DIGEST,
    _deliver_looks,
    _jobs,
    _rows,
    _SignalClient,
    _verdict,
)

from ge_api.db.tables import JobSubmission
from ge_core.config import TemporalSettings
from ge_core.ports.runner import RunStatus
from ge_worker.activities import JobActivities
from ge_worker.runner_policy import preparation_identity
from ge_worker.service import JobService
from ge_worker.testing import select_runner_policy

pytest_plugins = ["test_preparation_awaiter"]


@pytest.mark.parametrize("role", ["head", "follower"])
@pytest.mark.parametrize("pinned", [False, True], ids=["unpinned", "pinned"])
@pytest.mark.parametrize(
    "event",
    ["registry_ready", "policy", "restart", "cancel", "signal_failure", "locked_ack"],
)
async def test_held_event_parity(
    lane, sessions, monkeypatch, role, pinned, event
) -> None:
    """Each event preserves the main-path result for held heads and followers."""
    lane.runner.reasons = ["gcpbatch_probe_failed: ImageResolveError: unavailable"]
    head, follower, other = await _jobs(sessions, 3)
    target = head if role == "head" else follower
    if pinned:
        inspect = lane.runner.inspect_runner_image

        async def inspect_pinned(reference=None):
            """A transient outage also holds an already pinned digest."""
            if reference is not None and any(
                reason.startswith("gcpbatch_probe_failed")
                for reason in lane.runner.reasons
            ):
                return list(lane.runner.reasons), None
            return await inspect(reference)

        lane.runner.inspect_runner_image = inspect_pinned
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
    lane.service._settings = SimpleNamespace(activity_heartbeat_seconds=120.0)
    client = _SignalClient()
    activities = JobActivities(
        lane.service, client, TemporalSettings(), host_queue=None
    )

    if event in ("registry_ready", "policy", "restart"):
        lane.runner.reasons = []
        if event == "registry_ready":
            # Consume the holds' looks, so the wake below can only be the deadline's.
            await _deliver_looks(activities, client, [head, follower])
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
            assert f"job-{head}" in client.woken
        elif event == "policy":
            reference = lane.runner.runner_image_reference + "-rotated"
            monkeypatch.setattr(
                type(lane.runner),
                "runner_image_reference",
                property(lambda _self: reference),
            )
            async with sessions() as session:
                await select_runner_policy(
                    session, lane.service.deployment, lane.request, reference
                )
                await session.commit()
            lane.service._selected_runner_policy = (
                JobService._selected_runner_policy.__get__(lane.service)
            )
            lane.service._control_lease = SimpleNamespace(
                publish_runner_policy=AsyncMock(return_value=True)
            )
            async with sessions() as session:
                await session.execute(
                    sa.update(JobSubmission)
                    .where(JobSubmission.job_id.in_([head, follower]))
                    .values(look_at=None)
                )
                await session.commit()
            await lane.service.publish_runner_policy()
            [notified] = await _rows(sessions, [head])
            assert notified.look_at is not None
        else:
            await lane.service.prepare_runner_images()
            verdict = await _verdict(sessions, lane.request.workflow_id)
            assert verdict.state == "ready" and verdict.digest == DIGEST
        assert await lane.service.prepare_wait(head, "run-1") is False
        if target != head:
            assert await lane.service.prepare_wait(target, "run-1") is False
        [row] = await _rows(sessions, [target])
        assert row.runner_image_digest == DIGEST and row.wait_reason is None
        if event == "policy":
            assert row.runner_image_workflow_id == preparation_identity(
                lane.request.workflow_id, reference
            )
        elif pinned:
            assert row.runner_image_run_id == "retained-run"
        return

    if event == "cancel":
        # Consume the holds' looks first, so none stands in for the wake below.
        await _deliver_looks(activities, client, [head, follower])
        async with sessions() as session:
            values = {"cancel_requested_at": sa.func.clock_timestamp()}
            if role == "head":
                values.update(
                    runner_image_retry_at=sa.func.now() - timedelta(seconds=1),
                    due_at=sa.func.now() - timedelta(seconds=1),
                )
            await session.execute(
                sa.update(JobSubmission)
                .where(JobSubmission.job_id == target)
                .values(**values)
            )
            await session.commit()
        lane.service._release_gateway_route = AsyncMock(return_value=True)
        lane.service._end_judge_route = AsyncMock()
        lane.service._discard_grading_retry_wrapper = AsyncMock()
        lane.service._discard_run_output = AsyncMock()
        lane.service._retire_live_if_terminal = lambda _job, _outcome: None
        await lane.service.cancel(target, "run-1")
        [row] = await _rows(sessions, [target])
        assert row.status is RunStatus.CANCELLED and row.cancel_requested_at is not None
        if pinned:
            assert row.runner_image_digest == DIGEST
            assert row.runner_image_run_id == "retained-run"
        remaining = follower if target == head else head
        if remaining == head:
            async with sessions() as session:
                await session.execute(
                    sa.update(JobSubmission)
                    .where(JobSubmission.job_id == remaining)
                    .values(
                        runner_image_retry_at=sa.func.now() - timedelta(seconds=1),
                        due_at=sa.func.now() - timedelta(seconds=1),
                    )
                )
                await session.commit()
        await activities.wake_due()
        assert client.woken == [f"job-{remaining}"]
        return

    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id.in_([head, follower, other]))
            .values(look_at=None)
        )
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == target)
            .values(look_at=sa.func.clock_timestamp())
        )
        await session.commit()
    if event == "signal_failure":
        unavailable = RPCError("offline", RPCStatusCode.UNAVAILABLE, b"")
        handle = SimpleNamespace(signal=AsyncMock(side_effect=unavailable))
        activities._client = SimpleNamespace(get_workflow_handle=lambda _id: handle)
        await activities.wake_due()
        handle.signal.assert_awaited_once()
        [row] = await _rows(sessions, [target])
        assert row.status is RunStatus.PENDING and row.wait_reason == "runner_image"
        async with sessions() as session:
            now = await session.scalar(sa.select(sa.func.clock_timestamp()))
        assert row.due_at is not None and row.due_at > now
        if pinned:
            assert row.runner_image_digest == DIGEST
        return

    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == other)
            .values(look_at=sa.func.clock_timestamp())
        )
        await session.commit()
    other_woken = asyncio.Event()

    def get_handle(workflow_id):
        """Record the unrelated job's signal."""

        async def signal(_name):
            """Notice delivery to the unrelated job."""
            if workflow_id == f"job-{other}":
                other_woken.set()

        return SimpleNamespace(signal=signal)

    activities._client = SimpleNamespace(get_workflow_handle=get_handle)
    async with sessions() as holder:
        await holder.execute(
            sa.select(JobSubmission.job_id)
            .where(JobSubmission.job_id == target)
            .with_for_update(key_share=True)
        )
        task = asyncio.create_task(activities.wake_due())
        try:
            await asyncio.wait_for(other_woken.wait(), timeout=2)
            await asyncio.wait_for(asyncio.shield(task), timeout=2)
            [row] = await _rows(sessions, [target])
            assert row.look_at is not None
        finally:
            await holder.commit()
            await asyncio.wait_for(task, timeout=10)
