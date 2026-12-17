"""Event-triggered review preparation and the single bounded repair sweep."""

from __future__ import annotations

import logging
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, NamedTuple
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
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
from ge_api.services.human_review_access import (
    HumanReviewConflict,
    ReviewOwner,
    ReviewRoute,
    TaskFamily,
    lock_review_routes,
    review_route_query,
    review_routes,
    scope_key,
    task_versions,
)
from ge_api.services.human_review_preparation import (
    HumanReviewPreparationReceipt,
    fence_preparation,
    prepare_human_review_with_receipt,
)
from ge_api.services.human_review_requests import expand_requests, unresolved_owners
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


def _delivered(deployed: sa.Exists) -> sa.Exists:
    """Follow the source job even before a retag request moves the stored route."""
    recipient = HumanReviewRecipient
    return sa.exists().where(
        recipient.group_id == RunGroupTask.group_id,
        recipient.task_id == RunGroupTask.task_id,
        recipient.scope_key == scope_key(),
        recipient.task_org == Task.org,
        recipient.task_name == Task.name,
        deployed.where(JobSubmission.job_id == recipient.source_job_id).correlate(
            RunGroupTask, recipient
        ),
    )


def _temporary(name: str, *columns: sa.Column[Any], unique: bool = True) -> sa.Table:
    """Keep temporary table definitions local to this worker, outside Alembic."""
    return sa.Table(
        name,
        sa.MetaData(),
        sa.Column("group_id", sa.Uuid, primary_key=unique),
        sa.Column("task_id", sa.Uuid, primary_key=unique),
        *columns,
        schema="pg_temp",
        prefixes=["TEMPORARY"],
    )


_RAW = _temporary("review_raw")
_ELIGIBLE = _temporary(
    "review_eligible",
    *(sa.Column(name, sa.Text) for name in ("submitter", "scope", "org", "name")),
)
_EVIDENCE = _temporary(
    "review_evidence",
    sa.Column("job_id", sa.Uuid),
    sa.Column("deployment", sa.Text),
    sa.Column("token", sa.Uuid),
    sa.Column("slot", sa.Uuid),
    sa.Column("attempt", sa.Integer),
    sa.Column("is_current", sa.Boolean),
    unique=False,
)
_STAGING = (_RAW, _ELIGIBLE, _EVIDENCE)


@asynccontextmanager
async def _backlog_session(
    sessions: async_sessionmaker[AsyncSession],
) -> AsyncIterator[AsyncSession]:
    """Keep the temporary relations on one backend across snapshot and claim."""
    async with sessions.kw["bind"].connect() as conn:
        try:
            for table in _STAGING:
                await conn.execute(sa.schema.CreateTable(table))
            await conn.commit()
            async with sessions(bind=conn) as session:
                yield session
        finally:
            failed = sys.exception() is not None
            try:
                await conn.rollback()
                for table in _STAGING:
                    await conn.execute(sa.schema.DropTable(table, if_exists=True))
                await conn.commit()
            except BaseException:
                await conn.invalidate()
                if not failed:
                    raise


async def _backlog(
    session: AsyncSession,
    deployment: str,
    base: sa.Select[Any],
    due: sa.ColumnElement[bool],
    deployed: sa.Exists,
    limit: int,
) -> None:
    """Freeze all eligible identities and routes without holding owner locks."""
    await session.execute(
        sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
    )
    async for owners in unresolved_owners(session, deployment, limit):
        await session.execute(
            insert(_RAW).values(list(owners)).on_conflict_do_nothing()
        )
    raw = sa.tuple_(RunGroupTask.group_id, RunGroupTask.task_id).in_(sa.select(_RAW))
    eligible = (
        base.limit(None)
        .order_by(None)
        .with_only_columns(*list(base.selected_columns)[:6])
        .where(sa.or_(due, _delivered(deployed), sa.and_(deployed, raw)))
    )
    await session.execute(_ELIGIBLE.insert().from_select(_ELIGIBLE.c.keys(), eligible))
    routes = review_route_query(sa.select(_ELIGIBLE.c.group_id, _ELIGIBLE.c.task_id))
    await session.execute(_EVIDENCE.insert().from_select(_EVIDENCE.c.keys(), routes))
    await session.commit()


