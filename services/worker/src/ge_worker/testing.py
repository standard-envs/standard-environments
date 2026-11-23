"""Test support: drive `JobService` in the dispatcher's and each `JobWorkflow`'s
step order, without a Temporal server (`test_job_workflow.py` covers the wiring)."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Sequence
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobSubmission, RunnerPreparationPolicy
from ge_core.gcp_batch.handle import GcpBatchHandle, PhaseRecord
from ge_core.lanes import RUNNER_IMAGE_LANES
from ge_core.ports.runner import JobSpec, RunStatus
from ge_core.runner_images import RunnerImageRequest
from ge_worker import store
from ge_worker.runner_policy import preparation_identity
from ge_worker.service import GatewayCleanupRefused, JobService
from ge_worker.workflows.payloads import Phase

_ACTIVE = (RunStatus.PENDING, RunStatus.RUNNING)


def run_id_for(job_id: UUID) -> str:
    """The chain id a test workflow for an unowned `job_id` binds with."""
    return f"test-run-{job_id}"


def batch_handle_json(job_id: UUID, **agent: Any) -> str:
    """The `external_ref` production writes for a gcpbatch row: a typed handle as JSON.
    `agent` sets the agent phase's fields; `job_name` stays unset unless passed."""
    # Project, region and bucket stay fixed: the conftest guard checks the handle's
    # shape, not these values, and a test that needs others builds its own handle.
    typed = GcpBatchHandle(
        job_id=job_id,
        project="p",
        region="us-east1",
        bucket="b",
        agent=PhaseRecord(**agent),
    )
    return typed.model_dump_json()


def launch_ref(spec: JobSpec) -> str:
    """A fake runner's `external_ref`: a typed handle on gcpbatch, else a pid."""
    return batch_handle_json(spec.job_id) if spec.environment == "gcpbatch" else "4242"


def move_to_lane(job: JobSubmission, lane: str) -> None:
    """Move a launched test job to `lane`; gcpbatch also gets a typed handle ref."""
    # Callers launch on a local lane, then move to gcpbatch or stay local; none moves a
    # gcpbatch job off it, and a move onto gcpbatch always sets the typed ref.
    job.environment = lane
    if lane == "gcpbatch":
        job.external_ref = batch_handle_json(job.job_id)


async def bind_all(
    service: JobService, *, job_ids: Sequence[UUID] | None = None
) -> dict[UUID, str]:
    """What `dispatch_start_workflows` plus each workflow's `job_bind` achieve:
    every active row's owning chain (among `job_ids` when given), oldest first."""
    query = (
        sa.select(JobSubmission.job_id, JobSubmission.workflow_run_id)
        .where(
            JobSubmission.deployment == service.deployment,
            JobSubmission.orchestration == "temporal",
            JobSubmission.status.in_(_ACTIVE),
        )
        .order_by(JobSubmission.submitted_at)
    )
    if job_ids is not None:
        query = query.where(JobSubmission.job_id.in_(job_ids))
    async with service.sessionmaker() as session:
        rows = (await session.execute(query)).all()
        await _select_synthetic_policies(session, deployment=service.deployment)
        await session.commit()
    owners: dict[UUID, str] = {}
    for job_id, run_id in rows:
        owner = run_id or run_id_for(job_id)
        if run_id is None:
            await service.bind(job_id, owner)
        owners[job_id] = owner
    return owners


async def _each(
    service: JobService, owners: dict[UUID, str], phase: Phase
) -> list[UUID]:
    return [
        job_id
        for job_id, run_id in owners.items()
        if (await service.job_state(job_id, run_id)).phase is phase
    ]


async def drive(service: JobService, *, concurrent_launches: bool = False) -> int:
    """One pass, in the order the retired tick ran its lanes; returns steps run."""
    touched = 0
    # A refused release is the cleanup workflow's wait to answer, not a failed drive.
    with contextlib.suppress(GatewayCleanupRefused):
        touched += await service.run_gateway_cleanup()
    touched += await service.recover_image_build_progress()
    owners = await bind_all(service)
    for job_id in await _each(service, owners, Phase.CANCEL):
        await service.cancel(job_id, owners[job_id])
        touched += 1
    for job_id in await _each(service, owners, Phase.TERMINALIZE):
        await service.terminalize(job_id, owners[job_id])
        touched += 1
    touched += await service.sweep_automatic_retries()
    # A reservation from an earlier pass is recovered, never relaunched blind.
    for job_id in await _each(service, owners, Phase.LAUNCH):
        await service.recover_launch(job_id, owners[job_id])
        touched += 1
    owners = await bind_all(service)
    for job_id in await _each(service, owners, Phase.PREPARE):
        while (await service.job_state(job_id, owners[job_id])).phase is Phase.PREPARE:
            if await service.prepare(job_id, owners[job_id]) is not None:
                break
            async with service.sessionmaker() as session:
                await _mark_prepared(session, job_id)
                await session.commit()
    for job_id in await _each(service, owners, Phase.ADMIT):
        await service.mark_waiting(job_id, owners[job_id])
    admitted = await service.admit()
    launches = [service.launch(job_id, owners[job_id]) for job_id in admitted]
    if concurrent_launches:
        await asyncio.gather(*launches)
    else:
        for launch in launches:
            await launch
    touched += len(admitted)
    await service.reconcile_remote_lanes()
    for job_id in await _each(service, owners, Phase.POLL):
        await service.poll_once(job_id, owners[job_id])
        touched += 1
    return touched


