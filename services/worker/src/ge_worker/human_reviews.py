"""Event-triggered review preparation and the single bounded repair sweep."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any, NamedTuple
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import (
    HumanReviewCaptureState,
    HumanReviewRecipient,
    HumanReviewRequest,
    JobSubmission,
    RunGroup,
    RunGroupAttemptExecution,
    RunGroupTask,
    Task,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmark
from ge_api.db.tables.human_reviews import HumanReviewCollection
from ge_api.services.benchmark_access import private_group
from ge_api.services.human_review_access import TaskFamily, scope_key, task_versions
from ge_api.services.human_review_preparation import (
    HumanReviewPreparationReceipt,
    prepare_human_review_with_receipt,
)
from ge_api.services.human_review_requests import expand_requests
from ge_api.services.human_reviews import (
    HumanReviewNotFound,
    HumanReviewReadOnly,
)
from ge_api.services.run_group_membership import group_job_membership
from ge_api.services.run_group_retries import owner_principal
from ge_api.services.run_outputs import LaneOutputStorage
from ge_core.ports.secrets import SecretStore
from ge_core.ports.storage import ObjectStorage

logger = logging.getLogger(__name__)

#: Prepare one group's task as its submitter: (session, group, task, submitter).
_Prepare = Callable[
    [AsyncSession, UUID, UUID, str], Awaitable[HumanReviewPreparationReceipt]
]


class _Candidate(NamedTuple):
    """A group able to prepare a task's round, the version it ran and its submitter."""

    group_id: UUID
    task_id: UUID
    submitter: str


def _sweep(
    base: sa.Select[Any], pick: sa.Select[Any], deployment: str, deployed: sa.Exists
) -> sa.Select[Any]:
    """Compare delivered work alongside the locked pick in one statement snapshot."""
    recipient = HumanReviewRecipient
    routed = sa.exists().where(
        recipient.deployment == deployment,
        recipient.group_id == RunGroupTask.group_id,
        recipient.task_id == RunGroupTask.task_id,
        recipient.scope_key == scope_key(),
        recipient.task_org == Task.org,
        recipient.task_name == Task.name,
        deployed.where(JobSubmission.job_id == recipient.source_job_id).correlate(
            RunGroupTask, recipient
        ),
    )
    # A shadow row carries an owner but no claim timestamp. The work signal
    # carries neither. Only the locked branch can produce a timestamp.
    shadow = base.where(routed).add_columns(sa.null())
    pending = sa.or_(
        sa.exists().select_from(HumanReviewRequest),
        ~sa.exists().where(HumanReviewCaptureState.seed_completed_at.is_not(None)),
    )
    signal = sa.select(*(sa.null() for _ in pick.selected_columns)).where(pending)
    # PostgreSQL disallows FOR UPDATE on UNION arms. Only the pick CTE takes locks.
    locked = pick.cte("review_pick")
    combined = sa.union_all(sa.select(locked), shadow, signal).subquery()
    return sa.select(
        combined.c.group_id,
        combined.c.task_id,
        combined.c.submitted_by,
        combined.c.scope_key,
        combined.c.org,
        combined.c.name,
        combined.c.claimed_at,
    ).order_by(combined.c.age, combined.c.group_id, combined.c.ordinal)


async def _claim_reviews(
    sessions: async_sessionmaker[AsyncSession],
    deployment: str,
    job_id: UUID | None,
    limit: int,
) -> tuple[list[Any], bool]:
    """Commit attempts only for the full selector's fresh, locked owners."""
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
    age = sa.func.coalesce(RunGroupTask.review_last_attempted_at, RunGroup.created_at)
    base = (
        sa.select(
            RunGroup.group_id,
            RunGroupTask.task_id,
            RunGroup.submitted_by,
            scope_key().label("scope_key"),
            Task.org,
            Task.name,
            age.label("age"),
            RunGroupTask.ordinal,
        )
        .join(RunGroupTask, RunGroupTask.group_id == RunGroup.group_id)
        .join(Task, Task.task_id == RunGroupTask.task_id)
        .where(RunGroupTask.review_snapshot.is_not(None))
        .order_by(age, RunGroup.group_id, RunGroupTask.ordinal)
        .limit(limit)
    )
    pick = (
        base.add_columns(sa.func.now().label("claimed_at"))
        .where(finished if job_id else sa.or_(finished, publishing, joining))
        .with_for_update(of=RunGroupTask, skip_locked=True)
    )
    async with sessions() as session:
        expand = False
        result = None
        if job_id is None:
            try:
                result = (
                    await session.execute(_sweep(base, pick, deployment, deployed))
                ).all()
            except sa.exc.SQLAlchemyError as exc:
                await session.rollback()
                logger.warning(
                    "human review shadow read failed (%s)", type(exc).__name__
                )
        if result is None:
            rows = [(*row[:6], row[-1]) for row in await session.execute(pick)]
        else:
            rows = [tuple(row) for row in result if row[-1] is not None]
            expand = any(row[0] is None for row in result)
            shadow = [
                row[:2] for row in result if row[0] is not None and row[-1] is None
            ]
            selected = [row[:2] for row in rows]
            logger.info(
                "human review shadow deployment=%s picked=%d delivered=%d "
                "backlog=%s divergent=%s",
                deployment,
                len(rows),
                len(shadow),
                expand,
                selected != shadow,
            )
        if not rows:
            return [], expand
        # Re-read locked rows in a fresh READ COMMITTED snapshot; any scope, family
        # or deployment change committed after the pick snapshot stays pending.
        fresh_rows = (
            await session.execute(
                sa.select(
                    RunGroup.group_id,
                    RunGroupTask.task_id,
                    RunGroup.submitted_by,
                    scope_key(),
                    Task.org,
                    Task.name,
                )
                .join(RunGroupTask, RunGroupTask.group_id == RunGroup.group_id)
                .join(Task, Task.task_id == RunGroupTask.task_id)
                .where(
                    sa.tuple_(RunGroupTask.group_id, RunGroupTask.task_id).in_(
                        [(row[0], row[1]) for row in rows]
                    ),
                    RunGroupTask.review_snapshot.is_not(None),
                    deployed,
                )
            )
        ).all()
        fresh_by_pair = {
            (group_id, task_id): (owner, key, org, name)
            for group_id, task_id, owner, key, org, name in fresh_rows
        }
        kept = [
            row
            for row in rows
            if fresh_by_pair.get((row[0], row[1])) == (row[2], row[3], row[4], row[5])
        ]
        if not kept:
            return [], expand
        await session.execute(
            sa.update(RunGroupTask)
            .where(
                sa.tuple_(RunGroupTask.group_id, RunGroupTask.task_id).in_(
                    [(row[0], row[1]) for row in kept]
                )
            )
            .values(review_last_attempted_at=sa.func.now())
        )
        await session.commit()
    return kept, expand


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
    kept, expand = await _claim_reviews(sessions, deployment, job_id, limit)
    if expand:
        try:
            async with sessions() as session:
                await expand_requests(session, limit)
        except Exception as exc:  # noqa: BLE001 -- shadow work never suppresses preparation
            logger.warning(
                "human review shadow expansion failed (%s)", type(exc).__name__
            )
    if not kept:
        return 0
    stamped_at = kept[0][-1]
    # Groups in one scope share each task's comparison across its versions, so prepare
    # it once, as the first selected submitter who still has Edit access.
    pending: dict[tuple[str, TaskFamily], list[_Candidate]] = {}
    for group_id, task_id, owner, key, org, name, _ in kept:
        pending.setdefault((key, (org, name)), []).append(
            _Candidate(group_id, task_id, owner)
        )

    async def prepare(
        session: AsyncSession, group_id: UUID, task_id: UUID, owner: str
    ) -> HumanReviewPreparationReceipt:
        """Prepare as *owner*, returning internal scope and owner proof."""
        return await prepare_human_review_with_receipt(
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
            sessions,
            prepare,
            key,
            family,
            candidates,
            stamped_at,
            deployment=deployment,
        )
    return prepared


