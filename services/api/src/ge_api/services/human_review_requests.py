"""Expand committed review changes into private work without claiming any owners."""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from types import SimpleNamespace
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute, aliased

from ge_api.db.tables import (
    HumanReviewCaptureState as State,
)
from ge_api.db.tables import (
    HumanReviewCollection as Round,
)
from ge_api.db.tables import (
    HumanReviewRecipient as Recipient,
)
from ge_api.db.tables import (
    HumanReviewRequest as Request,
)
from ge_api.db.tables import (
    JobSubmission,
    RunGroup,
    RunGroupAttemptSlot,
    RunGroupTask,
    Task,
)
from ge_api.db.tables import (
    RunGroupAttemptExecution as Execution,
)
from ge_api.services.human_review_access import _collection, _inventory, scope_key
from ge_api.services.job_deployment import launch_deployment
from ge_api.services.run_group_membership import group_job_membership

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Route:
    """One live owner and source job, repeated for each round in its comparison."""

    group_id: UUID
    task_id: UUID
    job_id: UUID
    deployment: str
    route_token: UUID | None
    scope_key: str
    task_org: str
    task_name: str
    private_key: str
    shared_key: str
    owner_only: bool
    prepared_at: datetime | None
    finished_at: datetime | None
    retry_at: datetime | None
    round_id: UUID | None
    pending: bool | None

    @property
    def comparison(self) -> tuple[str, str, str]:
        """The comparison across every version, independent of current job routing."""
        return self.scope_key, self.task_org, self.task_name


def resolve(
    request: Request, routes: list[Route], *, mismatch: bool = False
) -> list[Recipient]:
    """Resolve one source event against committed routes, keeping jobs independent."""
    reason = "seed_mismatch" if mismatch else request.reason
    old = request.payload or {}
    if reason not in {
        "job_finished",
        "job_retagged",
        "job_removed",
        "retry_evaluated",
        "execution_linked",
        "execution_moved",
        "execution_removed",
        "group_job_linked",
        "group_job_moved",
        "group_job_removed",
        "current_execution_changed",
        "current_execution_removed",
        "owner_created",
        "owner_contract_changed",
        "owner_due_reset",
        "owner_removed",
        "group_scope_changed",
        "group_removed",
        "pin_added",
        "pin_removed",
        "pin_changed",
        "round_created",
        "round_changed",
        "round_removed",
        "task_removed",
        "task_family_changed",
        "seed_owner",
        "seed_mismatch",
    }:
        raise ValueError(f"unknown review request {reason}")
    comparisons = set()
    for route in routes:
        if route.group_id != request.group_id:
            continue
        if (
            reason == "pin_removed"
            and not route.owner_only
            and route.scope_key != route.private_key
        ):
            comparisons.add(route.comparison)
            comparisons.add((route.private_key, route.task_org, route.task_name))
        if (
            reason == "pin_added"
            and not route.owner_only
            and route.scope_key != route.shared_key
            and route.prepared_at is not None
        ):
            comparisons.add(route.comparison)
            comparisons.add((route.shared_key, route.task_org, route.task_name))
    work: dict[tuple[UUID, UUID, UUID, str, UUID | None], Recipient] = {}

    def add(route: Route, cause: str, collection: UUID | None = None) -> None:
        """Collapse duplicate join paths within this request, never across events."""
        key = route.group_id, route.task_id, route.job_id, cause, collection
        work[key] = Recipient(
            source_request_id=request.request_id,
            group_id=route.group_id,
            task_id=route.task_id,
            scope_key=route.scope_key,
            task_org=route.task_org,
            task_name=route.task_name,
            deployment=route.deployment,
            reason=cause,
            source_job_id=route.job_id,
            source_route_token=route.route_token,
            source_collection_id=collection,
        )

    for route in routes:
        owner = (route.group_id, route.task_id) == (request.group_id, request.task_id)
        source = route.job_id == request.job_id
        if reason in {"pin_added", "pin_removed", "pin_changed"}:
            if route.comparison in comparisons:
                add(route, reason)
            elif reason != "pin_added" or route.group_id != request.group_id:
                continue
        elif request.source_table == "human_review_collections":
            current = (request.scope_key, request.task_org, request.task_name)
            previous = (
                old.get("old_scope_key"),
                old.get("old_task_org"),
                old.get("old_task_name"),
            )
            if route.comparison not in {current, previous}:
                continue
            if reason == "round_changed" and previous != current:
                add(route, reason, request.collection_id)
        elif reason in {"job_finished", "retry_evaluated"}:
            if source and (reason == "job_finished" or owner):
                add(route, reason)
            continue
        elif reason in {
            "owner_created",
            "owner_due_reset",
            "seed_owner",
            "seed_mismatch",
        }:
            if not owner:
                continue
            if reason in {"owner_due_reset", "seed_mismatch"}:
                add(route, reason)
        elif reason in {"group_job_linked", "execution_linked"}:
            if not (owner and source):
                continue
        elif reason == "job_retagged" or (
            reason == "current_execution_changed" and not old
        ):
            if not source:
                continue
        else:
            # Structural changes include the surviving peers of a vanished owner.
            add(route, reason)
        if route.round_id and route.pending:
            add(route, "artifacts_pending", route.round_id)
        if route.round_id and route.prepared_at is None:
            add(route, "joining")
        if reason in {
            "seed_owner",
            "owner_created",
            "execution_linked",
            "group_job_linked",
        }:
            since = route.prepared_at if reason == "seed_owner" else None
            if route.finished_at and (since is None or route.finished_at > since):
                add(route, "finished")
            if route.retry_at and (since is None or route.retry_at > since):
                add(route, "retry")
    return list(work.values())