def synthetic_runner_request(provider: str = "gcpbatch") -> RunnerImageRequest:
    """Freeze the same configured authority exposed by synthetic VM adapters."""
    return RunnerImageRequest(
        provider, "registry.test/ge/runner", "a" * 16, "b" * 40, "c" * 64
    )


async def select_runner_policy(
    session: AsyncSession,
    deployment: str,
    request: RunnerImageRequest,
    reference: str,
) -> None:
    """Record the synthetic controller policy before worker activities."""
    await session.merge(
        RunnerPreparationPolicy(
            deployment=deployment,
            environment=request.provider,
            preparation_identity=preparation_identity(request.workflow_id, reference),
            request_workflow_id=request.workflow_id,
            configured_reference=reference,
        )
    )
    await session.flush()


def synthetic_preparation_identity(provider: str = "gcpbatch") -> str:
    """Name the full configured pointer used by synthetic VM completion fixtures."""
    request = synthetic_runner_request(provider)
    return preparation_identity(request.workflow_id, request.repository + ":main")


async def _select_synthetic_policies(
    session: AsyncSession,
    *,
    deployment: str | None = None,
) -> None:
    """Select initial synthetic VM policy without replacing existing policy."""
    query = (
        sa.select(JobSubmission.deployment, JobSubmission.environment)
        .where(
            JobSubmission.environment.in_(RUNNER_IMAGE_LANES),
            JobSubmission.status.in_(_ACTIVE),
        )
        .distinct()
    )
    if deployment is not None:
        query = query.where(JobSubmission.deployment == deployment)
    for chosen_deployment, environment in (await session.execute(query)).all():
        if (
            await session.get(RunnerPreparationPolicy, (chosen_deployment, environment))
            is None
        ):
            request = synthetic_runner_request(environment)
            await select_runner_policy(
                session, chosen_deployment, request, request.repository + ":main"
            )


async def _mark_prepared(session: AsyncSession, job_id: UUID | None = None) -> None:
    """Give synthetic VM runners the completion proof their fake prepare omits."""
    await _select_synthetic_policies(session)
    for environment in RUNNER_IMAGE_LANES:
        conditions = [
            JobSubmission.environment == environment,
            JobSubmission.status == RunStatus.PENDING,
            JobSubmission.wait_reason.is_(None),
            JobSubmission.runner_image_workflow_id.is_(None),
        ]
        if job_id is not None:
            conditions.append(JobSubmission.job_id == job_id)
        await session.execute(
            sa.update(JobSubmission)
            .where(*conditions)
            .values(
                runner_image_workflow_id=synthetic_preparation_identity(environment),
                runner_image_digest="registry.test/ge/runner@sha256:" + "a" * 64,
                runner_image_started_at=None,
                runner_image_error=None,
            )
            .execution_options(synchronize_session="fetch")
        )


async def make_admissible(session: AsyncSession) -> None:
    """Every unheld PENDING row as its workflow leaves it: owned and waiting."""
    await _mark_prepared(session)
    await session.execute(
        sa.update(JobSubmission)
        .where(
            JobSubmission.orchestration == "temporal",
            JobSubmission.status == RunStatus.PENDING,
            JobSubmission.wait_reason.is_(None),
        )
        .values(
            workflow_run_id=sa.func.coalesce(
                JobSubmission.workflow_run_id,
                sa.literal("test-run-") + sa.cast(JobSubmission.job_id, sa.Text),
            ),
            wait_reason="capacity",
        )
        .execution_options(synchronize_session="fetch")
    )
    await session.flush()


async def claim(session: AsyncSession, **kwargs: Any) -> JobSubmission | None:
    """`store.claim` over rows in the shape a waiting workflow leaves them."""
    await make_admissible(session)
    return await store.claim(session, **kwargs)


async def launch_next(
    service: JobService,
    session: AsyncSession,
    *,
    job_ids: Sequence[UUID] | None = None,
) -> JobSubmission | None:
    """Admit the oldest waiting row this worker serves, among `job_ids` when given
    (setup then touches only those rows), and launch it."""
    await session.commit()
    if not await service._runner_ready():
        return None
    owners = await bind_all(service, job_ids=job_ids)
    for job_id, run_id in owners.items():
        await service.mark_waiting(job_id, run_id)
    job = await store.claim(
        session,
        kinds=service._settings.kinds,
        environments=service._served_environments(),
        job_ids=job_ids,
    )
    if job is None:
        return None
    await session.commit()
    assert job.workflow_run_id is not None
    return await service.claim_and_launch(
        session, claimed_job=job, run_id=job.workflow_run_id
    )


__all__ = [
    "bind_all",
    "claim",
    "drive",
    "launch_next",
    "make_admissible",
    "run_id_for",
]
