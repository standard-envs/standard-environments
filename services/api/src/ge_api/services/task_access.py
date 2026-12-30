"""Task and benchmark-grant SQL predicates with no evaluation-service dependency."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Protocol
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.base import uuid_array
from ge_api.db.tables import Task, TaskRunReturn, TaskShare
from ge_api.db.tables.custom_benchmarks import (
    CustomBenchmark,
    CustomBenchmarkShare,
    CustomBenchmarkTask,
)
from ge_api.db.tables.tasks import GENERATED_ORIGIN_UNAPPROVED
from ge_api.services.organization_access import own_organizations, shared_organization
from ge_core.models.review import ReviewState
from ge_core.models.task import SHARE_SCOPED, TaskProvenance, TaskVisibility
from ge_core.ports.identity import Principal, Role, principal_has_any_role


class QueryViewer(Protocol):
    """Viewer fields used by SQL access predicates."""

    @property
    def user_id(self) -> str | sa.ColumnElement[str]:
        """Return the viewer identifier or its SQL binding."""
        ...

    @property
    def role(self) -> Role:
        """Return the access role that selects the predicate branch."""
        ...

    @property
    def is_admin(self) -> bool:
        """Whether the viewer takes the operator branch."""
        ...


class AudiencePrincipal(Principal):
    """A worker stand-in with a read share or a shared organization and no account."""

    granted_benchmark_id: UUID | None = None
    member_organization_id: UUID | None = None


def viewer_organizations(principal: QueryViewer) -> sa.Select[tuple[UUID]]:
    """Use the stand-in's shared organization or the account's current memberships."""
    member = getattr(principal, "member_organization_id", None)
    if not isinstance(member, (UUID, sa.BindParameter)):
        return own_organizations(principal.user_id)
    organization = sa.type_coerce(member, sa.Uuid)
    return sa.select(organization).where(shared_organization(organization))


def benchmark_grant(
    principal: QueryViewer, benchmark_id: Any, *, edit: bool = False
) -> sa.ColumnElement[bool]:
    """Match the stand-in's exact read share or the account's live grant."""
    share = getattr(principal, "granted_benchmark_id", None)
    if isinstance(share, (UUID, sa.BindParameter)):
        if isinstance(benchmark_id, UUID):
            benchmark_id = sa.literal(benchmark_id)
        return sa.false() if edit else benchmark_id == share
    clauses = [
        CustomBenchmarkShare.benchmark_id == benchmark_id,
        CustomBenchmarkShare.user_id == principal.user_id,
    ]
    if edit:
        clauses.append(CustomBenchmarkShare.can_edit.is_(True))
    return sa.select(1).where(*clauses).correlate_except(CustomBenchmarkShare).exists()


def public_benchmark() -> sa.ColumnElement[bool]:
    """Whether the selected benchmark is published and live, so any signed-in account
    may read and run it; archiving or deleting it closes it again."""
    return sa.and_(
        CustomBenchmark.visibility == "public",
        CustomBenchmark.archived_at.is_(None),
        CustomBenchmark.deletion_started_at.is_(None),
    )


def is_published(benchmark: CustomBenchmark) -> bool:
    """Whether this benchmark is published, live or not: the state its lock and
    Unpublish follow."""
    return benchmark.visibility == "public"


def is_live_public(benchmark: CustomBenchmark) -> bool:
    """Whether *benchmark* is published, unarchived, and not being deleted."""
    return (
        is_published(benchmark)
        and benchmark.archived_at is None
        and benchmark.deletion_started_at is None
    )


def unapproved_origin(task_id: Any) -> sa.ColumnElement[bool]:
    """Whether the task is a generated task whose security review has not passed."""
    generated = aliased(Task)
    return (
        sa.select(1)
        .where(
            generated.task_id == task_id,
            generated.generated_origin == GENERATED_ORIGIN_UNAPPROVED,
        )
        .correlate_except(generated)
        .exists()
    )


def returned_fork() -> sa.ColumnElement[bool]:
    """Whether `Task` is a fork whose runs an admin returned to a parent still public;
    an author who pulls the parent pulls the fork with it."""
    parent = aliased(Task)
    return (
        sa.exists()
        .where(
            TaskRunReturn.fork_task_id == Task.task_id,
            TaskRunReturn.parent_task_id == parent.task_id,
            parent.visibility == TaskVisibility.BENCHMARK,
        )
        .correlate(Task)
    )


def public_member(task_id: Any = Task.task_id) -> sa.ColumnElement[bool]:
    """Whether the task is in a published benchmark and is no unapproved generated task.
    The set is uncorrelated, so a task list computes it once, not once per row."""
    return task_id.in_(
        sa.select(CustomBenchmarkTask.task_id)
        .join(
            CustomBenchmark,
            CustomBenchmark.benchmark_id == CustomBenchmarkTask.benchmark_id,
        )
        .where(public_benchmark(), ~unapproved_origin(CustomBenchmarkTask.task_id))
        .correlate(None)
    )


def public_task() -> sa.ColumnElement[bool]:
    """Tasks open to the shared benchmark audience, including returned forks."""
    return sa.or_(
        Task.visibility == TaskVisibility.BENCHMARK,
        sa.and_(
            Task.visibility == TaskVisibility.LISTED,
            Task.state == ReviewState.ACCEPTED,
        ),
        public_member(),
        returned_fork(),
    )


def member_task(principal: QueryViewer) -> sa.ColumnElement[bool]:
    """Whether the task belongs to a shared organization *principal* is in now and is no
    unapproved generated task; members read and run it, and edit only by a share."""
    return sa.and_(
        Task.organization_id.is_not(None),
        Task.organization_id.in_(viewer_organizations(principal)),
        Task.generated_origin.is_distinct_from(GENERATED_ORIGIN_UNAPPROVED),
    )


def teammates_task(principal: QueryViewer) -> sa.ColumnElement[bool]:
    """Whether the task is another member's work in *principal*'s shared organization
    and open to no one outside it but the people it is shared with."""
    return sa.and_(
        member_task(principal),
        Task.contributor_id != principal.user_id,
        Task.visibility.not_in((TaskVisibility.BENCHMARK, TaskVisibility.PUBLIC_FORK)),
        ~sa.and_(
            Task.visibility == TaskVisibility.LISTED,
            Task.state == ReviewState.ACCEPTED,
        ),
        ~public_member(),
    )


def edits_through_shares(principal: QueryViewer) -> bool:
    """Whether an edit share gives *principal* a benchmark's edit rights: contributors
    and operators, the roles `task_run_keys` grants `bench_edit:` keys to."""
    return principal.is_admin or principal.role is Role.CONTRIBUTOR


def shared_task(
    principal: QueryViewer, task_id: Any = Task.task_id, *, edit: bool = False
) -> sa.ColumnElement[bool]:
    """Grant member reads; edits also require contributor or operator authority."""
    if edit and not edits_through_shares(principal):
        return sa.false()
    return (
        sa.select(1)
        .select_from(CustomBenchmarkTask)
        .join(
            CustomBenchmark,
            CustomBenchmark.benchmark_id == CustomBenchmarkTask.benchmark_id,
        )
        .where(
            CustomBenchmarkTask.task_id == task_id,
            sa.and_(
                CustomBenchmark.archived_at.is_(None),
                CustomBenchmark.deletion_started_at.is_(None),
            )
            if edit
            else sa.true(),
            ~unapproved_origin(CustomBenchmarkTask.task_id),
            benchmark_grant(principal, CustomBenchmark.benchmark_id, edit=edit),
        )
        .correlate_except(CustomBenchmarkTask, CustomBenchmark)
        .exists()
    )


def may_run_task(principal: Principal, task: Task) -> bool:
    """Whether *principal* may spend on a gate or Harbor checks run of *task*: its
    author, an admin or a reader of a reference outside fork publication."""
    return (
        principal.is_admin
        or task.contributor_id == principal.user_id
        or (
            task.provenance is TaskProvenance.BENCHMARK_REFERENCE
            and task.visibility is not TaskVisibility.PUBLIC_FORK
        )
    )


def visible_to(
    principal: QueryViewer | None, *, benchmark_id: Any | None = None
) -> sa.ColumnElement[bool]:
    """Return task access for *principal*, or an identity-free benchmark audience."""
    return _task_access(principal, benchmark_edit=False, benchmark_id=benchmark_id)


def runnable_to(principal: Principal) -> sa.ColumnElement[bool]:
    """Preserve task execution rights while requiring Edit for benchmark grants; a
    published benchmark's members run for any signed-in account."""
    return _task_access(principal, benchmark_edit=True)