def _side(private: bool) -> sa.ColumnElement[str]:
    """Use the canonical scope expression for the two sides of a pin transition."""
    return scope_key(
        SimpleNamespace(
            group_id=sa.null(),
            custom_benchmark_id=RunGroup.custom_benchmark_id,
            submitted_by=RunGroup.submitted_by,
            owner_only=sa.literal(private),
            deployment=launch_deployment(),
        )
    )


def _route_key(request: Request) -> str:
    """Group events by the join that finds their current and former routes."""
    if request.source_table == "job_submissions" or request.reason in {
        "execution_linked",
        "group_job_linked",
        "retry_evaluated",
    }:
        return "job"
    if request.source_table in {"human_review_collections", "tasks"}:
        return "family"
    if request.source_table == "run_group_task_revisions":
        return "benchmark"
    if request.source_table == "run_groups":
        return "group"
    if request.source_table == "run_group_attempt_current_executions":
        return "slot"
    if request.reason in {
        "owner_removed",
        "owner_contract_changed",
        "execution_moved",
        "execution_removed",
        "group_job_moved",
        "group_job_removed",
    }:
        return "comparison"
    return "owner"


def _affected(key: str) -> sa.ColumnElement[bool]:
    """Join requests to the same destinations for transfer and virtual selection."""
    old = Request.payload
    family = sa.tuple_(Task.org, Task.name)
    if key == "job":
        return JobSubmission.job_id == Request.job_id
    if key == "family":
        return sa.or_(
            family == sa.tuple_(Request.task_org, Request.task_name),
            family
            == sa.tuple_(old["old_task_org"].astext, old["old_task_name"].astext),
        )
    if key == "benchmark":
        pinned = aliased(RunGroup)
        return sa.and_(
            pinned.group_id == Request.group_id,
            RunGroup.custom_benchmark_id == pinned.custom_benchmark_id,
        )
    if key == "group":

        def previous(field: str, current: InstrumentedAttribute) -> sa.ColumnElement:
            """Preserve an explicit JSON null when the former value was absent."""
            return sa.case(
                (old.has_key(field), sa.cast(old[field].astext, current.type)),
                else_=current,
            )

        benchmark_id = previous("old_custom_benchmark_id", Request.custom_benchmark_id)
        submitter = previous("old_submitted_by", Request.submitted_by)
        launch = previous("old_launch_deployment", Request.launch_deployment)
        former = sa.and_(
            RunGroup.custom_benchmark_id.is_not_distinct_from(benchmark_id),
            sa.or_(
                sa.and_(
                    benchmark_id.is_not(None),
                    previous("old_owner_only", Request.owner_only).is_not(True),
                ),
                RunGroup.submitted_by == submitter,
            ),
            sa.or_(launch.is_(None), launch_deployment() == launch),
        )
        return sa.or_(RunGroup.group_id == Request.group_id, former)
    pair = sa.tuple_(RunGroupTask.group_id, RunGroupTask.task_id)
    if key == "slot":
        return sa.and_(
            RunGroupAttemptSlot.slot_id == Request.slot_id,
            pair
            == sa.tuple_(RunGroupAttemptSlot.group_id, RunGroupAttemptSlot.task_id),
        )
    current = pair == sa.tuple_(Request.group_id, Request.task_id)
    if key == "comparison":
        group_id = sa.func.coalesce(
            sa.cast(old["old_group_id"].astext, sa.Uuid), Request.group_id
        )
        task_id = sa.func.coalesce(
            sa.cast(old["old_task_id"].astext, sa.Uuid), Request.task_id
        )
        previous_key = (
            sa.select(scope_key())
            .where(RunGroup.group_id == group_id)
            .correlate(Request)
        )
        previous_family = (
            sa.select(Task.org, Task.name)
            .where(Task.task_id == task_id)
            .correlate(Request)
        )
        return sa.or_(
            current, sa.and_(scope_key().in_(previous_key), family.in_(previous_family))
        )
    return current


