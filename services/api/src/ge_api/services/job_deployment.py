"""Move one stack's job rows and plugin analyses to another stack, as a cutover does."""

from __future__ import annotations

from dataclasses import dataclass

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.analysis_targets import AnalysisStatus
from ge_api.db.tables import Analysis, JobSubmission
from ge_core.ports.runner import RunStatus

_ACTIVE = (RunStatus.PENDING, RunStatus.RUNNING)
#: Work the source stack still owes: a row in flight, or a finished image build
#: whose progress it has not sealed from its own disk (image-build recovery).
_OWED = sa.or_(
    JobSubmission.status.in_(_ACTIVE),
    sa.and_(
        JobSubmission.kind == "image_build",
        JobSubmission.output_dir.is_not(None),
        JobSubmission.image_build_progress_terminalized_at.is_(None),
    ),
)


@dataclass(frozen=True)
class RetagReport:
    """Job rows moved and still in flight, and plugin analyses moved."""

    rows: int
    active: int
    analyses: int = 0


async def retag_job_deployment(
    session: AsyncSession, *, source: str, target: str, dry_run: bool = False
) -> RetagReport:
    """Every job row and plugin analysis `source` owns becomes `target`'s; refused
    while a row or plugin run is in flight, since its runtime is `source`'s."""
    if not source or not target or source == target:
        raise ValueError("retag needs two different, nonempty deployment names")
    owned = JobSubmission.deployment == source
    rows = int(
        await session.scalar(
            sa.select(sa.func.count()).select_from(JobSubmission).where(owned)
        )
        or 0
    )
    active = int(
        await session.scalar(
            sa.select(sa.func.count()).select_from(JobSubmission).where(owned, _OWED)
        )
        or 0
    )
    # A plugin run the source launched is its worker's to start and follow.
    plugin = Analysis.deployment == source
    analyses = int(
        await session.scalar(
            sa.select(sa.func.count()).select_from(Analysis).where(plugin)
        )
        or 0
    )
    running = int(
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(Analysis)
            .where(
                plugin,
                Analysis.status == AnalysisStatus.QUEUED,
                Analysis.execution.is_not(None),
            )
        )
        or 0
    )
    if (active or running) and not dry_run:
        raise ValueError(
            f"{active} job rows and {running} plugin runs of {source!r} are still in "
            "flight or unsealed; drain them before the retag"
        )
    if not dry_run:
        await session.execute(
            sa.update(JobSubmission)
            .where(owned)
            .values(deployment=target)
            .execution_options(synchronize_session="fetch")
        )
        await session.execute(
            sa.update(Analysis)
            .where(plugin)
            .values(deployment=target)
            .execution_options(synchronize_session="fetch")
        )
    return RetagReport(rows=rows, active=active + running, analyses=analyses)
