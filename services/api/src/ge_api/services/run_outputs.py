"""445: where a job's finished output lives when this host's disk lacks it. A batch
lane ships each phase tree to its bucket by digest; the bucket is the record."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobProviderPhase, JobSubmission
from ge_core.bundle import bundle_path
from ge_core.ports.storage import ObjectStorage

#: (job, phase) -> read-side storage of that phase's output bucket, or None.
#: The caller owns the handle and closes it (`job_logs.phase_storage` opens one).
LaneOutputStorage = Callable[[JobSubmission, str], Awaitable[ObjectStorage | None]]


class LaneOutputUnavailable(RuntimeError):
    """The job's shipped tree exists but this deployment cannot open its bucket
    (another estate after a migration); never the same as "no such trial"."""


#: A phase tree holds Harbor's job directory here (`LOCAL_JOBS_SUBDIR`).
_JOBS_SUBDIR = "jobs"
#: The grader tree is the finished result; an agent-only job has just the agent's.
_PHASE_ORDER = ("grader", "agent")


def phase_output_digests(
    job: JobSubmission, phases: Iterable[JobProviderPhase | tuple[str, str | None]]
) -> dict[str, str | None]:
    """Each phase's shipped-tree digest: the ingested row, else the runner's own
    handle, which carries it before (or without) an ingest."""
    digests: dict[str, str | None] = {}
    for phase in phases:
        name, digest = (
            phase if isinstance(phase, tuple) else (phase.phase, phase.output_digest)
        )
        digests[name] = digest
    try:
        reference = json.loads(job.external_ref or "{}")
        for name in ("agent", "grader"):
            record = reference.get(name)
            if isinstance(record, dict) and not digests.get(name):
                digests[name] = record.get("output_digest")
    except (ValueError, TypeError, AttributeError):
        pass
    return digests


@dataclass(frozen=True, slots=True)
class JobOutputReference:
    """What `resolve_retained_output_lease` needs, plus where inside the
    recovered tree the job's own output directory sits."""

    reference: str
    storage: ObjectStorage | None
    subpath: PurePosixPath | None = None
    #: A lane handle opened for this read; the resolver closes it.
    owned: bool = False

    def locate(self, recovered: Path) -> Path:
        return recovered / self.subpath if self.subpath is not None else recovered

    async def close(self) -> None:
        # `ObjectStorage` has no `close`; the bucket clients a lane opens do.
        close = getattr(self.storage, "close", None) if self.owned else None
        if close is not None:
            await close()


def _complete(output_dir: Path) -> bool:
    """The runner's own completeness marker (`_materialise` trusts the same file):
    `materialise_dir` writes in place, so non-empty is not extracted."""
    try:
        return (output_dir / "result.json").is_file()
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
        or _complete(Path(job.output_dir))
    ):
        return local
    rows = (
        await session.execute(
            sa.select(JobProviderPhase.phase, JobProviderPhase.output_digest).where(
                JobProviderPhase.job_id == job.job_id
            )
        )
    ).tuples()
    digests = phase_output_digests(job, list(rows))
    phase = next((name for name in _PHASE_ORDER if digests.get(name)), None)
    if phase is None:
        return local
    storage = await lane_output_storage(job, phase)
    if storage is None:
        return local
    digest = digests[phase]
    assert digest is not None
    return JobOutputReference(
        str(bundle_path(artifact_cache_root, digest)),
        storage,
        PurePosixPath(_JOBS_SUBDIR) / str(job.job_id),
        owned=True,
    )