async def _route_batch(
    session: AsyncSession, route_key: str, ids: list[int]
) -> dict[int, list[Route]]:
    """Read all matching jobs and rounds once for requests sharing a join."""
    selected = Request.request_id == sa.any_(sa.literal(ids, sa.ARRAY(sa.BigInteger)))
    jobs = sa.select(Request.job_id).where(selected) if route_key == "job" else None
    members = group_job_membership(job_ids=jobs)
    key = scope_key()
    query = (
        sa.select(
            Request.request_id,
            RunGroup.group_id,
            RunGroupTask.task_id,
            JobSubmission.job_id,
            JobSubmission.deployment,
            JobSubmission.review_route_token,
            key,
            Task.org,
            Task.name,
            _side(True),
            _side(False),
            RunGroup.owner_only,
            RunGroupTask.review_prepared_at,
            JobSubmission.finished_at,
            Execution.automatic_retry_evaluated_at,
            Round.collection_id,
            Round.artifacts_pending,
        )
        .select_from(members)
        .join(
            RunGroupTask,
            sa.and_(
                RunGroupTask.group_id == members.c.group_id,
                RunGroupTask.task_id == members.c.task_id,
            ),
        )
        .join(RunGroup, RunGroup.group_id == RunGroupTask.group_id)
        .join(Task, Task.task_id == RunGroupTask.task_id)
        .join(JobSubmission, JobSubmission.job_id == members.c.job_id)
        .outerjoin(
            Execution,
            sa.and_(
                Execution.group_id == members.c.group_id,
                Execution.task_id == members.c.task_id,
                Execution.job_id == members.c.job_id,
            ),
        )
        .outerjoin(
            Round,
            sa.and_(
                Round.scope_key == key,
                Round.task_org == Task.org,
                Round.task_name == Task.name,
            ),
        )
        .where(
            RunGroupTask.review_snapshot.is_not(None), selected, _affected(route_key)
        )
    )
    routes: dict[int, list[Route]] = defaultdict(list)
    for request_id, *row in await session.execute(query):
        routes[request_id].append(Route(*row))
    return routes


async def _routes(session: AsyncSession, request: Request) -> list[Route]:
    """Transfer one locked request using the same joins as the backlog."""
    routes = await _route_batch(session, _route_key(request), [request.request_id])
    return routes.get(request.request_id, [])