async def _changed_routes(
    session: AsyncSession, owners: list[ReviewOwner]
) -> set[ReviewOwner]:
    """Compare both directions for only the locked owners, including nullable tokens."""
    old = sa.select(_EVIDENCE).where(
        sa.tuple_(_EVIDENCE.c.group_id, _EVIDENCE.c.task_id).in_(owners)
    )
    live = sa.select(review_route_query(owners).subquery())
    changes = sa.union_all(old.except_(live), live.except_(old)).subquery()
    return {
        tuple(row)
        for row in await session.execute(
            sa.select(changes.c.group_id, changes.c.task_id).distinct()
        )
    }


def _pending() -> sa.ColumnElement[bool]:
    """Raw requests waiting or seeding unfinished: work only the resolver can place."""
    return sa.or_(
        sa.exists().select_from(HumanReviewRequest),
        ~sa.exists().where(HumanReviewCaptureState.seed_completed_at.is_not(None)),
    )


async def _is_idle(session: AsyncSession, deployment: str) -> bool:
    """One statement, one snapshot: nothing raw, seeding done, no recipient here."""
    here = sa.exists().where(HumanReviewRecipient.deployment == deployment)
    answer = await session.execute(sa.select(~sa.or_(_pending(), here)))
    return bool(answer.scalar_one())


