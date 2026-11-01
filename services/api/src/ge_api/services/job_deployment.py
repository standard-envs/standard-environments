"""Move one stack's job rows and plugin analyses to another stack, as a cutover does."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.analysis_targets import AnalysisStatus
from ge_api.db.tables import Analysis, JobSubmission, RunGroup, RunGroupJob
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


def launch_deployment(group: Any = RunGroup) -> sa.ColumnElement[str]:
    """The stack that launched *group*: its own column, or its first job's stack when
    an API older than the column wrote it (the migration's backfill picks the same)."""
    first_job = (
        sa.select(JobSubmission.deployment)
        .join(RunGroupJob, RunGroupJob.job_id == JobSubmission.job_id)
        .where(RunGroupJob.group_id == group.group_id)
        .order_by(RunGroupJob.job_id)
        .limit(1)
        .correlate_except(JobSubmission, RunGroupJob)
        .scalar_subquery()
    )
    return sa.func.coalesce(group.deployment, first_job)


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
        # Freeze the stack of groups an older API wrote without one, before their
        # jobs move, so their review scopes stay where their decisions are.
        await session.execute(
            sa.update(RunGroup)
            .where(RunGroup.deployment.is_(None))
            .values(deployment=launch_deployment())
            .execution_options(synchronize_session="fetch")
        )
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
