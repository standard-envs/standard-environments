"""Expand committed review changes into private work without claiming any owners."""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import AsyncIterator, Sequence
from contextlib import AsyncExitStack, nullcontext
from dataclasses import dataclass
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncResult, AsyncSession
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
    request: Request,
    routes: list[Route],
    *,
    mismatch: bool = False,
    pin_peer: bool = False,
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
            if pin_peer or route.comparison in comparisons:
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


def _route_query(route_key: str, ids: list[int]) -> sa.Select[Any]:
    """Keep each source and round contiguous even when a fetch splits them."""
    selected = Request.request_id == sa.any_(sa.literal(ids, sa.ARRAY(sa.BigInteger)))
    jobs = sa.select(Request.job_id).where(selected) if route_key == "job" else None
    members = group_job_membership(job_ids=jobs)
    key = scope_key()
    peer: sa.ColumnElement[bool] = sa.false()
    if route_key == "benchmark":
        # A pin may move a prepared group between scopes. Resolve both sides
        # over the entire family before fetching any of its peers.
        other = sa.case(
            (Request.reason == "pin_removed", _side(True)), else_=_side(False)
        )
        moved = sa.and_(
            RunGroup.group_id == Request.group_id,
            ~RunGroup.owner_only,
            key != other,
            sa.or_(
                Request.reason == "pin_removed",
                sa.and_(
                    Request.reason == "pin_added",
                    RunGroupTask.review_prepared_at.is_not(None),
                ),
            ),
        )
        family = (Request.request_id, Task.org, Task.name)
        peer = sa.or_(
            *(
                key == sa.func.max(side).filter(moved).over(partition_by=family)
                for side in (key, other)
            )
        )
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
            peer,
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
    return query.order_by(
        Request.request_id,
        RunGroup.group_id,
        RunGroupTask.task_id,
        JobSubmission.job_id,
        Round.collection_id,
    )


class _Routes:
    """Merge the ordered request page with one server cursor per join key."""

    def __init__(self, rows: AsyncResult[Any]):
        """Hold at most one lookahead row beyond the current request."""
        self.rows = rows.__aiter__()
        self.row: Any = None
        self.failed = False

    async def for_request(self, request_id: int) -> AsyncIterator[tuple[Route, bool]]:
        """Skip the rest of a failed ID and stop before the next ID."""
        while True:
            if self.row is None:
                self.failed = True
                self.row = await anext(self.rows, None)
                self.failed = False
            if self.row is None or self.row[0] > request_id:
                return
            row, self.row = self.row, None
            if row[0] == request_id:
                yield Route(*row[1:-1]), row[-1]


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


async def _seed_mismatch(session: AsyncSession, route: Route) -> bool:
    """Check the inventory once per seed owner, even across many rounds."""
    group = await session.get(RunGroup, route.group_id, populate_existing=True)
    if group is None:
        return False
    scope, _, rows, digest = await _inventory(session, group, route.task_id)
    latest = await _collection(session, scope, (route.task_org, route.task_name))
    return bool(rows) and (
        latest.inventory_digest != digest if latest else route.prepared_at is not None
    )


async def _work(
    session: AsyncSession, request: Request, routes: _Routes
) -> AsyncIterator[Recipient]:
    """Collapse repeated join paths within a source without retaining its rounds."""
    resolve(request, [])
    mismatch = None
    previous = None
    standing: set[str] = set()
    last_pending = None
    async for route, peer in routes.for_request(request.request_id):
        if request.reason == "seed_owner" and mismatch is None:
            mismatch = await _seed_mismatch(session, route)
        source = route.group_id, route.task_id, route.job_id
        if source != previous:
            previous = source
            standing.clear()
            last_pending = None
        for item in resolve(request, [route], mismatch=bool(mismatch), pin_peer=peer):
            if item.reason == "artifacts_pending":
                if last_pending == item.source_collection_id:
                    continue
                last_pending = item.source_collection_id
            elif item.reason in standing:
                continue
            else:
                standing.add(item.reason)
            yield item


async def unresolved_owners(
    session: AsyncSession, deployment: str, limit: int
) -> AsyncIterator[set[tuple[UUID, UUID]]]:
    """Stream all virtual effects, including locked requests and late lower IDs."""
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
    stream = await session.stream_scalars(effects.execution_options(yield_per=limit))
    try:
        async for page in stream.partitions(limit):
            async for owners in _page(
                session, sorted(page, key=lambda r: r.request_id), limit, deployment
            ):
                yield owners
    finally:
        await stream.close()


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


async def _repair(session: AsyncSession, request: Request) -> None:
    """Repair prior destinations before delivering this event."""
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


async def _page(
    session: AsyncSession,
    requests: Sequence[Request],
    limit: int,
    deployment: str | None = None,
) -> AsyncIterator[set[tuple[UUID, UUID]]]:
    """Transfer exact IDs or report virtual owners from the same ordered streams."""
    batches: dict[str, list[int]] = defaultdict(list)
    for request in requests:
        batches[_route_key(request)].append(request.request_id)
    cursors: dict[str, _Routes] = {}
    owners: set[tuple[UUID, UUID]] = set()
    async with AsyncExitStack() as stack:
        for key, ids in batches.items():
            try:
                async with session.begin_nested():
                    result = await session.stream(
                        _route_query(key, ids).execution_options(yield_per=limit)
                    )
                    stack.push_async_callback(result.close)
                    cursors[key] = _Routes(result)
            except sa.exc.SQLAlchemyError as exc:
                logger.warning(
                    "review %s routes unresolved (%s)", key, type(exc).__name__
                )
        for request in requests:
            request_id = request.request_id
            routes = cursors.get(_route_key(request))
            try:
                if routes is None or routes.failed:
                    raise ValueError("unavailable review routes")
                async with (
                    session.begin_nested()
                    if deployment is None or request.reason == "seed_owner"
                    else nullcontext()
                ):
                    work = []
                    if deployment is None:
                        await _repair(session, request)
                    async for item in _work(session, request, routes):
                        if deployment is None:
                            work.append(item)
                            if len(work) >= limit:
                                session.add_all(work)
                                await session.flush()
                                work = []
                        elif item.deployment == deployment:
                            owners.add((item.group_id, item.task_id))
                            if len(owners) >= limit:
                                yield owners
                                owners = set()
                    if deployment is None:
                        if work:
                            session.add_all(work)
                        await session.delete(request)
            except Exception as exc:  # noqa: BLE001 -- isolate a failed event
                logger.warning(
                    "review request %s deferred (%s)", request_id, type(exc).__name__
                )
                if deployment is None:
                    await session.execute(
                        sa.update(Request)
                        .where(Request.request_id == request_id)
                        .values(last_attempted_at=sa.func.clock_timestamp())
                    )
    if owners:
        yield owners


async def expand_requests(session: AsyncSession, limit: int) -> bool:
    """Return whether the pass reached its end without losing the transfer lock."""
    high = last = None
    while await session.scalar(
        sa.select(
            sa.func.pg_try_advisory_xact_lock(
                sa.func.hashtext("human_review_requests"), 0
            )
        )
    ):
        if high is None:
            await _seed(session, limit)
            high = await session.scalar(sa.select(sa.func.max(Request.request_id)))
            if high is None:
                await session.commit()
                return True
        query = sa.select(Request).where(Request.request_id <= high)
        if last is not None:
            query = query.where(Request.request_id > last)
        page = list(
            await session.scalars(
                query.order_by(Request.request_id)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        )
        if not page:
            if last is None:
                await session.commit()
            return True
        last = page[-1].request_id
        async for _ in _page(session, page, limit):
            pass
        await session.commit()
    return False
