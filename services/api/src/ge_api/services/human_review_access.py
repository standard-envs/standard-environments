"""Shared review authorization, evidence invariants and collection inventory."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, NamedTuple
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import in_arrays, uuid_array
from ge_api.db.tables import (
    JobSubmission,
    RunGroup,
    RunGroupTarget,
    RunGroupTask,
    Task,
    Trial,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmark
from ge_api.db.tables.human_reviews import (
    HumanReviewCollection,
    HumanReviewSample,
)
from ge_api.db.tables.run_groups import (
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptSlot,
    RunGroupReviewEvent,
    RunGroupTaskRevision,
)
from ge_api.services import run_visibility
from ge_api.services.benchmark_access import benchmark_access, private_group
from ge_api.services.human_review_contract import (
    WAITING_ARTIFACT_CODES as _WAITING_ARTIFACT_CODES,
)
from ge_api.services.job_deployment import launch_deployment
from ge_api.services.lock_order import lock_keys
from ge_api.services.run_group_membership import MEMBERSHIP_TABLES
from ge_api.services.run_groups import can_see_run_group
from ge_api.services.visibility import trial_visible_to, visible_to
from ge_core.ports.identity import Principal
from ge_core.ports.runner import RunStatus

PRESENTATION_POLICY = "ge-blind-html-v1"
_TERMINAL = {RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED}
_READ_ONLY = "this benchmark is read-only"
_EDIT_REQUIRED = "benchmark Edit access is required to record your review"


class HumanReviewNotFound(LookupError):
    """A review or any of its evidence is outside the caller's current access."""


class HumanReviewConflict(ValueError):
    """Readiness, frozen identity or expected revision prevents the command."""


class HumanReviewReadOnly(PermissionError):
    """A View recipient may inspect but cannot record a personal outcome."""


def _read_only(
    archived_at: datetime | None, deletion_started_at: datetime | None
) -> bool:
    """An archived benchmark, or one whose deletion started, takes no review writes."""
    return archived_at is not None or deletion_started_at is not None


def _digest(value: Any) -> str:
    """Hash canonical public snapshots without depending on object insertion order."""
    return "sha256:" + hashlib.sha256(_json(value)).hexdigest()


def _json(value: Any) -> bytes:
    """Serialize one immutable snapshot deterministically."""
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()


def _label(ordinal: int) -> str:
    """Name arbitrary candidate counts with spreadsheet-style opaque letters."""
    result = ""
    while ordinal >= 0:
        result = chr(65 + ordinal % 26) + result
        ordinal = ordinal // 26 - 1
    return result


async def _authorize(
    session: AsyncSession,
    principal: Principal,
    group_id: UUID,
    task_id: UUID | None,
    *,
    write: bool = False,
) -> tuple[RunGroup, bool]:
    """Resolve the entry group's, benchmark's and task's access for the caller."""
    group = await session.get(RunGroup, group_id)
    if group is None:
        raise HumanReviewNotFound("no human review group")
    can_write = group.submitted_by == principal.user_id
    if group.custom_benchmark_id is not None:
        found = (
            await session.execute(
                sa.select(
                    CustomBenchmark, benchmark_access(principal, edit=True)
                ).where(
                    CustomBenchmark.benchmark_id == group.custom_benchmark_id,
                    benchmark_access(principal),
                )
            )
        ).first()
        if found is None:
            raise HumanReviewNotFound("no human review benchmark")
        benchmark, can_write = found
        if _read_only(benchmark.archived_at, benchmark.deletion_started_at):
            can_write = False
            if write:
                raise HumanReviewReadOnly(_READ_ONLY)
    task_query = (
        sa.select(Task)
        .join(RunGroupTask, RunGroupTask.task_id == Task.task_id)
        .where(RunGroupTask.group_id == group_id)
        .order_by(Task.task_id)
    )
    if task_id is not None:
        task_query = task_query.where(Task.task_id == task_id)
    tasks = list(await session.scalars(task_query))
    if not tasks or not await can_see_run_group(session, group, principal):
        raise HumanReviewNotFound("no human review group")
    visible = set(
        await session.scalars(
            sa.select(Task.task_id).where(
                Task.task_id.in_([task.task_id for task in tasks]),
                visible_to(principal),
            )
        )
    )
    if len(visible) != len(tasks):
        raise HumanReviewNotFound("no human review task")
    if write and not can_write:
        raise HumanReviewReadOnly(_EDIT_REQUIRED)
    return group, can_write