async def _seed(session: AsyncSession, limit: int) -> None:
    """Append one page of recovery events and advance the cursor atomically."""
    state = await session.get(State, True)
    if state is None:
        state = State(id=True)
        session.add(state)
    if state.seed_completed_at is not None:
        return
    pair = (RunGroupTask.group_id, RunGroupTask.task_id)
    query = sa.select(*pair).where(RunGroupTask.review_snapshot.is_not(None))
    if state.seed_cursor_group_id is not None:
        query = query.where(
            sa.tuple_(*pair)
            > (
                state.seed_cursor_group_id,
                state.seed_cursor_task_id,
            )
        )
    owners = (await session.execute(query.order_by(*pair).limit(limit))).all()
    for group_id, task_id in owners:
        session.add(
            Request(
                source_table="run_group_tasks",
                reason="seed_owner",
                group_id=group_id,
                task_id=task_id,
            )
        )
        state.seed_cursor_group_id, state.seed_cursor_task_id = group_id, task_id
    state.updated_at = sa.func.now()
    if len(owners) < limit:
        state.seed_completed_at = sa.func.now()
    await session.flush()


async def _resolve_request(
    session: AsyncSession, request: Request, routes: list[Route]
) -> list[Recipient]:
    """Use the same committed inputs for both transfer and virtual selection."""
    mismatch = False
    if request.reason == "seed_owner" and routes:
        route = routes[0]
        group = await session.get(RunGroup, route.group_id, populate_existing=True)
        if group is not None:
            scope, _, rows, digest = await _inventory(session, group, route.task_id)
            latest = await _collection(
                session, scope, (route.task_org, route.task_name)
            )
            if rows and (
                latest.inventory_digest != digest
                if latest
                else route.prepared_at is not None
            ):
                mismatch = True
    return resolve(request, routes, mismatch=mismatch)


async def unresolved_owners(
    session: AsyncSession, deployment: str
) -> set[tuple[UUID, UUID]]:
    """Include the whole raw tail, even a locked request or late lower ID."""
    owners: set[tuple[UUID, UUID]] = set()
    batches: dict[str, list[Request]] = defaultdict(list)
    # Only virtual selection can collapse equivalent effects. Transfer still
    # consumes each raw ID independently, including late lower IDs.
    effects = sa.select(Request).distinct(
        Request.source_table,
        Request.reason,
        Request.group_id,
        Request.task_id,
        Request.job_id,
        Request.slot_id,
        Request.collection_id,
        Request.scope_key,
        Request.task_org,
        Request.task_name,
        Request.custom_benchmark_id,
        Request.submitted_by,
        Request.launch_deployment,
        Request.owner_only,
        Request.payload,
    )
    for request in await session.scalars(effects):
        batches[_route_key(request)].append(request)
    for key, batch in batches.items():
        try:
            async with session.begin_nested():
                routes = await _route_batch(session, key, [r.request_id for r in batch])
        except sa.exc.SQLAlchemyError as exc:
            logger.warning("review %s routes unresolved (%s)", key, type(exc).__name__)
            continue
        for request in batch:
            matched = routes.get(request.request_id, [])
            try:
                if request.reason == "seed_owner" and matched:
                    async with session.begin_nested():
                        work = await _resolve_request(session, request, matched)
                else:
                    work = resolve(request, matched)
            except Exception as exc:  # noqa: BLE001 -- leave this ID for the next event
                logger.warning(
                    "review request %s unresolved (%s)",
                    request.request_id,
                    type(exc).__name__,
                )
                continue
            owners.update(
                (r.group_id, r.task_id) for r in work if r.deployment == deployment
            )
    return owners


