"""Drive `JobService` the way the dispatcher and each `JobWorkflow` do, in one pass.

Tests assert on rows, so they need the step order, not a Temporal server; the
workflow wiring itself is covered in `test_job_workflow.py`."""

from __future__ import annotations

from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobSubmission
from ge_core.ports.runner import RunStatus
from ge_worker import store
from ge_worker.service import JobService
from ge_worker.workflows.payloads import Phase

_ACTIVE = (RunStatus.PENDING, RunStatus.RUNNING)


def run_id_for(job_id: UUID) -> str:
    """The chain id a test workflow for `job_id` binds with."""
    return f"test-run-{job_id}"


async def bind_all(service: JobService) -> list[UUID]:
    """What `dispatch_start_workflows` plus each workflow's `job_bind` achieve."""
    async with service.sessionmaker() as session:
        job_ids = list(
            await session.scalars(
                sa.select(JobSubmission.job_id)
                .where(
                    JobSubmission.orchestration == "temporal",
                    JobSubmission.status.in_(_ACTIVE),
                    sa.or_(
                        JobSubmission.workflow_run_id.is_(None),
                        JobSubmission.workflow_run_id.like("test-run-%"),
                    ),
                )
                .order_by(JobSubmission.submitted_at)
            )
        )
    for job_id in job_ids:
        await service.bind(job_id, run_id_for(job_id))
    return job_ids


async def _phase(service: JobService, job_id: UUID) -> Phase:
    return (await service.job_state(job_id, run_id_for(job_id))).phase


async def _each(service: JobService, job_ids: list[UUID], phase: Phase) -> list[UUID]:
    return [job_id for job_id in job_ids if await _phase(service, job_id) is phase]


async def drive(service: JobService) -> int:
    """One pass, in the order the retired tick ran its lanes; returns steps run."""
    touched = 0
    await service.sweep_gateway_routes()
    await service.purge_log_contexts()
    await service.refresh_credentials()
    await service.index_task_runtime()
    await service.recover_image_build_progress()
    job_ids = await bind_all(service)
    for job_id in await _each(service, job_ids, Phase.CANCEL):
        await service.cancel(job_id, run_id_for(job_id))
        touched += 1
    for job_id in await _each(service, job_ids, Phase.TERMINALIZE):
        await service.terminalize(job_id, run_id_for(job_id))
        touched += 1
    await service.sweep_automatic_retries()
    # A reservation from an earlier pass is recovered, never relaunched blind.
    for job_id in await _each(service, job_ids, Phase.LAUNCH):
        await service.recover_launch(job_id, run_id_for(job_id))
        touched += 1
    job_ids = await bind_all(service)
    for job_id in await _each(service, job_ids, Phase.PREPARE):
        await service.prepare(job_id, run_id_for(job_id))
    for job_id in await _each(service, job_ids, Phase.ADMIT):
        await service.mark_waiting(job_id, run_id_for(job_id))
    admitted = await service.admit()
    for job_id in admitted:
        await service.launch(job_id, run_id_for(job_id))
        touched += 1
    await service.reconcile_remote_lanes()
    for job_id in await _each(service, job_ids, Phase.POLL):
        if job_id not in admitted:
            await service.poll_once(job_id, run_id_for(job_id))
            touched += 1
    await service.sweep_live_previews()
    return touched


async def launch_next(
    service: JobService, session: AsyncSession
) -> JobSubmission | None:
    """Admit the oldest waiting row this worker serves and launch it."""
    await session.commit()
    for job_id in await bind_all(service):
        await service.mark_waiting(job_id, run_id_for(job_id))
    job = await store.claim(
        session,
        kinds=service._settings.kinds,
        environments=service._served_environments(),
    )
    if job is None:
        return None
    await session.commit()
    return await service.claim_and_launch(session, claimed_job=job)


__all__ = ["bind_all", "drive", "launch_next", "run_id_for"]