@dataclass(frozen=True)
class _Scope:
    """Run groups compared together: a benchmark's shared groups, or one owner's own,
    launched by one deployment, whose worker can read their runs' files."""

    benchmark_id: UUID | None
    owner_id: str | None
    deployment: str
    # Read from `scope_key`, so rounds and the worker's sweep spell it one way.
    key: str


def scope_key(group: Any = RunGroup) -> sa.ColumnElement[str]:
    """Compute a group's review scope key in SQL, the one place its layout is set."""
    benchmark = sa.literal("benchmark:") + sa.cast(group.custom_benchmark_id, sa.Text)
    owner = sa.literal("owner:") + group.submitted_by
    deployment = sa.literal(":deployment:") + launch_deployment(group)
    return (
        sa.case(
            (group.custom_benchmark_id.is_(None), owner),
            (private_group(group), benchmark + sa.literal(":") + owner),
            else_=benchmark,
        )
        + deployment
    )


async def _scope(session: AsyncSession, group: RunGroup) -> _Scope:
    """Shared groups compare across the benchmark; private ones with the owner's."""
    private, deployment, key = (
        await session.execute(
            sa.select(private_group(), launch_deployment(), scope_key()).where(
                RunGroup.group_id == group.group_id
            )
        )
    ).one()
    if group.custom_benchmark_id is None:
        return _Scope(None, group.submitted_by, deployment, key)
    return _Scope(
        group.custom_benchmark_id,
        group.submitted_by if private else None,
        deployment,
        key,
    )


def _groups_in(scope: _Scope) -> sa.ColumnElement[bool]:
    """Filter run groups to *scope*."""
    # Indexed predicates rather than `scope_key() == scope.key`, whose correlated
    # subqueries would run for every run group the filter considers.
    # One worker reads one deployment's buckets, so groups across two never compare.
    same_deployment = launch_deployment() == scope.deployment
    if scope.benchmark_id is None:
        return sa.and_(
            RunGroup.custom_benchmark_id.is_(None),
            RunGroup.submitted_by == scope.owner_id,
            same_deployment,
        )
    on_benchmark = sa.and_(
        RunGroup.custom_benchmark_id == scope.benchmark_id, same_deployment
    )
    if scope.owner_id is None:
        # An unapproved generated task stays out of private_group: approval would move
        # its group to another scope and strand its rounds, and until approval a
        # grantee's read of a round with that run refuses in _samples_allowed.
        return sa.and_(on_benchmark, ~private_group())
    return sa.and_(
        on_benchmark, RunGroup.submitted_by == scope.owner_id, private_group()
    )


def _rounds_in(scope: _Scope) -> sa.ColumnElement[bool]:
    """Filter collection rounds to *scope*."""
    return HumanReviewCollection.scope_key == scope.key


#: A task across its versions: the org and name every version shares.
TaskFamily = tuple[str, str]


async def _task_family(session: AsyncSession, task_id: UUID) -> TaskFamily:
    """Name the task whose versions *task_id*'s round compares."""
    task = await session.get(Task, task_id)
    if task is None:
        raise HumanReviewNotFound("no human review task")
    return task.org, task.name


def task_versions(family: TaskFamily) -> sa.Select:
    """Select every version's task id of *family* with the shared version selector."""
    return run_visibility.task_versions(sa.literal(family[0]), sa.literal(family[1]))


async def sample_versions(
    session: AsyncSession, samples: Iterable[HumanReviewSample]
) -> dict[UUID, tuple[UUID, int]]:
    """Read the task version (id and number) each sample's slot ran, by sample id; every
    sample's slot exists, since deleting a slot deletes its round."""
    samples = list(samples)
    rows = await session.execute(
        sa.select(RunGroupAttemptSlot.slot_id, Task.task_id, Task.version)
        .join(Task, Task.task_id == RunGroupAttemptSlot.task_id)
        .where(RunGroupAttemptSlot.slot_id.in_({sample.slot_id for sample in samples}))
    )
    by_slot = {slot_id: (task_id, version) for slot_id, task_id, version in rows}
    # Review note (PR 1380): a version delete committing between the sample read and
    # this one fails that one request; it writes nothing, and the next read finds the
    # round gone.
    return {sample.sample_id: by_slot[sample.slot_id] for sample in samples}