def forkable_to(principal: Principal) -> sa.ColumnElement[bool]:
    """Writers can copy a runnable task or a contributor's published fork."""
    if not principal_has_any_role(principal, (Role.CONTRIBUTOR,)):
        return sa.false()
    # Review (PR 4973), shown invalid: ADR-0066 keeps agent logins separate from
    # judge credentials and task tokens. TM-05 records the risk on unreviewed copies.
    return sa.or_(runnable_to(principal), Task.visibility == TaskVisibility.PUBLIC_FORK)


def _task_access(
    principal: QueryViewer | None,
    *,
    benchmark_edit: bool,
    benchmark_id: Any | None = None,
) -> sa.ColumnElement[bool]:
    """Combine existing task access with the required benchmark grant level."""
    # Generated imports commit their private task and origin in one transaction.
    # Other sessions cannot read the intermediate row; triggers guard publication.
    if principal is not None and benchmark_id is not None:
        raise ValueError("benchmark_id is valid only for an identity-free audience")
    if principal is None:
        if benchmark_id is None:
            return Task.visibility == TaskVisibility.BENCHMARK
        return sa.or_(
            public_task(), _scoped_benchmark_member(benchmark_id, Task.task_id)
        )
    if principal.is_admin:
        # Stated once, here, rather than as a fourth branch at every call site.
        # An admin who cannot see an unreviewed task cannot moderate one.
        return sa.true()

    own = Task.contributor_id == principal.user_id
    curated = Task.visibility == TaskVisibility.BENCHMARK
    published = sa.and_(
        Task.visibility == TaskVisibility.LISTED,
        Task.state == ReviewState.ACCEPTED,
    )
    shared = sa.and_(
        Task.visibility.in_(sorted(SHARE_SCOPED)),
        sa.exists().where(
            sa.and_(
                TaskShare.task_id == Task.task_id,
                TaskShare.user_id == principal.user_id,
            )
        ),
    )
    readable = [
        own,
        curated,
        published,
        shared,
        shared_task(principal, edit=benchmark_edit),
        public_member(),
        member_task(principal),
    ]
    # Neither a run return nor an owner's publication grants execution.
    if not benchmark_edit:
        readable.extend(
            (returned_fork(), Task.visibility == TaskVisibility.PUBLIC_FORK)
        )
    return sa.or_(*readable)