async def _repair_destinations(session: AsyncSession, request: Request) -> None:
    """Move existing work with its owner and retire only vanished destinations."""
    r = Recipient
    old = request.payload or {}
    # asyncpg accepts the UUID strings produced by jsonb_build_object in
    # both repair predicates, including a move with two former IDs.
    affected = sa.or_(
        r.group_id.in_([request.group_id, old.get("old_group_id")]),
        r.task_id == request.task_id if request.source_table == "tasks" else sa.false(),
        r.source_job_id.in_([request.job_id, old.get("old_job_id")]),
    )
    members = group_job_membership()
    live = sa.exists().where(
        members.c.group_id == r.group_id,
        members.c.task_id == r.task_id,
        members.c.job_id == r.source_job_id,
        RunGroupTask.group_id == r.group_id,
        RunGroupTask.task_id == r.task_id,
        RunGroupTask.review_snapshot.is_not(None),
    )
    # File retries belong to the original comparison. Resolution supplies the
    # standing reasons for every surviving peer on either side.
    same = sa.and_(
        RunGroup.group_id == r.group_id,
        Task.task_id == r.task_id,
        scope_key() == r.scope_key,
        Task.org == r.task_org,
        Task.name == r.task_name,
    )
    await session.execute(
        sa.delete(r)
        .where(
            affected,
            sa.or_(
                ~live,
                sa.and_(r.reason == "artifacts_pending", ~sa.exists().where(same)),
            ),
        )
        .execution_options(synchronize_session=False)
    )
    await session.execute(
        sa.update(r)
        .where(
            affected, RunGroup.group_id == r.group_id, Task.task_id == r.task_id, ~same
        )
        .values(scope_key=scope_key(), task_org=Task.org, task_name=Task.name)
        .execution_options(synchronize_session=False)
    )


async def _transfer(session: AsyncSession, request: Request) -> None:
    """Replace this exact raw ID with recipients, preserving independent older work."""
    work = await _resolve_request(session, request, await _routes(session, request))
    if request.reason in {
        "job_removed",
        "group_removed",
        "group_scope_changed",
        "task_removed",
        "task_family_changed",
        "pin_added",
        "pin_removed",
        "pin_changed",
        "owner_removed",
        "owner_contract_changed",
        "group_job_moved",
        "group_job_removed",
        "execution_moved",
        "execution_removed",
    }:
        await _repair_destinations(session, request)
    if request.reason == "job_retagged":
        job = await session.get(JobSubmission, request.job_id, populate_existing=True)
        if job is not None:
            await session.execute(
                sa.update(Recipient)
                .where(Recipient.source_job_id == request.job_id)
                .values(
                    deployment=job.deployment, source_route_token=job.review_route_token
                )
            )
    if request.source_table == "human_review_collections":
        await session.execute(
            sa.delete(Recipient).where(
                Recipient.source_collection_id == request.collection_id,
                Recipient.reason == "artifacts_pending",
                ~sa.exists().where(
                    Round.collection_id == request.collection_id,
                    Round.scope_key == Recipient.scope_key,
                    Round.task_org == Recipient.task_org,
                    Round.task_name == Recipient.task_name,
                    Round.artifacts_pending,
                ),
            )
        )
    session.add_all(work)
    await session.delete(request)


async def expand_requests(session: AsyncSession, limit: int) -> None:
    """Serialize private transfers and move failures behind untouched work."""
    if not await session.scalar(
        sa.select(
            sa.func.pg_try_advisory_xact_lock(
                sa.func.hashtext("human_review_requests"), 0
            )
        )
    ):
        return
    await _seed(session, limit)
    requests = await session.scalars(
        sa.select(Request)
        .order_by(Request.last_attempted_at.nulls_first(), Request.request_id)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    for request in requests:
        request_id = request.request_id
        try:
            async with session.begin_nested():
                await _transfer(session, request)
        except Exception as exc:  # noqa: BLE001 -- one failure cannot strand other work
            logger.warning(
                "review request %s deferred (%s)", request_id, type(exc).__name__
            )
            await session.execute(
                sa.update(Request)
                .where(Request.request_id == request_id)
                .values(last_attempted_at=sa.func.clock_timestamp())
            )
    await session.commit()