def _rounds_of(family: TaskFamily) -> sa.ColumnElement[bool]:
    """Filter collection rounds to *family*'s comparison."""
    # Review note (PR 1380): a round spans versions, but every read of it (read, open,
    # save, document, export) passes `_samples_allowed`, the trial routes' own check,
    # so a version left out of a benchmark shows no more here than on the trial routes.
    return sa.and_(
        HumanReviewCollection.task_org == family[0],
        HumanReviewCollection.task_name == family[1],
    )


def review_family_key(family: TaskFamily) -> str:
    """The key every review writer of *family* holds shared and removing its versions
    holds exclusive, so removal waits for, or holds off, its writers in every scope."""
    return f"human-review-family:{json.dumps(list(family))}"


async def lock_review_families(
    session: AsyncSession, families: Iterable[TaskFamily]
) -> None:
    """Hold the review keys of *families* exclusively, sorted, before a deletion locks a
    row its cascade reaches, so a writer waits here, not on rows the deletion needs."""
    keys = sorted({review_family_key(family) for family in families})
    await lock_keys(session, keys, extended=True)


def review_benchmark_key(benchmark_id: UUID) -> str:
    """The key review writers in any of the benchmark's scopes hold shared, and its
    archive and both deletion transactions exclusive: one key for any task count."""
    return f"human-review-benchmark:{benchmark_id}"


async def lock_benchmark_reviews(session: AsyncSession, benchmark_id: UUID) -> None:
    """Hold the benchmark's review key exclusively before an archive or a deletion locks
    its row: a writer in its scopes commits first, or waits here and reads the flag."""
    await session.execute(
        sa.select(
            sa.func.pg_advisory_xact_lock(
                sa.func.hashtextextended(review_benchmark_key(benchmark_id), 0)
            )
        )
    )


async def _lock_scope(
    session: AsyncSession, scope: _Scope, family: TaskFamily, principal: Principal
) -> None:
    """Serialize one task's comparison writes until commit, after sharing the family's
    key, then the scope's benchmark key, and recheck that benchmark for *principal*."""
    shared = [review_family_key(family)]
    if scope.benchmark_id is not None:
        shared.append(review_benchmark_key(scope.benchmark_id))
    for key in shared:
        await session.execute(
            sa.select(
                sa.func.pg_advisory_xact_lock_shared(sa.func.hashtextextended(key, 0))
            )
        )
    key = f"human-review:{scope.key}:{json.dumps(list(family))}"
    await session.execute(
        sa.select(sa.func.pg_advisory_xact_lock(sa.func.hashtextextended(key, 0)))
    )
    if scope.benchmark_id is not None:
        await _recheck_benchmark_state(session, scope.benchmark_id, principal)


async def _recheck_benchmark_state(
    session: AsyncSession, benchmark_id: UUID, principal: Principal
) -> None:
    """After the keys, refuse as `_authorize` does if the benchmark is now read-only or
    *principal* lost Edit, from fresh columns; a deleted row is left to later checks."""
    row = (
        await session.execute(
            sa.select(
                CustomBenchmark.archived_at,
                CustomBenchmark.deletion_started_at,
                benchmark_access(principal, edit=True),
            ).where(CustomBenchmark.benchmark_id == benchmark_id)
        )
    ).first()
    if row is None:
        return
    archived_at, deletion_started_at, can_edit = row
    if _read_only(archived_at, deletion_started_at):
        raise HumanReviewReadOnly(_READ_ONLY)
    if not can_edit:
        raise HumanReviewReadOnly(_EDIT_REQUIRED)


