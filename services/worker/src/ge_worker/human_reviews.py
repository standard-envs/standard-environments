"""Event-triggered review preparation and the single bounded repair sweep."""

from __future__ import annotations

import logging
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import JobSubmission, RunGroup, RunGroupTask
from ge_api.db.tables.human_reviews import HumanReviewCollection
from ge_api.services.human_reviews import prepare_human_review
from ge_api.services.run_group_membership import group_job_membership
from ge_api.services.run_group_retries import owner_principal
from ge_api.services.run_outputs import LaneOutputStorage
from ge_core.ports.secrets import SecretStore
from ge_core.ports.storage import ObjectStorage

logger = logging.getLogger(__name__)


async def prepare_reviews(
    sessions: async_sessionmaker[AsyncSession],
    storage: ObjectStorage,
    lane_outputs: LaneOutputStorage,
    *,
    secrets: SecretStore | None = None,
    original_storage: ObjectStorage | None = None,
    deployment: str,
    job_id: UUID | None = None,
    limit: int = 25,
) -> int:
    """Prepare what a finished job touched, or what the sweep finds behind; failures
    never change an agent outcome."""
    membership = group_job_membership(job_ids=[job_id] if job_id else None)
    finished = sa.exists().where(
        membership.c.group_id == RunGroupTask.group_id,
        membership.c.task_id == RunGroupTask.task_id,
        JobSubmission.job_id == membership.c.job_id,
        JobSubmission.deployment == deployment,
    )
    if job_id is None:
        # Repair only tasks a job finished on since their last attempt; running jobs
        # wait for their own finish event.
        finished = finished.where(
            JobSubmission.finished_at
            > sa.func.coalesce(
                RunGroupTask.review_last_attempted_at,
                sa.literal_column("'-infinity'::timestamptz"),
            )
        )
    publishing = sa.exists().where(
        HumanReviewCollection.task_id == RunGroupTask.task_id,
        HumanReviewCollection.artifacts_pending,
        sa.or_(
            HumanReviewCollection.custom_benchmark_id == RunGroup.custom_benchmark_id,
            sa.and_(
                RunGroup.custom_benchmark_id.is_(None),
                HumanReviewCollection.owner_id == RunGroup.submitted_by,
            ),
        ),
    )
    async with sessions() as session:
        selected = list(
            await session.execute(
                sa.select(
                    RunGroup.group_id,
                    RunGroupTask.task_id,
                    RunGroup.submitted_by,
                    RunGroup.custom_benchmark_id,
                )
                .join(RunGroupTask, RunGroupTask.group_id == RunGroup.group_id)
                .where(
                    RunGroupTask.review_snapshot.is_not(None),
                    finished if job_id else sa.or_(finished, publishing),
                )
                .order_by(
                    sa.func.coalesce(
                        RunGroupTask.review_last_attempted_at, RunGroup.created_at
                    ),
                    RunGroup.group_id,
                    RunGroupTask.ordinal,
                )
                .limit(limit)
                .with_for_update(of=RunGroupTask, skip_locked=True)
            )
        )
        if selected:
            await session.execute(
                sa.update(RunGroupTask)
                .where(
                    sa.tuple_(RunGroupTask.group_id, RunGroupTask.task_id).in_(
                        [(group_id, task_id) for group_id, task_id, _, _ in selected]
                    )
                )
                .values(review_last_attempted_at=sa.func.now())
            )
            await session.commit()
    # Groups on one benchmark share each task's comparison, so prepare it once.
    pending: dict[tuple[object, UUID], tuple[UUID, UUID, str]] = {}
    for group_id, task_id, owner, benchmark_id in selected:
        scope = benchmark_id if benchmark_id is not None else owner
        pending.setdefault((scope, task_id), (group_id, task_id, owner))
    prepared = 0
    for group_id, task_id, owner in pending.values():
        try:
            async with sessions() as session:
                result = await prepare_human_review(
                    session,
                    await owner_principal(session, owner),
                    group_id,
                    task_id,
                    storage,
                    original_storage=original_storage,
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
