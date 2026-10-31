"""Event-triggered review preparation and the single bounded repair sweep."""

from __future__ import annotations

import logging
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import JobSubmission, RunGroup, RunGroupTask
from ge_api.db.tables.human_reviews import HumanReviewCollection
from ge_api.services.human_review_access import _current_collections
from ge_api.services.human_reviews import prepare_human_review
from ge_api.services.human_reviews import (
    renderer_policy_version as renderer_policy_version,
)
from ge_api.services.run_group_membership import group_job_membership
from ge_api.services.run_outputs import LaneOutputStorage
from ge_core.ports.identity import Principal, Role
from ge_core.ports.secrets import SecretStore
from ge_core.ports.storage import ObjectStorage

logger = logging.getLogger(__name__)


async def prepare_reviews(
    sessions: async_sessionmaker[AsyncSession],
    storage: ObjectStorage,
    lane_outputs: LaneOutputStorage,
    *,
    secrets: SecretStore | None = None,
    deployment: str,
    job_id: UUID | None = None,
    limit: int = 25,
) -> int:
    """Prepare only declared pending groups; failures never change an agent outcome."""
    current = _current_collections()
    membership = group_job_membership(job_ids=[job_id] if job_id else None)
    jobs = (
        sa.select(membership.c.group_id, membership.c.task_id)
        .join(JobSubmission, JobSubmission.job_id == membership.c.job_id)
        .where(JobSubmission.deployment == deployment)
    )
    async with sessions() as session:
        pending = list(
            await session.execute(
                sa.select(
                    RunGroup.group_id, RunGroupTask.task_id, RunGroup.submitted_by
                )
                .join(RunGroupTask, RunGroupTask.group_id == RunGroup.group_id)
                .outerjoin(
                    current,
                    sa.and_(
                        current.c.group_id == RunGroup.group_id,
                        current.c.task_id == RunGroupTask.task_id,
                    ),
                )
                .outerjoin(
                    HumanReviewCollection,
                    HumanReviewCollection.collection_id == current.c.collection_id,
                )
                .where(
                    sa.tuple_(RunGroup.group_id, RunGroupTask.task_id).in_(jobs),
                    RunGroupTask.review_snapshot.is_not(None),
                    sa.or_(
                        HumanReviewCollection.collection_id.is_(None),
                        HumanReviewCollection.state.in_(
                            ["collecting_runs", "waiting_for_artifacts"]
                            + (["insufficient_eligible_outputs"] if job_id else [])
                        ),
                    ),
                )
                .order_by(
                    sa.func.coalesce(
                        RunGroupTask.review_last_attempted_at,
                        HumanReviewCollection.updated_at,
                        RunGroup.created_at,
                    ),
                    RunGroup.group_id,
                    RunGroupTask.ordinal,
                )
                .limit(limit)
                .with_for_update(of=RunGroupTask, skip_locked=True)
            )
        )
        if pending:
            await session.execute(
                sa.update(RunGroupTask)
                .where(
                    sa.tuple_(RunGroupTask.group_id, RunGroupTask.task_id).in_(
                        [(group_id, task_id) for group_id, task_id, _ in pending]
                    )
                )
                .values(review_last_attempted_at=sa.func.now())
            )
            await session.commit()
    prepared = 0
    for group_id, task_id, owner in pending:
        try:
            async with sessions() as session:
                result = await prepare_human_review(
                    session,
                    Principal(user_id=owner, role=Role.CONTRIBUTOR),
                    group_id,
                    task_id,
                    storage,
                    lane_output_storage=lane_outputs,
                    secrets=secrets,
                )
                await session.commit()
                prepared += result.state == "ready"
        except Exception as exc:  # noqa: BLE001 -- a display failure cannot fail the run
            logger.warning(
                "human review preparation failed group=%s task=%s (%s)",
                group_id,
                task_id,
                type(exc).__name__,
            )
    return prepared