def _sweep(
    base: sa.Select[Any],
    pick: sa.Select[Any],
    due: sa.ColumnElement[bool],
    deployed: sa.Exists,
) -> sa.Select[Any]:
    """Lock the combined pick only when no raw work needs virtual resolution."""
    routed = _delivered(deployed)
    # A shadow row carries an owner but no claim timestamp. The work signal
    # carries neither. Only the locked branch can produce a timestamp.
    shadow = base.where(routed).add_columns(sa.null())
    pending = _pending()
    signal = sa.select(*(sa.null() for _ in pick.selected_columns)).where(pending)
    # PostgreSQL disallows FOR UPDATE on UNION arms. Only the pick CTE takes locks.
    locked = pick.where(~pending, sa.or_(due, routed)).cte("review_pick")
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
    token: UUID,
    *,
    backlog: bool = False,
) -> tuple[list[Any], bool]:
    """Rank once and commit attempts for fresh, locked owners."""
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
    due = finished if job_id else sa.or_(finished, publishing, joining)
    pick = base.add_columns(sa.func.now().label("claimed_at")).with_for_update(
        of=RunGroupTask, skip_locked=True
    )
    async with _backlog_session(sessions) if backlog else sessions() as session:
        if backlog:
            await _backlog(session, deployment, base, due, deployed, limit)
            # A retained execution can outlive the launch link that supplied
            # a legacy group's deployment, leaving its scope NULL in both reads.
            pick = pick.where(
                sa.exists().where(
                    RunGroup.group_id == _ELIGIBLE.c.group_id,
                    RunGroupTask.task_id == _ELIGIBLE.c.task_id,
                    RunGroup.submitted_by == _ELIGIBLE.c.submitter,
                    scope_key().is_not_distinct_from(_ELIGIBLE.c.scope),
                    Task.org == _ELIGIBLE.c.org,
                    Task.name == _ELIGIBLE.c.name,
                )
            )
        expand = False
        result = None
        if not backlog and job_id is None:
            try:
                # Idle ends the pass before any history is read: the capture
                # triggers are the due-work signal then (ADR-0055 section 7). A
                # probe error takes the same plain due pick as a failed shadow read.
                if await _is_idle(session, deployment):
                    await session.rollback()
                    logger.info("human review idle deployment=%s", deployment)
                    return [], False
                result = (
                    await session.execute(_sweep(base, pick, due, deployed))
                ).all()
            except sa.exc.SQLAlchemyError as exc:
                await session.rollback()
                logger.warning(
                    "human review shadow read failed (%s)", type(exc).__name__
                )
        if result is None:
            if not backlog:
                pick = pick.where(due)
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
        if backlog and kept:
            changed = await _changed_routes(session, [(r[0], r[1]) for r in kept])
            kept = [row for row in kept if row[:2] not in changed]
        if not kept:
            return [], expand
        await session.execute(
            sa.update(RunGroupTask)
            .where(
                sa.tuple_(RunGroupTask.group_id, RunGroupTask.task_id).in_(
                    [(row[0], row[1]) for row in kept]
                )
            )
            .values(review_last_attempted_at=sa.func.now(), review_claim_token=token)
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
    token = uuid4()
    kept, expand = await _claim_reviews(sessions, deployment, job_id, limit, token)
    if expand:
        try:
            async with sessions() as session:
                finished_pass = await expand_requests(session, limit)
        except Exception as exc:  # noqa: BLE001 -- shadow work never suppresses preparation
            logger.warning(
                "human review shadow expansion failed (%s)", type(exc).__name__
            )
        else:
            if finished_pass:
                kept, expand = await _claim_reviews(
                    sessions, deployment, None, limit, token
                )
        if expand and not kept:
            kept, _ = await _claim_reviews(
                sessions, deployment, None, limit, token, backlog=True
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
            token=token,
        )
    return prepared


def _valid_receipt(
    receipt: Any,
    key: str,
    family: TaskFamily,
    owner: tuple[UUID, UUID],
    deployment: str,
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
    return deployment in receipt.owner_deployments.get(owner, frozenset())


class _Credit(NamedTuple):
    """The claim and exact work observed before any submitter reads inventory."""

    token: UUID
    claimed: frozenset[ReviewOwner]
    deployment: str
    states: Mapping[ReviewOwner, tuple[UUID | None, datetime | None, datetime | None]]
    routes: frozenset[ReviewRoute]
    ids: dict[int, ReviewOwner]


async def _observed_ids(
    session: AsyncSession,
    key: str,
    family: TaskFamily,
    deployment: str,
    routes: frozenset[ReviewRoute],
) -> dict[int, ReviewOwner]:
    """Freeze only matching recipient generations, leaving file retries to transfer."""
    r = HumanReviewRecipient
    rows = await session.execute(
        sa.select(
            r.recipient_id,
            r.group_id,
            r.task_id,
            r.source_job_id,
            r.source_route_token,
            r.reason,
        ).where(
            r.deployment == deployment,
            r.scope_key == key,
            r.task_org == family[0],
            r.task_name == family[1],
        )
    )
    sources = {
        (route.owner, route.job_id, route.token)
        for route in routes
        if route.deployment == deployment
    }
    return {
        rid: (group, task)
        for rid, group, task, job, generation, reason in rows
        if reason != "artifacts_pending" and ((group, task), job, generation) in sources
    }


async def _owner_states(
    session: AsyncSession,
    key: str,
    family: TaskFamily,
    owners: frozenset[ReviewOwner] | None = None,
) -> dict[ReviewOwner, tuple[UUID | None, datetime | None, datetime | None]]:
    """Read scope siblings, taking ordered owner locks only for a mark."""
    t = RunGroupTask
    statement = sa.select(
        t.group_id,
        t.task_id,
        t.review_claim_token,
        t.review_prepared_at,
        t.review_last_attempted_at,
    ).where(
        t.review_snapshot.is_not(None),
        t.task_id.in_(task_versions(family)),
        t.group_id.in_(sa.select(RunGroup.group_id).where(scope_key() == key)),
    )
    if owners is not None:
        statement = (
            statement.where(sa.tuple_(t.group_id, t.task_id).in_(sorted(owners)))
            .order_by(t.group_id, t.ordinal)
            .with_for_update(of=t, nowait=True)
        )
    return {
        (g, t_id): (token, stamp, attempted)
        for g, t_id, token, stamp, attempted in await session.execute(statement)
    }


async def _observe(
    session: AsyncSession,
    key: str,
    family: TaskFamily,
    deployment: str,
    candidates: list[_Candidate],
    token: UUID,
) -> _Credit:
    """Snapshot owner state and recipients before the first inventory read."""
    states = await _owner_states(session, key, family)
    routes = await review_routes(session, states.keys())
    ids = await _observed_ids(session, key, family, deployment, routes)
    claimed = frozenset((c.group_id, c.task_id) for c in candidates)
    return _Credit(token, claimed, deployment, states, routes, ids)


async def _prepare_scope(
    sessions: async_sessionmaker[AsyncSession],
    prepare: _Prepare,
    key: str,
    family: TaskFamily,
    candidates: list[_Candidate],
    stamped_at: datetime,
    *,
    deployment: str,
    token: UUID,
) -> bool:
    """Prepare one scope's task as the first submitter allowed to, mark verified owners
    settled, skip marking on mismatch, or mark due after a failure."""
    async with sessions() as session:
        credit = await _observe(session, key, family, deployment, candidates, token)
    proof = None
    owners_to_mark: set[tuple[UUID, UUID]] | None = None
    mark_due = False
    ready = False
    queue, widened = list(candidates), False
    seen = [(row.group_id, row.task_id) for row in candidates]
    while queue:
        group_id, task_id, owner = queue.pop(0)
        if (group_id, task_id) not in seen:
            seen.append((group_id, task_id))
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
            proof = receipt
            ready = receipt.read.state == "ready"
            owners_to_mark = {
                covered
                for covered in receipt.covered_owners
                if deployment in receipt.owner_deployments.get(covered, frozenset())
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
            try:
                marked = await _mark_prepared(
                    session,
                    key,
                    family,
                    stamped_at,
                    credit,
                    proof,
                    owners=frozenset(owners_to_mark),
                    seen=seen,
                )
            except (HumanReviewConflict, sa.exc.DBAPIError) as exc:
                await session.rollback()
                logger.warning("human review mark deferred (%s)", type(exc).__name__)
                return False
            ready = ready and bool(marked)
    elif mark_due:
        async with sessions() as session:
            await _mark_due(
                session, [(row.group_id, row.task_id) for row in candidates], token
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
    credit: _Credit,
    receipt: HumanReviewPreparationReceipt | None,
    *,
    owners: frozenset[ReviewOwner],
    seen: list[ReviewOwner],
) -> bool:
    """Stamp only stable, covered owners and consume their exact observed work."""
    if not owners:
        return False
    locked = await _owner_states(session, key, family, owners)
    routes = frozenset(r for r in credit.routes if r.owner in locked)
    local = {r.owner for r in routes if r.deployment == credit.deployment}
    eligible = {
        owner
        for owner, state in locked.items()
        if owner in local
        and state == credit.states.get(owner)
        and (owner not in credit.claimed or state[0] == credit.token)
        and (state[1] is not None or owner in seen)
    }
    if not eligible:
        return False
    if receipt is not None and receipt.routes != frozenset(
        r for r in credit.routes if r.owner in receipt.covered_owners
    ):
        return False
    t = RunGroupTask
    pair = sa.tuple_(t.group_id, t.task_id)
    updated = await session.execute(
        sa.update(t)
        .where(
            t.task_id.in_(task_versions(family)),
            t.review_snapshot.is_not(None),
            t.group_id.in_(sa.select(RunGroup.group_id).where(scope_key() == key)),
            pair.in_(sorted(eligible)),
            sa.or_(
                t.review_prepared_at.is_not(None),
                pair.in_(sorted(set(seen) & eligible)),
            ),
        )
        .values(review_prepared_at=stamped_at, review_claim_token=None)
        .returning(t.group_id, t.task_id)
    )
    marked = {(g, task) for g, task in updated}
    if not marked:
        return False
    ids = [rid for rid, owner in credit.ids.items() if owner in marked]
    if ids:
        r = HumanReviewRecipient
        await session.execute(
            sa.delete(r).where(
                r.recipient_id.in_(
                    sa.select(r.recipient_id)
                    .where(r.recipient_id.in_(ids))
                    .order_by(r.recipient_id)
                    .with_for_update(nowait=True)
                    .correlate(None)
                ),
                r.deployment == credit.deployment,
                r.scope_key == key,
                r.task_org == family[0],
                r.task_name == family[1],
            )
        )
    if receipt is not None:
        await fence_preparation(
            session, receipt.read.group_id, receipt.read.task_id, receipt
        )
    else:
        await lock_review_routes(session, routes, family)
        if await review_routes(session, locked.keys()) != routes:
            raise HumanReviewConflict("refused route changed")
    if not marked <= (await _owner_states(session, key, family)).keys():
        raise HumanReviewConflict("credited owner left scope")
    await session.commit()
    return True


async def _mark_due(
    session: AsyncSession, launches: list[ReviewOwner], token: UUID
) -> None:
    """Only the attempt still owning a claim may reset the compatibility stamp."""
    await session.execute(
        sa.update(RunGroupTask)
        .where(
            sa.tuple_(RunGroupTask.group_id, RunGroupTask.task_id).in_(launches),
            RunGroupTask.review_claim_token == token,
        )
        .values(review_prepared_at=None, review_claim_token=None)
    )
    await session.commit()
