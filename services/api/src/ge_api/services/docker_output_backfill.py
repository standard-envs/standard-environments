"""457: ship an already-finished docker job's on-disk folder to the CAS bucket for
jobs whose worker never ran the upload (an older build, or a crash mid-cleanup)."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobProviderPhase, JobSubmission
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
    """Finished docker jobs with a folder on this host and no `grader` phase row.

    Never deletes a local folder -- that is a separate, asked-for step once the
    principal has reviewed what this uploaded.
    """
    query = (
        sa.select(JobSubmission)
        .where(
            JobSubmission.environment == "docker",
            JobSubmission.status.in_(
                (RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED)
            ),
            JobSubmission.output_dir.is_not(None),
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
    for job in await session.scalars(query):
        considered += 1
        row = await session.scalar(
            sa.select(JobProviderPhase).where(
                JobProviderPhase.job_id == job.job_id,
                JobProviderPhase.phase == "grader",
            )
        )
        if row is not None and row.output_digest:
            skipped.append(job.job_id)
            continue
        assert job.output_dir is not None
        job_dir = Path(job.output_dir).parent.parent
        if not job_dir.is_dir():
            skipped.append(job.job_id)
            continue
        if dry_run:
            uploaded.append(job.job_id)
            continue
        try:
            stored = await storage.put_dir_layered(job_dir)
            if not await storage.exists(stored.digest):
                raise RuntimeError("uploaded docker output tree not confirmed")
        except Exception as exc:  # noqa: BLE001 -- one bad tree must not sink the pass
            logger.warning("docker output backfill failed for %s (%s)", job.job_id, exc)
            failed.append(job.job_id)
            continue
        if row is None:
            row = JobProviderPhase(job_id=job.job_id, phase="grader", provider="docker")
            session.add(row)
        row.provider = "docker"
        row.external_job_name = str(job.job_id)
        row.output_digest = stored.digest
        uploaded.append(job.job_id)
    return DockerOutputBackfillReport(
        considered=considered,
        uploaded_job_ids=uploaded,
        skipped_job_ids=skipped,
        failed_job_ids=failed,
    )
