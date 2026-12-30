"""Shared removal of derived trial displays when retained runs are purged."""

from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    DisplayProjectionJob,
    Trial,
    TrialActorMetricProjection,
    TrialDisplayProjection,
)
from ge_api.services.actor_metrics import lock_actor_rows


async def delete_job_displays(session: AsyncSession, job_id: UUID) -> None:
    """Remove trial displays, actor metrics, queued work and affected group summaries.
    The purge update asks the worker to rebuild those summaries."""
    from ge_api.services.run_group_summaries import discard_job_summaries

    await discard_job_summaries(session, job_id)
    trial_ids = sa.select(Trial.trial_id).where(Trial.job_id == job_id)
    await session.execute(
        sa.delete(TrialDisplayProjection).where(
            TrialDisplayProjection.trial_id.in_(trial_ids)
        )
    )
    await lock_actor_rows(session, trial_ids)
    await session.execute(
        sa.delete(TrialActorMetricProjection).where(
            TrialActorMetricProjection.trial_id.in_(trial_ids)
        )
    )
    await session.execute(
        sa.delete(DisplayProjectionJob).where(
            DisplayProjectionJob.trial_id.in_(trial_ids)
        )
    )