async def _touch_review_events(
    session: AsyncSession, scope: _Scope, family: TaskFamily
) -> None:
    """Tell every group in scope that launched this task that its round moved; reads
    stay the truth. A run opens the round whether or not its own launch captured one."""
    # Distinct: a group that launched two versions of the task bumps once.
    groups = (
        sa.select(RunGroup.group_id, sa.literal(1))
        .distinct()
        .join(RunGroupTask, RunGroupTask.group_id == RunGroup.group_id)
        .where(
            _groups_in(scope),
            RunGroupTask.task_id.in_(task_versions(family)),
        )
        # One row order for every bump, so two tasks' bumps cannot deadlock.
        .order_by(RunGroup.group_id)
    )
    statement = insert(RunGroupReviewEvent).from_select(
        ["group_id", "revision"], groups
    )
    await session.execute(
        statement.on_conflict_do_update(
            index_elements=[RunGroupReviewEvent.group_id],
            set_={"revision": RunGroupReviewEvent.revision + 1},
        )
    )


async def _visible_trial_ids(
    session: AsyncSession, principal: Principal, trial_ids: Iterable[UUID]
) -> set[UUID]:
    """Read which of *trial_ids* the caller may see now, in one query; a purge closes
    a run to operators too, which `trial_visible_to` alone does not."""
    return set(
        await session.scalars(
            sa.select(Trial.trial_id)
            .join(JobSubmission, JobSubmission.job_id == Trial.job_id)
            .where(
                Trial.trial_id.in_(set(trial_ids)),
                JobSubmission.purged_at.is_(None),
                trial_visible_to(principal),
            )
        )
    )


async def _samples_allowed(
    session: AsyncSession, principal: Principal, samples: list[HumanReviewSample]
) -> None:
    """Require the intersection of every frozen sample's current evidence grants."""
    ids = {sample.trial_id for sample in samples}
    if ids and await _visible_trial_ids(session, principal, ids) != ids:
        raise HumanReviewNotFound("review evidence is unavailable")


async def _collection(
    session: AsyncSession,
    scope: _Scope,
    family: TaskFamily,
    collection_id: UUID | None = None,
) -> HumanReviewCollection | None:
    """Find the task's newest round, or *collection_id* when it is one of the task's
    rounds in *scope*; only a task's first round is ever not ready."""
    query = sa.select(HumanReviewCollection).where(
        _rounds_in(scope), _rounds_of(family)
    )
    if collection_id is not None:
        query = query.where(HumanReviewCollection.collection_id == collection_id)
    return await session.scalar(
        query.order_by(HumanReviewCollection.round_number.desc())
        .limit(1)
        .execution_options(populate_existing=True)
    )


async def _samples(
    session: AsyncSession, collection_id: UUID
) -> list[HumanReviewSample]:
    """Read the immutable eligible membership in a stable internal order."""
    return list(
        await session.scalars(
            sa.select(HumanReviewSample)
            .where(HumanReviewSample.collection_id == collection_id)
            .order_by(HumanReviewSample.sample_id)
        )
    )


@dataclass(frozen=True)
class _InventoryRow:
    """Name a slot's group, task, current execution, job, target and version."""

    group: RunGroup
    task: RunGroupTask
    slot: RunGroupAttemptSlot
    current_execution: RunGroupAttemptCurrentExecution
    execution: RunGroupAttemptExecution
    job: JobSubmission
    target: RunGroupTarget
    version: Task

    @property
    def family(self) -> TaskFamily:
        """The task whose comparison this slot's run belongs to."""
        return self.version.org, self.version.name


