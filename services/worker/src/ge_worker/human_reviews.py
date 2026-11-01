"""Event-triggered review preparation and the single bounded repair sweep."""

from __future__ import annotations

import logging
from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import JobSubmission, RunGroup, RunGroupTask
from ge_api.db.tables.human_reviews import HumanReviewCollection
from ge_api.services.human_review_access import scope_key
from ge_api.services.human_reviews import (
    HumanReviewNotFound,
    HumanReviewReadOnly,
    prepare_human_review,
)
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
    # Only this deployment's runs, so a worker never prepares with another's storage.
    deployed = sa.exists().where(
        membership.c.group_id == RunGroupTask.group_id,
        membership.c.task_id == RunGroupTask.task_id,
        JobSubmission.job_id == membership.c.job_id,
        JobSubmission.deployment == deployment,
    )
    finished = deployed
    if job_id is None:
        # Repair only tasks a job finished on since their last committed preparation;
        # running jobs wait for their own finish event.
        finished = deployed.where(
            JobSubmission.finished_at
            > sa.func.coalesce(
                RunGroupTask.review_prepared_at,
                sa.literal_column("'-infinity'::timestamptz"),
            )
        )
    publishing = sa.and_(
        deployed,
        sa.exists().where(
            HumanReviewCollection.task_id == RunGroupTask.task_id,
            HumanReviewCollection.artifacts_pending,
            HumanReviewCollection.scope_key == scope_key(),
        ),
    )
    async with sessions() as session:
        stamped_at = (await session.execute(sa.select(sa.func.now()))).scalar_one()
        selected = list(
            await session.execute(
                sa.select(
                    RunGroup.group_id,
                    RunGroupTask.task_id,
                    RunGroup.submitted_by,
                    scope_key(),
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
    # Groups in one scope share each task's comparison, so prepare it once, as the
    # first selected submitter who still has Edit access.
    pending: dict[tuple[str, UUID], list[tuple[UUID, str]]] = {}
    for group_id, task_id, owner, key in selected:
        pending.setdefault((key, task_id), []).append((group_id, owner))
    prepared = 0
    for (key, task_id), candidates in pending.items():
        settled: list[UUID] | None = None
        queue, widened = list(candidates), False
        while queue:
            group_id, owner = queue.pop(0)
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
                settled = []
                break
            except (HumanReviewReadOnly, HumanReviewNotFound) as exc:
                # A refusal only a new finish can change; the next submitter may pass.
                logger.warning(
                    "human review preparation refused group=%s task=%s (%s)",
                    group_id,
                    task_id,
                    type(exc).__name__,
                )
                settled = [*(settled or []), group_id]
                if not queue and not widened:
                    # The scope's other submitters, so one revoked grant strands no run.
                    tried = {submitter for _, submitter in candidates}
                    others = await _other_submitters(sessions, key, task_id)
                    queue = [row for row in others if row[1] not in tried]
                    widened = True
            except Exception as exc:  # noqa: BLE001 -- a display failure cannot fail the run
                logger.warning(
                    "human review preparation failed group=%s task=%s (%s)",
                    group_id,
                    task_id,
                    type(exc).__name__,
                )
                settled = None
                break
        if settled is not None:
            async with sessions() as session:
                await _mark_prepared(session, key, task_id, stamped_at, settled)
    return prepared


async def _other_submitters(
    sessions: async_sessionmaker[AsyncSession], key: str, task_id: UUID
) -> list[tuple[UUID, str]]:
    """Every in-scope group with the task, newest first, one per submitter."""
    async with sessions() as session:
        rows = await session.execute(
            sa.select(RunGroup.group_id, RunGroup.submitted_by)
            .join(RunGroupTask, RunGroupTask.group_id == RunGroup.group_id)
            .where(
                RunGroupTask.task_id == task_id,
                RunGroupTask.review_snapshot.is_not(None),
                scope_key() == key,
            )
            .order_by(RunGroup.created_at.desc())
        )
    seen: dict[str, UUID] = {}
    for group_id, owner in rows:
        seen.setdefault(owner, group_id)
    return [(group_id, owner) for owner, group_id in seen.items()]


async def _mark_prepared(
    session: AsyncSession,
    key: str,
    task_id: UUID,
    stamped_at: datetime,
    refused: list[UUID],
) -> None:
    """Record the scope's task as prepared through *stamped_at*, or only the *refused*
    groups when nobody prepared; a failure leaves it for the next sweep."""
    groups = sa.select(RunGroup.group_id).where(scope_key() == key)
    await session.execute(
        sa.update(RunGroupTask)
        .where(
            RunGroupTask.task_id == task_id,
            RunGroupTask.group_id.in_(refused or groups),
        )
        .values(review_prepared_at=stamped_at)
    )
    await session.commit()
