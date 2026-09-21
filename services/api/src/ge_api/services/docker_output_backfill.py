"""457: ship an already-finished docker job's on-disk folder to the CAS bucket for
jobs whose worker never ran the upload (an older build, or a crash mid-cleanup)."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from ge_api.db.tables import JobProviderPhase, JobSubmission
from ge_api.services.run_outputs import (
    LOCAL_SHIP_LANES,
    LOCAL_SHIP_PHASE,
    local_run_folder,
    record_shipped,
    ship_run_folder,
)
from ge_core.ports.runner import RunStatus
from ge_core.ports.storage import ObjectStorage

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class DockerOutputBackfillReport:
    considered: int = 0
    uploaded_job_ids: list[UUID] = field(default_factory=list)
    #: Already has a recorded digest, or no folder left on this host.
    skipped_job_ids: list[UUID] = field(default_factory=list)
    failed_job_ids: list[UUID] = field(default_factory=list)


async def backfill_docker_run_outputs(
    session: AsyncSession,
    storage: ObjectStorage,
    *,
    job_id: UUID | None = None,
    limit: int | None = None,
    dry_run: bool = False,
) -> DockerOutputBackfillReport:
    """Finished docker jobs with a run folder on this host and no `grader` phase
    row. It never deletes a local folder."""
    shipped_already = sa.exists().where(
        JobProviderPhase.job_id == JobSubmission.job_id,
        JobProviderPhase.phase == LOCAL_SHIP_PHASE,
        JobProviderPhase.output_digest.is_not(None),
    )
    query = (
        sa.select(JobSubmission)
        .options(selectinload(JobSubmission.provider_phases))
        .where(
            JobSubmission.environment.in_(LOCAL_SHIP_LANES),
            JobSubmission.status.in_(
                (RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED)
            ),
            JobSubmission.output_dir.is_not(None),
            ~shipped_already,
        )
        .order_by(JobSubmission.job_id)
    )
    if job_id is not None:
        query = query.where(JobSubmission.job_id == job_id)
    if limit is not None:
        query = query.limit(limit)
    considered = 0
    uploaded: list[UUID] = []
    skipped: list[UUID] = []
    failed: list[UUID] = []
    for job in list(await session.scalars(query)):
        considered += 1
        job_dir = local_run_folder(job)
        if job_dir is None or not job_dir.is_dir():
            skipped.append(job.job_id)
            continue
        if dry_run:
            uploaded.append(job.job_id)
            continue
        try:
            shipped = await ship_run_folder(job, storage)
        except Exception as exc:  # noqa: BLE001 -- one bad tree must not sink the pass
            logger.warning("docker output backfill failed for %s (%s)", job.job_id, exc)
            failed.append(job.job_id)
            continue
        if shipped is None:
            skipped.append(
                job.job_id
            )  # the folder went between the check and the upload
            continue
        record_shipped(job, shipped)
        # One commit a job: a late failure must not unrecord trees already uploaded.
        await session.commit()
        uploaded.append(job.job_id)
    return DockerOutputBackfillReport(
        considered=considered,
        uploaded_job_ids=uploaded,
        skipped_job_ids=skipped,
        failed_job_ids=failed,
    )
