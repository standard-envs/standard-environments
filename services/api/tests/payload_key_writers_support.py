"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from __future__ import annotations

from uuid import UUID

import sqlalchemy as sa

from ge_api.db.tables import Job, Trial
from ge_core.harbor.trajectory_metrics import (
    summarize_trajectories,
)

#: A retained-metrics summary as ingest stores one: the summary and its trajectories.
SUMMARY = {
    **summarize_trajectories(
        [{"agent": {"model_name": "claude-haiku-5-5"}}], [{"total_cost_usd": 0.1}]
    ),
    "trajectories": [
        {
            "name": "agent",
            "model_name": "claude-haiku-5-5",
            "metrics": {"total_cost_usd": 0.1},
        }
    ],
}


def _identity(model):
    """The column that names one row of *model*."""
    return Trial.trial_id if model is Trial else Job.job_id


async def _commit_a_key(factory, model, row_id: UUID) -> None:
    """Another writer commits the key `added` to the row's payload."""
    async with factory() as other:
        await other.execute(
            sa.update(model)
            .where(_identity(model) == row_id)
            .values(harbor_payload=model.harbor_payload.op("||")({"added": 7}))
        )
        await other.commit()


async def _stored(factory, model, row_id: UUID) -> dict:
    """The row's stored payload."""
    async with factory() as session:
        return dict(
            await session.scalar(
                sa.select(model.harbor_payload).where(_identity(model) == row_id)
            )
        )