async def _inventory_rows(
    session: AsyncSession, scope: _Scope, families: Collection[TaskFamily]
) -> list[_InventoryRow]:
    """Read every review-declared group's current slots for every version of
    *families* in one query."""
    # Uncapped on purpose: this repo adds a limit only for a measured problem, and a
    # scope's slots have none.
    statement = (
        sa.select(
            RunGroup,
            RunGroupTask,
            RunGroupAttemptSlot,
            RunGroupAttemptCurrentExecution,
            RunGroupAttemptExecution,
            JobSubmission,
            RunGroupTarget,
            Task,
        )
        .join(RunGroupTask, RunGroupTask.group_id == RunGroup.group_id)
        .join(Task, Task.task_id == RunGroupTask.task_id)
        .join(
            RunGroupAttemptSlot,
            sa.and_(
                RunGroupAttemptSlot.group_id == RunGroupTask.group_id,
                RunGroupAttemptSlot.task_id == RunGroupTask.task_id,
            ),
        )
        .join(
            RunGroupAttemptCurrentExecution,
            RunGroupAttemptCurrentExecution.slot_id == RunGroupAttemptSlot.slot_id,
        )
        .join(
            RunGroupAttemptExecution,
            sa.and_(
                RunGroupAttemptExecution.slot_id
                == RunGroupAttemptCurrentExecution.slot_id,
                RunGroupAttemptExecution.attempt_number
                == RunGroupAttemptCurrentExecution.attempt_number,
            ),
        )
        .join(
            JobSubmission,
            JobSubmission.job_id == RunGroupAttemptCurrentExecution.job_id,
        )
        .join(
            RunGroupTarget,
            sa.and_(
                RunGroupTarget.group_id == RunGroupAttemptSlot.group_id,
                RunGroupTarget.ordinal == RunGroupAttemptSlot.target_ordinal,
            ),
        )
        .where(
            _groups_in(scope),
            RunGroup.n_attempts == 1,
            sa.tuple_(Task.org, Task.name).in_(list(families)),
            RunGroupTask.review_snapshot.is_not(None),
        )
        .order_by(
            Task.org,
            Task.name,
            RunGroup.created_at,
            RunGroup.group_id,
            RunGroupAttemptSlot.target_ordinal,
        )
        .execution_options(populate_existing=True)
    )
    return [
        _InventoryRow(*columns) for columns in (await session.execute(statement)).all()
    ]


def _final(row: _InventoryRow) -> bool:
    """A slot is done once its job is terminal and no automatic retry is pending."""
    # A replacement keeps `next_attempt_at` after it runs; only its job shows pending.
    return row.job.status in _TERMINAL and not (
        row.job.status == RunStatus.FAILED
        and row.group.retry_max_retries > 0
        and row.execution.automatic_retry_decision is None
        and row.group.cancel_requested_at is None
    )


def _contract_task(rows: list[_InventoryRow]) -> RunGroupTask:
    """The newest launch's captured contract, its newer version's when it ran two;
    older launches must render under it."""
    return max(rows, key=lambda row: (row.group.created_at, row.version.version)).task


def _newest_revisions(rows: list[_InventoryRow]) -> dict[UUID, str]:
    """What each version's newest launch ran: a draft's later revision replaces its
    earlier one, while published versions compare side by side."""
    newest: dict[UUID, _InventoryRow] = {}
    for row in rows:
        seen = newest.get(row.task.task_id)
        if seen is None or row.group.created_at > seen.group.created_at:
            newest[row.task.task_id] = row
    return {task_id: _executed_digest(row.task) for task_id, row in newest.items()}


def _executed_digest(task: RunGroupTask) -> str:
    """The task version a launch ran: its draft revision's digest, or the task's own."""
    return str(
        (task.review_snapshot or {}).get("executed_task_digest", task.task_digest)
    )


def _waiting_state(rows: list[_InventoryRow]) -> str:
    """Name an unprepared task's state from its slots, without reading any output."""
    final = [row for row in rows if _final(row)]
    succeeded = sum(row.job.status == RunStatus.SUCCEEDED for row in final)
    # Rows are every slot: launch writes each slot with its current execution in one
    # transaction, and nothing deletes one.
    done = bool(rows) and len(final) == len(rows)
    return "awaiting_preparation" if succeeded >= 2 or done else "collecting_runs"


def _intended(rows: list[_InventoryRow]) -> int:
    """Count every target the scope's groups launched for each version of the task."""
    launches = {
        (row.group.group_id, row.task.task_id): row.group.target_count for row in rows
    }
    return sum(launches.values())


