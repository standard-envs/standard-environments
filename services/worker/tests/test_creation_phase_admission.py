"""Phased creation runners spend only their owned, durable VM reservation."""

import asyncio
from copy import copy
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from test_durability import FakeRunner
from test_skill2env_worker_feedback import case as case

from ge_api.db.tables import JobSubmission, User
from ge_core.config import RunnerEnvironment
from ge_core.plugins.skill2env.contracts import GENERATION_KIND
from ge_core.ports.runner import JobSpec, RunStatus
from ge_core.runner_images import RunnerPreparationFailed, RunnerPreparationPending
from ge_worker import store


class PhaseRunner(FakeRunner):
    """Observe launch authority at the same optional port as the GCP adapter."""

    def __init__(self):
        """Share launch observations across the worker's job-local copies."""
        super().__init__()
        self.admission = AsyncMock()

    def for_phase_admission(self, admit):
        """Bind only this operation, preserving the shared runner's authority."""
        bound = copy(self)
        bound.admission = admit
        return bound

    async def submit(self, spec):
        """Request authority immediately before recording a synthetic VM launch."""
        await self.admission(spec.job_id)
        return await super().submit(spec)


async def bound_runner(case):
    """Resolve a persisted claimed job through the production worker dispatcher."""
    root = PhaseRunner()
    case.service._services = replace(
        case.service._services, kind_runners={GENERATION_KIND: root}
    )
    async with case.factory() as session:
        job = await session.get(JobSubmission, case.job_id)
        runner = case.service._runner_for(job)
    return root, runner, JobSpec(job_id=case.job_id, harbor_job_config={})


async def test_phase_binding_preserves_the_single_committed_vm_slot(case):
    """Both sequential phases reuse the claimed row without charging another attempt."""
    root, runner, spec = await bound_runner(case)
    assert runner is not root
    await runner.submit(spec)
    await runner.submit(spec)
    assert len(root.submissions) == 2
    root.admission.assert_not_awaited()
    async with case.factory() as session:
        job = await session.get(JobSubmission, case.job_id)
        assert await store.running_count(session, environments=["gcpbatch"]) == 1
        assert job.attempts == job.max_attempts == 1


@pytest.mark.parametrize(
    "change",
    [
        {"workflow_run_id": "replacement-owner"},
        {"cancel_requested_at": datetime(2026, 10, 4, tzinfo=UTC)},
        {"terminal_status": RunStatus.SUCCEEDED},
        {"status": RunStatus.PENDING},
        {"kind": "harbor_run"},
        {"environment": "docker"},
    ],
)
async def test_stale_or_cancelled_phase_never_launches_a_vm(case, change):
    """A fresh connection's cancellation or ownership change revokes authority."""
    root, runner, spec = await bound_runner(case)
    async with case.factory() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == case.job_id)
            .values(**change)
        )
        await session.commit()
    with pytest.raises(store.StaleRun):
        await runner.submit(spec)
    assert root.submissions == []


async def test_phase_counts_other_deployments_against_shared_vm_ceiling(case):
    """Another lane's committed VM reservation prevents a launch after cap reduction."""
    root, runner, spec = await bound_runner(case)
    case.service._settings.max_concurrent_vms = 1
    async with case.factory() as session:
        session.add(
            JobSubmission(
                submitted_by="dev-contributor",
                environment="gcpbatch",
                kind="harbor_run",
                status=RunStatus.RUNNING,
                deployment="another-deployment",
                workflow_run_id="other-owner",
                harbor_job_config={},
            )
        )
        await session.commit()
    with pytest.raises(RunnerPreparationPending):
        await runner.submit(spec)
    assert root.submissions == []


async def test_readiness_binding_cannot_grant_launch_authority(case):
    """An unclaimed readiness probe never substitutes for a durable reservation."""
    root = PhaseRunner()
    probe = case.service._phase_admitted_runner(root)
    with pytest.raises(store.StaleRun):
        await probe.submit(JobSpec(job_id=case.job_id, harbor_job_config={}))
    assert root.submissions == []


async def test_bound_reservation_cannot_authorize_another_job(case):
    """A job-local adapter never lends its slot to a different job identifier."""
    root, runner, spec = await bound_runner(case)
    with pytest.raises(store.StaleRun):
        await runner.submit(spec.model_copy(update={"job_id": uuid4()}))
    assert root.submissions == []


async def test_disabled_vm_lane_refuses_the_next_phase(case):
    """Removing the GCP lane revokes even a still-owned reservation."""
    root, runner, spec = await bound_runner(case)
    case.service._services.settings.runner.allowed_lanes = frozenset(
        {RunnerEnvironment.DOCKER}
    )
    with pytest.raises(RunnerPreparationFailed, match="only on docker"):
        await runner.submit(spec)
    assert root.submissions == []


async def test_suspended_owner_cannot_launch_another_phase(case):
    """A durable account suspension is checked again at the VM boundary."""
    root, runner, spec = await bound_runner(case)
    async with case.factory() as session:
        await session.execute(
            sa.update(User)
            .where(User.user_id == "dev-contributor")
            .values(is_active=False)
        )
        await session.commit()
    with pytest.raises(RunnerPreparationFailed, match="inactive"):
        await runner.submit(spec)
    assert root.submissions == []


async def test_phase_admission_borrows_the_locked_launch_session(case):
    """A launch borrows its locked session instead of acquiring a second connection."""
    root = PhaseRunner()
    case.service._services = replace(
        case.service._services, kind_runners={GENERATION_KIND: root}
    )
    async with case.factory() as session:
        job = await session.scalar(
            sa.select(JobSubmission)
            .where(JobSubmission.job_id == case.job_id)
            .with_for_update()
        )
        runner = case.service._runner_for(job, session=session)
        await asyncio.wait_for(
            runner.submit(JobSpec(job_id=case.job_id, harbor_job_config={})), 3
        )
        assert len(root.submissions) == 1


@pytest.mark.parametrize("unavailable", [False, True])
async def test_creation_runner_is_not_probed_without_waiting_work(
    case, caplog, unavailable
):
    """An idle creation tool makes no readiness call and emits no warning."""
    root = PhaseRunner()
    root.ensure_ready = AsyncMock(
        side_effect=RuntimeError("unused conversion runner") if unavailable else None
    )
    case.service._services = replace(
        case.service._services, kind_runners={GENERATION_KIND: root}
    )
    assert await case.service.admit() == []
    root.ensure_ready.assert_not_awaited()
    assert not any(
        "creation runner" in record.getMessage() for record in caplog.records
    )