def _valid_receipt(
    receipt: Any,
    key: str,
    family: TaskFamily,
    owner: tuple[UUID, UUID],
    deployment: str | None,
) -> bool:
    """Require matching scope, family, digest, covered owner and per-owner route."""
    if not (
        isinstance(receipt, HumanReviewPreparationReceipt)
        and receipt.scope_key == key
        and receipt.family == family
        and bool(receipt.inventory_digest)
        and owner in receipt.covered_owners
    ):
        return False
    if deployment is None:
        return True
    return deployment in receipt.owner_deployments.get(owner, frozenset())


async def _prepare_scope(
    sessions: async_sessionmaker[AsyncSession],
    prepare: _Prepare,
    key: str,
    family: TaskFamily,
    candidates: list[_Candidate],
    stamped_at: datetime,
    *,
    deployment: str | None = None,
) -> bool:
    """Prepare one scope's task as the first submitter allowed to, mark verified owners
    settled, skip marking on mismatch, or mark due after a failure."""
    owners_to_mark: set[tuple[UUID, UUID]] | None = None
    mark_due = False
    ready = False
    queue, widened = list(candidates), False
    seen = [candidate.group_id for candidate in candidates]
    while queue:
        group_id, task_id, owner = queue.pop(0)
        try:
            async with sessions() as session:
                receipt = await prepare(session, group_id, task_id, owner)
                await session.commit()
            if not _valid_receipt(
                receipt, key, family, (group_id, task_id), deployment
            ):
                # A stale, empty or mismatched receipt invalidates the whole mark.
                logger.warning(
                    "human review scope mismatch group=%s task=%s expected=%s",
                    group_id,
                    task_id,
                    key,
                )
                owners_to_mark = None
                ready = False
                break
            ready = receipt.read.state == "ready"
            owners_to_mark = {
                covered
                for covered in receipt.covered_owners
                if deployment is None
                or deployment in receipt.owner_deployments.get(covered, frozenset())
            }
            break
        except (HumanReviewReadOnly, HumanReviewNotFound) as exc:
            # A refusal only a new finish can change; the next submitter may pass.
            logger.warning(
                "human review preparation refused group=%s task=%s (%s)",
                group_id,
                task_id,
                type(exc).__name__,
            )
            owners_to_mark = {*(owners_to_mark or set()), (group_id, task_id)}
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
            owners_to_mark = None
            mark_due = True
            break
    if owners_to_mark is not None:
        async with sessions() as session:
            await _mark_prepared(
                session,
                key,
                family,
                stamped_at,
                owners=frozenset(owners_to_mark),
                seen=seen,
            )
    elif mark_due:
        async with sessions() as session:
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
    *,
    owners: frozenset[tuple[UUID, UUID]],
    seen: list[UUID],
) -> None:
    """Record *owners* still in (*key*, *family*) as prepared through *stamped_at*;
    *seen* are the groups this pass knew of."""
    if not owners:
        return
    # Intersect *owners* with fresh `scope_key() == key` so moved groups stay due.
    groups = sa.select(RunGroup.group_id).where(scope_key() == key)
    await session.execute(
        sa.update(RunGroupTask)
        .where(
            RunGroupTask.task_id.in_(task_versions(family)),
            RunGroupTask.review_snapshot.is_not(None),
            RunGroupTask.group_id.in_(groups),
            sa.tuple_(RunGroupTask.group_id, RunGroupTask.task_id).in_(sorted(owners)),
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
