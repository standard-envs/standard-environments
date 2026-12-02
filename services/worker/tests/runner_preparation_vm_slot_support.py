"""A resumed no-VM preparation hold reacquires the shared durable VM ceiling."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_durability import FakeRunner, make_service
from runner_preparation_capacity_recovery_support import _held_handle

from ge_api.db.tables import JobSubmission, RunnerHandle, RunnerPreparationPolicy
from ge_api.services.runner_handles import PostgresHandleStore
from ge_api.testing import HANG_GUARD_S
from ge_core.gcp_batch.handle import GcpBatchHandle
from ge_core.ports.runner import RunStatus
from ge_core.runner_images import (
    RunnerPreparationPending,
    prepare_before_launch,
)
from ge_worker import store
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings
from ge_worker.testing import (
    select_runner_policy,
    synthetic_preparation_identity,
    synthetic_runner_request,
)


class SlotCrash(BaseException):
    """Crash after the durable claim and before an external VM is created."""


async def _rows(factory, *, quota=False):
    """Commit two no-VM holds and one replacement admitted against their vacancy."""
    ids = []
    async with factory() as session:
        for index in range(3):
            row = await store.enqueue(
                session, harbor_job_config={}, environment="gcpbatch"
            )
            row.status = RunStatus.RUNNING if index < 2 else RunStatus.PENDING
            row.workflow_run_id = f"owner-{index}"
            if index < 2:
                row.external_ref = _held_handle(row.job_id, quota=quota)
            else:
                row.wait_reason = "capacity"
                row.runner_image_workflow_id = synthetic_preparation_identity()
                row.runner_image_digest = "registry.test/ge/runner@sha256:" + "a" * 64
            ids.append(row.job_id)
        await session.commit()
        admission = make_service(
            session, FakeRunner(), WorkerSettings(max_concurrent_vms=1)
        )
        admission._services = replace(
            admission._services, runners={"gcpbatch": FakeRunner()}
        )
        admission._sessionmaker = factory
        await select_runner_policy(
            session,
            admission.deployment,
            synthetic_runner_request(),
            "registry.test/ge/runner:main",
        )
        await session.commit()
        assert await admission.admit() == [ids[2]]
    return ids


async def _cleanup(factory, ids):
    """Remove only committed rows this physical transaction test owns."""
    async with factory() as session:
        await session.execute(
            sa.delete(RunnerHandle).where(RunnerHandle.job_id.in_(ids))
        )
        await session.execute(
            sa.delete(JobSubmission).where(JobSubmission.job_id.in_(ids))
        )
        await session.execute(
            sa.delete(RunnerPreparationPolicy).where(
                RunnerPreparationPolicy.deployment == "local",
                RunnerPreparationPolicy.environment == "gcpbatch",
            )
        )
        await session.commit()


class PhaseCapacityAdapter:
    """Delegate lease serialization to the production GCP provider capability."""

    from ge_core.adapters.gcp_batch_runner import GcpBatchRunner as _Gcp

    def __init__(self, handles):
        """Share the durable handle rows across independent worker instances."""
        self.handles = handles

    def inspect_preparation_slot(self, external_ref):
        """Use the real provider's phase allocation inspection."""
        return self._Gcp.inspect_preparation_slot(external_ref)

    def claim_preparation_slot(self, external_ref, acquired_at):
        """Use the real provider's immutable slot serialization."""
        return self._Gcp.claim_preparation_slot(external_ref, acquired_at)

    async def restore_preparation_slot(self, external_ref):
        """Commit the slot claim through the same store as the production adapter."""
        typed = GcpBatchHandle.model_validate_json(external_ref)
        await self.handles.save(typed.job_id, "gcpbatch", external_ref)


def _service(factory, creates, *, crash=True):
    """Use the actual poll callback and owner fencing with an observable provider."""
    service = JobService.__new__(JobService)
    service._sessionmaker = factory
    service._settings = WorkerSettings(max_concurrent_vms=1)
    adapter = PhaseCapacityAdapter(PostgresHandleStore(factory))
    service._services = SimpleNamespace(runner_for=lambda _, kind=None: adapter)
    service._prepare_runner_image = AsyncMock(return_value=None)
    service._schedule_live_preview = lambda _: None
    service._retire_live_if_terminal = lambda *_: None

    async def phase_status(job, handle, *, session=None):
        """GCP adopts existing jobs first; this absent intended job must prepare."""
        try:
            await prepare_before_launch()
        except RunnerPreparationPending:
            return handle
        async with factory() as reader:
            durable = await reader.get(JobSubmission, job.job_id)
            typed = GcpBatchHandle.model_validate_json(durable.external_ref)
            saved = await PostgresHandleStore(factory).load(job.job_id)
            assert saved is not None
            stored = GcpBatchHandle.model_validate_json(saved)
            assert (
                stored.live().runner_preparation_slot_acquired_at
                == typed.live().runner_preparation_slot_acquired_at
            )
            creates.append(
                (
                    job.job_id,
                    getattr(typed.live(), "runner_preparation_slot_acquired_at", None),
                )
            )
        if crash:
            raise SlotCrash()
        live = typed.live().model_copy(
            update={"job_name": "new-grader", "runner_preparation_held_at": None}
        )
        return handle.model_copy(
            update={
                "external_ref": typed.model_copy(
                    update={typed.phase.value: live}
                ).model_dump_json()
            }
        )

    service._runner_status = phase_status
    return service


