async def _inventory(
    session: AsyncSession,
    group: RunGroup,
    task_id: UUID,
) -> tuple[_Scope, RunGroupTask, list[_InventoryRow], str]:
    """Resolve the slots of every version of the task across its scope, keyed by what
    finished runs hold."""
    task = await session.scalar(
        sa.select(RunGroupTask)
        .where(RunGroupTask.group_id == group.group_id, RunGroupTask.task_id == task_id)
        .execution_options(populate_existing=True)
    )
    if task is None or task.review_snapshot is None:
        raise HumanReviewConflict("this launch has no captured human-review contract")
    if group.n_attempts != 1:
        raise HumanReviewConflict("human review requires one attempt per model")
    scope = await _scope(session, group)
    # Preparation then checks each eligible run's visibility in its own indexed read;
    # production's largest review covers 4 runs of a task (2026-11-01), a handful of
    # reads beside rendering their documents, so it stays unbatched until measured.
    rows = await _inventory_rows(session, scope, [await _task_family(session, task_id)])
    final = [row for row in rows if _final(row)]
    trials = (
        await session.execute(
            sa.select(Trial.trial_id, Trial.task_digest, Trial.artifacts_digest)
            .where(Trial.job_id.in_({row.job.job_id for row in final}))
            .order_by(Trial.trial_id)
        )
    ).all()
    contract = _contract_task(rows) if rows else task
    # Running slots count by id alone: a pass while they run changes nothing, but a
    # launch joining the scope does, as does a newest launch with a changed contract.
    identity = _digest(
        [[(contract.review_snapshot or {}).get("digest"), _executed_digest(contract)]]
        + [[str(row.slot.slot_id)] for row in rows if not _final(row)]
        + [
            [
                str(row.slot.slot_id),
                str(row.current_execution.job_id),
                row.current_execution.attempt_number,
                row.job.status.value,
                str(row.job.purged_at),
                (row.task.review_snapshot or {}).get("digest"),
            ]
            for row in final
        ]
        + [
            [str(trial.trial_id), trial.task_digest, trial.artifacts_digest]
            for trial in trials
        ]
    )
    return scope, contract, rows, identity


ReviewOwner = tuple[UUID, UUID]


def review_owner_filter(
    table: Any, owners: Collection[ReviewOwner]
) -> sa.ColumnElement[bool]:
    """Keep owner IDs paired without expanding the backlog into scalar binds."""
    return in_arrays(
        (table.group_id, table.task_id),
        uuid_array(group for group, _ in owners),
        uuid_array(task for _, task in owners),
    )


class ReviewRoute(NamedTuple):
    """One launch link or retained execution with its live job generation."""

    owner: ReviewOwner
    job_id: UUID
    deployment: str
    token: UUID | None
    slot_id: UUID | None
    attempt: int | None
    current: bool


async def review_routes(
    session: AsyncSession, owners: Collection[ReviewOwner]
) -> frozenset[ReviewRoute]:
    """Read both membership arms and current pointers from a single snapshot."""
    if not owners:
        return frozenset()
    rows = await session.execute(review_route_query(owners))
    return frozenset(
        ReviewRoute((group, task), *values) for group, task, *values in rows
    )


def review_route_query(
    owners: Collection[ReviewOwner] | sa.Select[Any],
) -> sa.CompoundSelect[Any]:
    """Use the same membership evidence for individual owners and staged candidates."""
    current = RunGroupAttemptCurrentExecution
    arms = []
    for link in MEMBERSHIP_TABLES:
        execution = RunGroupAttemptExecution
        columns = (
            (
                execution.slot_id,
                execution.attempt_number,
                sa.exists().where(
                    current.slot_id == execution.slot_id,
                    current.attempt_number == execution.attempt_number,
                    current.job_id == execution.job_id,
                ),
            )
            if link is RunGroupAttemptExecution
            else (
                sa.null().label("slot_id"),
                sa.null().label("attempt_number"),
                sa.false(),
            )
        )
        arms.append(
            sa.select(
                link.group_id,
                link.task_id,
                link.job_id,
                JobSubmission.deployment,
                JobSubmission.review_route_token,
                *columns,
            )
            .join(JobSubmission, JobSubmission.job_id == link.job_id)
            .where(
                sa.tuple_(link.group_id, link.task_id).in_(owners)
                if isinstance(owners, sa.Select)
                else review_owner_filter(link, owners)
            )
        )
    return sa.union_all(*arms)