def _scoped_benchmark_member(benchmark_id: Any, task_id: Any) -> sa.ColumnElement[bool]:
    """Match a private benchmark read context without assigning it an account id."""
    return (
        sa.select(1)
        .select_from(CustomBenchmarkTask)
        .join(
            CustomBenchmark,
            CustomBenchmark.benchmark_id == CustomBenchmarkTask.benchmark_id,
        )
        .where(
            CustomBenchmarkTask.task_id == task_id,
            CustomBenchmark.benchmark_id == benchmark_id,
            ~public_benchmark(),
            ~unapproved_origin(CustomBenchmarkTask.task_id),
        )
        .correlate_except(CustomBenchmarkTask, CustomBenchmark)
        .exists()
    )


def newest_family_tasks(tasks: Iterable[Task]) -> dict[tuple[str, str], Task]:
    """Select the newest task version per `(org, name)` family, tie-breaking by id."""
    families: dict[tuple[str, str], Task] = {}
    for task in tasks:
        key = (task.org, task.name)
        current = families.get(key)
        if current is None or (task.version, str(task.task_id)) > (
            current.version,
            str(current.task_id),
        ):
            families[key] = task
    return families


async def public_benchmark_family_aliases(
    session: AsyncSession, benchmark_id: UUID
) -> dict[tuple[str, str], UUID]:
    """Newest `public_task()` member UUID per family on *benchmark_id*."""
    tasks = await session.scalars(
        sa.select(Task)
        .join(CustomBenchmarkTask, CustomBenchmarkTask.task_id == Task.task_id)
        .where(CustomBenchmarkTask.benchmark_id == benchmark_id, public_task())
    )
    return {family: task.task_id for family, task in newest_family_tasks(tasks).items()}


def benchmark_member_tasks_query(
    benchmark_id: UUID, *, public: bool
) -> sa.Select[tuple[CustomBenchmarkTask]]:
    """Ordered member rows for *benchmark_id*; when *public*, only `public_task()`
    members are admitted."""
    stmt = sa.select(CustomBenchmarkTask).where(
        CustomBenchmarkTask.benchmark_id == benchmark_id
    )
    if public:
        stmt = stmt.join(Task, Task.task_id == CustomBenchmarkTask.task_id).where(
            public_task()
        )
    return stmt.order_by(CustomBenchmarkTask.ordinal)


async def normalize_public_task_ids(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    task_ids: Sequence[UUID],
    *,
    families: Mapping[UUID, tuple[str, str]] | None = None,
) -> list[UUID]:
    """Filter *task_ids* to `public_task()` on a live published benchmark, aliasing
    via *families* when available and dropping any unaliased non-public id."""
    ordered = list(task_ids)
    if not ordered or not is_live_public(benchmark):
        return ordered
    readable = set(
        await session.scalars(
            sa.select(Task.task_id).where(
                Task.task_id == sa.any_(uuid_array(ordered)), public_task()
            )
        )
    )
    if all(task_id in readable for task_id in ordered):
        return ordered
    by_family = (
        await public_benchmark_family_aliases(session, benchmark.benchmark_id)
        if families
        else {}
    )
    result: list[UUID] = []
    seen: set[UUID] = set()
    for task_id in ordered:
        resolved: UUID | None = (
            task_id
            if task_id in readable
            else by_family.get(families[task_id])
            if families and task_id in families
            else None
        )
        if resolved is not None and resolved not in seen:
            seen.add(resolved)
            result.append(resolved)
    return result


def public_snapshot_members(members: Any) -> sa.ColumnElement[bool]:
    """Require a non-empty JSONB snapshot whose every member satisfies
    `public_task()`."""
    member_entry = sa.func.jsonb_array_elements(members).table_valued(
        sa.column("value", JSONB)
    )
    public_entry = (
        sa.select(1)
        .where(
            Task.task_id == sa.cast(member_entry.c.value["task_id"].astext, sa.Uuid),
            public_task(),
        )
        .correlate(member_entry)
        .exists()
    )
    has_nonpublic = (
        sa.select(1)
        .select_from(member_entry)
        .where(~public_entry)
        .correlate(members.table)
        .exists()
    )
    return sa.and_(sa.func.jsonb_array_length(members) > 0, ~has_nonpublic)
