"""Move one stack's job rows to another stack, as a cutover does."""

from __future__ import annotations

from dataclasses import dataclass

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobSubmission
from ge_core.ports.runner import RunStatus

_ACTIVE = (RunStatus.PENDING, RunStatus.RUNNING)


@dataclass(frozen=True)
class RetagReport:
    rows: int
    active: int


async def retag_job_deployment(
    session: AsyncSession, *, source: str, target: str, dry_run: bool = False
) -> RetagReport:
    """Every row `source` owns becomes `target`'s, so the new stack's retry sweep
    sees the history; refused while a row is in flight, whose runtime is `source`'s."""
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
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(owned, JobSubmission.status.in_(_ACTIVE))
        )
        or 0
    )
    if active and not dry_run:
        raise ValueError(
            f"{active} job rows of {source!r} are still pending or running; "
            "drain them before the retag"
        )
    if not dry_run:
        await session.execute(
            sa.update(JobSubmission)
            .where(owned)
            .values(deployment=target)
            .execution_options(synchronize_session="fetch")
        )
    return RetagReport(rows=rows, active=active)