async def lock_review_routes(
    session: AsyncSession, routes: frozenset[ReviewRoute], family: TaskFamily
) -> None:
    """Protect existing sources at commit without waiting for writers."""
    owners = sorted({route.owner for route in routes})
    jobs = sorted({route.job_id for route in routes})
    slots = sorted({route.slot_id for route in routes if route.slot_id is not None})
    await session.execute(
        sa.select(JobSubmission.job_id)
        .where(JobSubmission.job_id.in_(jobs))
        .order_by(JobSubmission.job_id)
        .with_for_update(read=True, nowait=True)
    )
    for link in MEMBERSHIP_TABLES:
        await session.execute(
            sa.select(link.job_id)
            .where(review_owner_filter(link, owners))
            .order_by(*link.__table__.primary_key)
            .with_for_update(read=True, nowait=True)
        )
    current = RunGroupAttemptCurrentExecution
    await session.execute(
        sa.select(current.slot_id)
        .where(current.slot_id.in_(slots))
        .order_by(current.slot_id)
        .with_for_update(read=True, nowait=True)
    )
    # A private peer can enter a shared comparison on loss of its last pin.
    pin = RunGroupTaskRevision
    groups = {group for group, _ in owners}
    benchmarks = (
        sa.select(RunGroup.custom_benchmark_id)
        .where(RunGroup.group_id.in_(groups))
        .correlate(None)
    )
    peers = (
        sa.select(RunGroup.group_id)
        .join(RunGroupTask, RunGroupTask.group_id == RunGroup.group_id)
        .where(
            RunGroup.custom_benchmark_id.in_(benchmarks),
            RunGroup.owner_only.is_(False),
            RunGroupTask.review_snapshot.is_not(None),
            RunGroupTask.task_id.in_(task_versions(family)),
        )
    )
    await session.execute(
        sa.select(pin.group_id)
        .where(sa.or_(pin.group_id.in_(groups), pin.group_id.in_(peers)))
        .order_by(pin.group_id, pin.task_id)
        .with_for_update(read=True, key_share=True, nowait=True)
    )


async def _open_slots(
    session: AsyncSession, principal: Principal, slots: Collection[UUID]
) -> set[UUID]:
    """Read which of *slots* hold a run the caller can open now."""
    if not slots:
        return set()
    return set(
        await session.scalars(
            sa.select(RunGroupAttemptCurrentExecution.slot_id)
            .join(
                JobSubmission,
                JobSubmission.job_id == RunGroupAttemptCurrentExecution.job_id,
            )
            .where(
                RunGroupAttemptCurrentExecution.slot_id.in_(slots),
                run_visibility.job_visible_to(principal),
            )
        )
    )


async def _open_rows(
    session: AsyncSession, principal: Principal, rows: list[_InventoryRow]
) -> list[_InventoryRow]:
    """Keep the slots whose run the caller can open."""
    opened = await _open_slots(session, principal, {row.slot.slot_id for row in rows})
    return [row for row in rows if row.slot.slot_id in opened]


async def _open_coverage(
    session: AsyncSession,
    principal: Principal,
    coverage: list[dict[str, Any]],
    samples: list[HumanReviewSample],
) -> list[dict[str, Any]]:
    """Keep a round's coverage of the runs the caller can open; each of its *samples*,
    which every reader can, stays eligible when its slot now holds a closed run."""
    # Review finding (a purged run's slot still counts) shown invalid: an entry is a
    # slot id, a state and a fixed reason word, so it shows none of the purged files.
    slots = {UUID(item["slot_id"]): item for item in coverage}
    frozen = {
        sample.slot_id: {"slot_id": str(sample.slot_id), "state": "eligible"}
        for sample in samples
    }
    asked = {slot for slot, item in slots.items() if item != frozen.get(slot)}
    opened = await _open_slots(session, principal, asked)
    shown = (
        item if slot in opened else frozen.get(slot) for slot, item in slots.items()
    )
    return [item for item in shown if item is not None]


def _blind_coverage(coverage: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Count availability without correlating labels with target positions."""
    counts: dict[tuple[str, str | None], int] = {}
    for item in coverage:
        key = item["state"], item.get("reason")
        counts[key] = counts.get(key, 0) + 1
    return [
        {"state": state, "reason": reason, "count": count}
        for (state, reason), count in sorted(
            counts.items(), key=lambda pair: str(pair[0])
        )
    ]


def _unavailable_count(coverage: list[dict[str, Any]]) -> int:
    """Count failed coverage separately from outputs still awaiting publication."""
    return sum(
        item["state"] == "unavailable"
        and item.get("reason") not in _WAITING_ARTIFACT_CODES
        for item in coverage
    )
