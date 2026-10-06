"""Preparation waits free VM capacity and preserve failure before cancellation."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_durability import FakeRunner, make_service
from test_run_group_concurrency import _seed_capped_group

from ge_api.db.tables import JobSubmission
from ge_core.gcp_batch.handle import BatchPhase, GcpBatchHandle, PhaseRecord
from ge_core.ports.runner import RunHandle, RunStatus
from ge_core.runner_images import RunnerPreparationFailed, prepare_before_launch
from ge_worker import store
from ge_worker.service import JobService, PollOutcome
from ge_worker.settings import WorkerSettings
from ge_worker.testing import (
    select_runner_policy,
    synthetic_preparation_identity,
    synthetic_runner_request,
)


def _held_handle(
    job_id: UUID,
    *,
    phase: BatchPhase = BatchPhase.GRADER,
    quota: bool = False,
    job_name: str | None = None,
    reservation: str | None = None,
    reservation_state: str | None = None,
) -> str:
    """Write the durable no-allocation phase hold produced by GCP preparation."""
    live = PhaseRecord(
        runner_preparation_held_at=datetime.now(UTC),
        quota_held_at=datetime.now(UTC) if quota else None,
        job_name=job_name,
        reservation=reservation,
        reservation_state=reservation_state,
    )
    return GcpBatchHandle(
        job_id=job_id,
        project="p",
        region="us-east1",
        bucket="b",
        phase=phase,
        agent=live
        if phase is BatchPhase.AGENT
        else PhaseRecord(job_name="old-agent", state="SUCCEEDED"),
        grader=live if phase is BatchPhase.GRADER else None,
    ).model_dump_json()


@pytest.mark.parametrize("phase", [BatchPhase.AGENT, BatchPhase.GRADER])
@pytest.mark.parametrize("quota", [False, True])
async def test_no_vm_preparation_hold_frees_capacity_but_keeps_its_group_cap(
    session, users, phase, quota
):
    """Another contributor can claim the free VM while held siblings stay capped."""
    _, siblings = await _seed_capped_group(
        session, submitted_by=users["contributor"], max_concurrency=1, count=2
    )
    held, sibling = siblings
    held.status = RunStatus.RUNNING
    held.external_ref = _held_handle(held.job_id, phase=phase, quota=quota)
    others = []
    for index in range(2):
        other = await store.enqueue(
            session,
            harbor_job_config={"jobs": []},
            environment="gcpbatch",
            submitted_by=users["reviewer"],
        )
        # One transaction gives both rows the same now(); order them explicitly.
        other.available_at = datetime.now(UTC) - timedelta(minutes=2 - index)
        other.workflow_run_id = f"other-owner-{index}"
        other.wait_reason = "capacity"
        other.runner_image_workflow_id = synthetic_preparation_identity()
        other.runner_image_digest = "registry.test/ge/runner@sha256:" + "a" * 64
        others.append(other)
    other, next_other = others
    service = make_service(
        session,
        FakeRunner(),
        WorkerSettings(max_concurrent_vms=1, max_launches_per_tick=2),
    )
    service._services = replace(service._services, runners={"gcpbatch": FakeRunner()})
    await select_runner_policy(
        session,
        service.deployment,
        synthetic_runner_request(),
        "registry.test/ge/runner:main",
    )
    await session.flush()
    assert await service.admit() == [other.job_id]
    assert sibling.status is RunStatus.PENDING
    from ge_worker.run_group_concurrency import run_group_concurrency_for_tick

    group = await run_group_concurrency_for_tick(session)
    assert sibling.job_id in group.blocked_job_ids
    assert next_other.status is RunStatus.PENDING
    assert held.status is RunStatus.RUNNING
    assert await service.admit() == []
    assert await store.running_count(session, environments=["gcpbatch"]) == 2


@pytest.mark.parametrize(
    "job_name,reservation,reservation_state",
    [
        ("live-grader", None, None),
        (None, "projects/p/zones/z/reservations/held", "held"),
        (None, None, "held"),
        (None, None, "consumed"),
    ],
)
async def test_preparation_marker_cannot_deduct_live_vm_or_unreleased_reservation(
    session, users, job_name, reservation, reservation_state
):
    """An allocation or uncertain reservation continues to occupy the shared cap."""
    held = await store.enqueue(session, harbor_job_config={}, environment="gcpbatch")
    held.status = RunStatus.RUNNING
    held.external_ref = _held_handle(
        held.job_id,
        quota=True,
        job_name=job_name,
        reservation=reservation,
        reservation_state=reservation_state,
    )
    pending = await store.enqueue(session, harbor_job_config={}, environment="gcpbatch")
    pending.workflow_run_id = "pending-owner"
    pending.wait_reason = "capacity"
    pending.runner_image_workflow_id = synthetic_preparation_identity()
    pending.runner_image_digest = "registry.test/ge/runner@sha256:" + "a" * 64
    service = make_service(session, FakeRunner(), WorkerSettings(max_concurrent_vms=1))
    service._services = replace(service._services, runners={"gcpbatch": FakeRunner()})
    await select_runner_policy(
        session,
        service.deployment,
        synthetic_runner_request(),
        "registry.test/ge/runner:main",
    )
    await session.flush()
    assert await service.admit() == []
    assert pending.status is RunStatus.PENDING


class _CrashAfterProviderCancellation(BaseException):
    """Stop the activity between the external side effect and its next DB commit."""


def _polling_service(factory):
    """Exercise actual polling and owned-session fencing without external services."""
    service = JobService.__new__(JobService)
    service._sessionmaker = factory
    service._preview_outputs = {}
    service._schedule_live_preview = lambda _: None
    service._retire_live_if_terminal = lambda *_: None
    service._prepare_runner_image = AsyncMock(
        side_effect=RunnerPreparationFailed("build refused permanently")
    )

    async def phase_status(_, handle, *, session=None):
        """Enter the real worker preparation callback at a GCP phase boundary."""
        await prepare_before_launch()
        raise AssertionError("failed preparation reached launch")

    service._runner_status = phase_status
    return service


async def _running_row(factory):
    """Commit a launched GCP row in the shape a following poll activity reads."""
    async with factory() as session:
        row = await store.enqueue(session, harbor_job_config={}, environment="gcpbatch")
        row.status = RunStatus.RUNNING
        row.workflow_run_id = "original-owner"
        row.external_ref = _held_handle(row.job_id)
        await session.commit()
        return row.job_id


async def test_preparation_failure_survives_crash_after_provider_cancellation(engine):
    """A fresh worker sees the cause even when the provider already says CANCELLED."""
    factory = async_sessionmaker(engine, expire_on_commit=False)
    job_id = await _running_row(factory)
    service = _polling_service(factory)
    observed = []
    provider_cancelled = [False]

    async def cancel_after_checkpoint(_, handle, *, session=None):
        """Read the committed cause, then simulate provider cancellation and a crash."""
        async with factory() as reader:
            observed.append(
                (await reader.get(JobSubmission, job_id)).runner_image_error
            )
        provider_cancelled[0] = True
        raise _CrashAfterProviderCancellation()

    service._runner_cancel = cancel_after_checkpoint
    try:
        with pytest.raises(_CrashAfterProviderCancellation):
            await service.poll_once(job_id, "original-owner")
        assert provider_cancelled == [True]
        assert observed == ["build refused permanently"]
        async with factory() as reader:
            persisted = await reader.get(JobSubmission, job_id)
            assert persisted.runner_image_error == "build refused permanently"
            assert persisted.status is RunStatus.RUNNING
        recovered = _polling_service(factory)
        recovered._runner_status = AsyncMock(
            return_value=RunHandle(job_id=job_id, status=RunStatus.CANCELLED)
        )
        recovered._claim_and_finish_observed_terminal = AsyncMock(
            return_value=PollOutcome(job_id=job_id, status=RunStatus.FAILED)
        )
        assert not await recovered.poll_once(job_id, "original-owner")
        stopped = recovered._claim_and_finish_observed_terminal.await_args.args[-1]
        assert stopped.status is RunStatus.FAILED
        assert stopped.error == "build refused permanently"
        assert stopped.failure_reason == "runner_image_preparation_failed"
        assert stopped.failure_retryable is False
    finally:
        async with factory() as cleanup:
            await cleanup.execute(
                sa.delete(JobSubmission).where(JobSubmission.job_id == job_id)
            )
            await cleanup.commit()


async def test_checkpointed_preparation_failure_refuses_cancel_after_ownership_loss(
    engine,
):
    """A replacement chain taking over after the checkpoint fences the side effect."""
    factory = async_sessionmaker(engine, expire_on_commit=False)
    job_id = await _running_row(factory)
    service = _polling_service(factory)
    original_relock = service._relock_owned

    async def takeover_before_relock(session, row_id, owner):
        """Replace ownership in a real transaction before the activity re-locks."""
        async with factory() as replacement:
            row = await replacement.get(JobSubmission, row_id)
            row.workflow_run_id = "replacement-owner"
            await replacement.commit()
        return await original_relock(session, row_id, owner)

    service._relock_owned = takeover_before_relock
    service._runner_cancel = AsyncMock(
        return_value=RunHandle(job_id=job_id, status=RunStatus.RUNNING)
    )
    try:
        assert not await service.poll_once(job_id, "original-owner")
        service._runner_cancel.assert_not_awaited()
        async with factory() as reader:
            row = await reader.get(JobSubmission, job_id)
            assert row.workflow_run_id == "replacement-owner"
            assert row.runner_image_error == "build refused permanently"
    finally:
        async with factory() as cleanup:
            await cleanup.execute(
                sa.delete(JobSubmission).where(JobSubmission.job_id == job_id)
            )
            await cleanup.commit()


async def test_preparation_failure_checkpoint_rejects_a_stale_owning_chain(engine):
    """The owned-session commit fence rolls back stale cause before cancellation."""
    factory = async_sessionmaker(engine, expire_on_commit=False)
    job_id = await _running_row(factory)
    service = _polling_service(factory)

    async def lose_owner_during_preparation(*_):
        """Change the durable owner while the original activity checks preparation."""
        async with factory() as replacement:
            row = await replacement.get(JobSubmission, job_id)
            row.workflow_run_id = "replacement-owner"
            await replacement.commit()
        raise RunnerPreparationFailed("build refused permanently")

    service._prepare_runner_image = lose_owner_during_preparation
    service._runner_cancel = AsyncMock(
        return_value=RunHandle(job_id=job_id, status=RunStatus.RUNNING)
    )
    try:
        with pytest.raises(store.StaleRun):
            await service.poll_once(job_id, "original-owner")
        service._runner_cancel.assert_not_awaited()
        async with factory() as reader:
            row = await reader.get(JobSubmission, job_id)
            assert row.workflow_run_id == "replacement-owner"
            assert row.runner_image_error is None
    finally:
        async with factory() as cleanup:
            await cleanup.execute(
                sa.delete(JobSubmission).where(JobSubmission.job_id == job_id)
            )
            await cleanup.commit()


async def test_provider_cancellation_without_preparation_error_stays_cancelled(engine):
    """The durable preparation cause is required before reclassifying cancellation."""
    factory = async_sessionmaker(engine, expire_on_commit=False)
    job_id = await _running_row(factory)
    service = _polling_service(factory)
    service._runner_status = AsyncMock(
        return_value=RunHandle(job_id=job_id, status=RunStatus.CANCELLED)
    )
    service._claim_and_finish_observed_terminal = AsyncMock(
        return_value=PollOutcome(job_id=job_id, status=RunStatus.CANCELLED)
    )
    try:
        assert not await service.poll_once(job_id, "original-owner")
        stopped = service._claim_and_finish_observed_terminal.await_args.args[-1]
        assert stopped.status is RunStatus.CANCELLED
        assert stopped.failure_reason is None
    finally:
        async with factory() as cleanup:
            await cleanup.execute(
                sa.delete(JobSubmission).where(JobSubmission.job_id == job_id)
            )
            await cleanup.commit()
