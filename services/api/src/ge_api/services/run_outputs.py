"""Where a job's finished output lives when this host's disk does not hold it (445).

A batch lane ships each phase's output tree to the lane's bucket and records the
tree's digest on `job_provider_phases`; the bucket is the record, the disk a cache.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobProviderPhase, JobSubmission
from ge_core.bundle import bundle_path
from ge_core.ports.storage import ObjectStorage

#: environment -> read-side storage of that lane's output bucket, or None.
LaneOutputStorage = Callable[[str], Awaitable[ObjectStorage | None]]

#: A phase tree holds Harbor's job directory here (`LOCAL_JOBS_SUBDIR`).
_JOBS_SUBDIR = "jobs"
#: The grader tree is the finished result; an agent-only job has just the agent's.
_PHASE_ORDER = ("grader", "agent")


@dataclass(frozen=True, slots=True)
class JobOutputReference:
    """What `resolve_retained_output_lease` needs, plus where inside the
    recovered tree the job's own output directory sits."""

    reference: str
    storage: ObjectStorage | None
    subpath: PurePosixPath | None = None

    def locate(self, recovered: Path) -> Path:
        return recovered / self.subpath if self.subpath is not None else recovered


def _populated(path: Path) -> bool:
    try:
        return path.is_dir() and any(path.iterdir())
    except OSError:
        return False


async def job_output_reference(
    session: AsyncSession,
    job: JobSubmission,
    *,
    default_storage: ObjectStorage | None,
    artifact_cache_root: Path | None,
    lane_output_storage: LaneOutputStorage | None,
) -> JobOutputReference | None:
    """The local tree while this host still has it, else the shipped phase tree."""
    if job.output_dir is None:
        return None
    local = JobOutputReference(job.output_dir, default_storage)
    if (
        artifact_cache_root is None
        or lane_output_storage is None
        or _populated(Path(job.output_dir))
    ):
        return local
    digests = dict(
        (
            await session.execute(
                sa.select(JobProviderPhase.phase, JobProviderPhase.output_digest).where(
                    JobProviderPhase.job_id == job.job_id,
                    JobProviderPhase.output_digest.is_not(None),
                )
            )
        )
        .tuples()
        .all()
    )
    digest = next((digests[phase] for phase in _PHASE_ORDER if phase in digests), None)
    if digest is None:
        return local
    storage = await lane_output_storage(job.environment)
    if storage is None:
        return local
    return JobOutputReference(
        str(bundle_path(artifact_cache_root, digest)),
        storage,
        PurePosixPath(_JOBS_SUBDIR) / str(job.job_id),
    )
