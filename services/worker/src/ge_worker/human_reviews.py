"""Event-triggered review preparation and the single bounded repair sweep."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import NamedTuple
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import (
    JobSubmission,
    RunGroup,
    RunGroupAttemptExecution,
    RunGroupTask,
    Task,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmark
from ge_api.db.tables.human_reviews import HumanReviewCollection
from ge_api.human_review_schemas import HumanReviewRead
from ge_api.services.benchmark_access import private_group
from ge_api.services.human_review_access import TaskFamily, scope_key, task_versions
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

#: Prepare one group's task as its submitter: (session, group, task, submitter).
_Prepare = Callable[[AsyncSession, UUID, UUID, str], Awaitable[HumanReviewRead]]


class _Candidate(NamedTuple):
    """A group able to prepare a task's round, the version it ran and its submitter."""

    group_id: UUID
    task_id: UUID
    submitter: str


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
    finished: sa.ColumnElement[bool] = deployed
    if job_id is None:
        # Repair only tasks a job finished on, or whose retry decision the retry sweep
        # settled, since their last committed preparation; running jobs wait.
        since = sa.func.coalesce(
            RunGroupTask.review_prepared_at,
            sa.literal_column("'-infinity'::timestamptz"),
        )
        finished = sa.or_(
            deployed.where(JobSubmission.finished_at > since),
            sa.exists().where(
                RunGroupAttemptExecution.group_id == RunGroupTask.group_id,
                RunGroupAttemptExecution.task_id == RunGroupTask.task_id,
                RunGroupAttemptExecution.automatic_retry_evaluated_at > since,
                JobSubmission.job_id == RunGroupAttemptExecution.job_id,
                JobSubmission.deployment == deployment,
            ),
        )
    # A round spans every version of a task, so its rows match by org and name.
    same_task = sa.and_(
        HumanReviewCollection.task_org == Task.org,
        HumanReviewCollection.task_name == Task.name,
        HumanReviewCollection.scope_key == scope_key(),
    )
    publishing = sa.and_(
        deployed,
        sa.exists().where(same_task, HumanReviewCollection.artifacts_pending),
    )
    # A launch joining a scope that already has a round has no finish yet, but moves
    # that round's intended count; preparing stamps the scope, so it is taken once.
    joining = sa.and_(
        deployed,
        RunGroupTask.review_prepared_at.is_(None),
        sa.exists().where(same_task),
    )
    async with sessions() as session:
        rows = list(
            (
                await session.execute(
                    sa.select(
                        RunGroup.group_id,
                        RunGroupTask.task_id,
                        RunGroup.submitted_by,
                        scope_key(),
                        Task.org,
                        Task.name,
                        sa.func.now().label("_stamped_at"),
                    )
                    .join(RunGroupTask, RunGroupTask.group_id == RunGroup.group_id)
                    .join(Task, Task.task_id == RunGroupTask.task_id)
                    .where(
                        RunGroupTask.review_snapshot.is_not(None),
                        finished if job_id else sa.or_(finished, publishing, joining),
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
            ).all()
        )
        if not rows:
            return 0
        stamped_at = rows[0][-1]
        await session.execute(
            sa.update(RunGroupTask)
            .where(
                sa.tuple_(RunGroupTask.group_id, RunGroupTask.task_id).in_(
                    [(row.group_id, row.task_id) for row in rows]
                )
            )
            .values(review_last_attempted_at=sa.func.now())
        )
        await session.commit()
    # Groups in one scope share each task's comparison across its versions, so prepare
    # it once, as the first selected submitter who still has Edit access.
    pending: dict[tuple[str, TaskFamily], list[_Candidate]] = {}
    for group_id, task_id, owner, key, org, name, _ in rows:
        pending.setdefault((key, (org, name)), []).append(
            _Candidate(group_id, task_id, owner)
        )

    async def prepare(
        session: AsyncSession, group_id: UUID, task_id: UUID, owner: str
    ) -> HumanReviewRead:
        """Prepare as *owner*, with this worker's own storage and secrets."""
        return await prepare_human_review(
            session,
            await owner_principal(session, owner),
            group_id,
            task_id,
            storage,
            original_storage=original_storage,
            lane_output_storage=lane_outputs,
            secrets=secrets,
        )

    prepared = 0
    for (key, family), candidates in pending.items():
        prepared += await _prepare_scope(
            sessions, prepare, key, family, candidates, stamped_at
        )
    return prepared


async def _prepare_scope(
    sessions: async_sessionmaker[AsyncSession],
    prepare: _Prepare,
    key: str,
    family: TaskFamily,
    candidates: list[_Candidate],
    stamped_at: datetime,
) -> bool:
    """Prepare one scope's task as the first submitter allowed to, then mark it settled,
    or due again after a failure; returns whether its newest round is ready."""
    settled: list[UUID] | None = None
    ready = False
    queue, widened = list(candidates), False
    seen = [candidate.group_id for candidate in candidates]
    while queue:
        group_id, task_id, owner = queue.pop(0)
        try:
            async with sessions() as session:
                result = await prepare(session, group_id, task_id, owner)
                await session.commit()
            ready = result.state == "ready"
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
                # The scope's other submitters, then a shared scope's benchmark owner,
                # so revoked grants strand no run.
                tried = {candidate.submitter for candidate in candidates}
                others = await _other_submitters(sessions, key, family)
                queue = [row for row in others if row.submitter not in tried]
                seen += [row.group_id for row in others]
                widened = True
        except Exception as exc:  # noqa: BLE001 -- a display failure cannot fail the run
            # A multi-attempt group never reaches here: launch refuses repeated attempts
            # once a task declares a review (`run_groups.py`), and production holds no
            # such group (0, 2026-11-01), so one conflict does not strand its scope.
            logger.warning(
                "human review preparation failed group=%s task=%s (%s)",
                group_id,
                task_id,
                type(exc).__name__,
            )
            settled = None
            break
    async with sessions() as session:
        if settled is not None:
            await _mark_prepared(session, key, family, stamped_at, settled, seen)
        else:
            await _mark_due(
                session, [(row.group_id, row.task_id) for row in candidates]
            )
    return ready


async def _other_submitters(
    sessions: async_sessionmaker[AsyncSession], key: str, family: TaskFamily
) -> list[_Candidate]:
    """Every in-scope group with a version of the task, newest first, one per submitter,
    then a shared scope's benchmark owner, who keeps Edit without launching a group."""
    async with sessions() as session:
        rows = (
            await session.execute(
                sa.select(
                    RunGroup.group_id,
                    RunGroupTask.task_id,
                    RunGroup.submitted_by,
                    CustomBenchmark.owner_id,
                    private_group().label("private"),
                )
                .join(RunGroupTask, RunGroupTask.group_id == RunGroup.group_id)
                .outerjoin(
                    CustomBenchmark,
                    CustomBenchmark.benchmark_id == RunGroup.custom_benchmark_id,
                )
                .where(
                    RunGroupTask.task_id.in_(task_versions(family)),
                    RunGroupTask.review_snapshot.is_not(None),
                    scope_key() == key,
                )
                .order_by(RunGroup.created_at.desc())
            )
        ).all()
    seen: dict[str, tuple[UUID, UUID]] = {}
    for group_id, task_id, submitter, _, _ in rows:
        seen.setdefault(submitter, (group_id, task_id))
    # One scope shares one benchmark and privacy, so the newest row speaks for all.
    if rows and rows[0].owner_id is not None and not rows[0].private:
        seen.setdefault(rows[0].owner_id, (rows[0].group_id, rows[0].task_id))
    return [
        _Candidate(group_id, task_id, owner)
        for owner, (group_id, task_id) in seen.items()
    ]


async def _mark_prepared(
    session: AsyncSession,
    key: str,
    family: TaskFamily,
    stamped_at: datetime,
    refused: list[UUID],
    seen: list[UUID],
) -> None:
    """Record the scope's task as prepared through *stamped_at*, or only the *refused*
    groups when nobody prepared; *seen* are the groups this pass knew of."""
    # Stamping the whole scope loses no run that committed after the inventory read:
    # its own finish step (`JobService.finish`, a retried Temporal activity) prepares
    # the task after that commit, with no watermark filter.
    groups = sa.select(RunGroup.group_id).where(scope_key() == key)
    await session.execute(
        sa.update(RunGroupTask)
        .where(
            RunGroupTask.task_id.in_(task_versions(family)),
            RunGroupTask.group_id.in_(refused or groups),
            # A launch that joined during this pass has no finish yet: a group never
            # prepared stays due for the sweep unless this pass saw it.
            sa.or_(
                RunGroupTask.review_prepared_at.is_not(None),
                RunGroupTask.group_id.in_(seen),
            ),
        )
        .values(review_prepared_at=stamped_at)
    )
    await session.commit()


async def _mark_due(session: AsyncSession, launches: list[tuple[UUID, UUID]]) -> None:
    """Leave a failed preparation's (group, task) launches to the sweep: another
    preparation may have stamped past a finish uncommitted when it looked."""
    await session.execute(
        sa.update(RunGroupTask)
        .where(sa.tuple_(RunGroupTask.group_id, RunGroupTask.task_id).in_(launches))
        .values(review_prepared_at=None)
    )
    await session.commit()
