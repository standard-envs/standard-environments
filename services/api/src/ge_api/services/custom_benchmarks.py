"""Custom benchmarks: owner-only collections of the owner's exact task versions; an
admin's publish opens one to every signed-in account. Reads go through `load_owned`."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import uuid_array
from ge_api.db.tables import (
    Campaign,
    CustomBenchmark,
    CustomBenchmarkTask,
    PublicBenchmark,
    RepoBenchmark,
    Task,
)
from ge_api.db.tables.identity import User
from ge_api.schemas import RunReadinessRead
from ge_api.services.analyze_rebuild import LISTING, request_rebuilds
from ge_api.services.benchmark_access import (
    benchmark_access,
    benchmark_grant,
    launch_access,
    may_launch,
    member_benchmark,
)
from ge_api.services.page_keys import close_benchmark_pages
from ge_api.services.run_admission import run_readiness
from ge_api.services.run_visibility import graded_counts
from ge_api.services.task_access import (
    is_published,
    public_benchmark,
    unapproved_origin,
)
from ge_api.services.visibility import runnable_to, visible_to
from ge_core.ports.identity import Principal
from ge_core.task_taxonomy import BENCHMARK_TAXONOMY_REGISTRY, TaxonomyAxis


class CustomBenchmarkNotFound(LookupError):
    """No benchmark with this id that the caller owns."""


class CustomBenchmarkInvalid(ValueError):
    """The request names a value the benchmark cannot hold."""


class CustomBenchmarkConflict(RuntimeError):
    """The benchmark's current state refuses the change."""


class MembersChanged(CustomBenchmarkConflict):
    """The members are not the set the caller read before this write."""


@dataclass(frozen=True, slots=True)
class BenchmarkFields:
    """The owner-entered fields of a benchmark, before registry validation."""

    name: str
    description: str
    domain_keys: tuple[str, ...]
    capability_keys: tuple[str, ...]
    environment_keys: tuple[str, ...]
    tags: tuple[str, ...]
    visibility: str = "private"


@dataclass(frozen=True, slots=True)
class OwnedBenchmark:
    """A benchmark with its current member count."""

    benchmark: CustomBenchmark
    task_count: int
    edit_granted: bool = False
    kept_by_repository: bool = False
    owner_name: str | None = None
    #: Whether the caller is in the benchmark's shared organization.
    member: bool = False
    #: When it was listed on the public site and last refreshed; admins' reads only.
    listed_at: datetime | None = None
    listing_refreshed_at: datetime | None = None

    @property
    def launch_granted(self) -> bool:
        """Whether the caller may launch runs, as `launch_access` answers it."""
        return may_launch(
            self.benchmark, can_edit=self.edit_granted, member=self.member
        )


@dataclass(frozen=True, slots=True)
class MemberRow:
    """Membership with its pinned task, job and graded trial counts, and whether
    the caller may run it."""

    membership: CustomBenchmarkTask
    task: Task
    run_count: int
    graded_trial_count: int
    can_run: bool


@dataclass(frozen=True, slots=True)
class MemberCountRow:
    """Visible member viewer facts computed once for `POST /tasks/counts`."""

    task: Task
    run_count: int
    graded_trial_count: int
    can_run: bool
    run_readiness: RunReadinessRead


def _axis_keys(axis: TaxonomyAxis, keys: Sequence[str]) -> tuple[str, ...]:
    """Validate one axis against the benchmark registry: known keys, its cap and a
    required primary."""
    # `multiple` is an ordinary key, valid alone or beside real domains in any order,
    # so it needs no rule of its own here.
    ordered = tuple(dict.fromkeys(key.strip() for key in keys if key.strip()))
    policy = BENCHMARK_TAXONOMY_REGISTRY.policy_for(axis)
    unknown = [
        key for key in ordered if BENCHMARK_TAXONOMY_REGISTRY.term(axis, key) is None
    ]
    if unknown:
        raise CustomBenchmarkInvalid(f"unknown {axis.value} keys: {', '.join(unknown)}")
    if len(ordered) > policy.max_selections:
        raise CustomBenchmarkInvalid(
            f"at most {policy.max_selections} {axis.value} keys"
        )
    if policy.requires_primary and not ordered:
        raise CustomBenchmarkInvalid(f"a primary {axis.value} is required")
    return ordered


def validate_fields(fields: BenchmarkFields) -> BenchmarkFields:
    """Normalize and check every field before any row is written."""
    name = fields.name.strip()
    if not name:
        raise CustomBenchmarkInvalid("name is required")
    if fields.visibility != "private":
        raise CustomBenchmarkInvalid(
            "an admin makes a benchmark public with Publish, not with this field"
        )
    return BenchmarkFields(
        name=name,
        description=fields.description.strip(),
        domain_keys=_axis_keys(TaxonomyAxis.DOMAIN, fields.domain_keys),
        capability_keys=_axis_keys(TaxonomyAxis.CAPABILITY, fields.capability_keys),
        environment_keys=_axis_keys(TaxonomyAxis.ENVIRONMENT, fields.environment_keys),
        tags=tuple(dict.fromkeys(tag.strip() for tag in fields.tags if tag.strip())),
    )


async def _flush_named(session: AsyncSession) -> None:
    """Flushes in a savepoint, turning a taken live name into a conflict."""
    try:
        async with session.begin_nested():
            await session.flush()
    except IntegrityError as exc:
        if "uq_custom_benchmarks_owner_name_live" in str(exc):
            raise CustomBenchmarkConflict(
                "you already have a benchmark with that name"
            ) from exc
        raise


async def create_custom_benchmark(
    session: AsyncSession,
    principal: Principal,
    fields: BenchmarkFields,
    references: Sequence[tuple[UUID, str]] = (),
    *,
    mark: bool = True,
    organization_id: UUID | None = None,
) -> CustomBenchmark:
    """Validates the fields and adds a private benchmark owned by the caller, holding
    the caller's own exact versions in *references* order; a refusal adds nothing."""
    valid = validate_fields(fields)
    # Tasks are locked before the benchmark row exists, as every member write does.
    tasks = await _owned_versions(session, principal.user_id, references)
    benchmark = CustomBenchmark(
        owner_id=principal.user_id,
        organization_id=organization_id,
        name=valid.name,
        description=valid.description,
        visibility="private",
        domain_keys=list(valid.domain_keys),
        capability_keys=list(valid.capability_keys),
        environment_keys=list(valid.environment_keys),
        taxonomy_version=BENCHMARK_TAXONOMY_REGISTRY.version,
        tags=list(valid.tags),
    )
    # The outer savepoint makes the row and its fill atomic; a refusal takes both.
    async with session.begin_nested():
        session.add(benchmark)
        await _flush_named(session)
        if tasks:
            await _append_members(session, benchmark, tasks)
        # Even with no members: the legacy group exists, and its board says it is empty;
        # a caller that forks into it passes `mark=False` and marks after the forks.
        if mark:
            await _mark_member_boards(session, benchmark)
    return benchmark


async def load_owned(
    session: AsyncSession,
    principal: Principal,
    benchmark_id: UUID,
    *,
    for_update: bool = False,
    # Callers pass at most one lock flag as true; publishing passes these two as
    # complements, so the branch order below never picks between two asked modes.
    for_no_key_update: bool = False,
    for_share: bool = False,
    edit: bool | None = None,
    launch: bool = False,
) -> CustomBenchmark:
    """Load for owners/admins by default; explicit edit or launch opts in to shared
    access. Anyone without the required access gets not found, never forbidden."""
    query = sa.select(CustomBenchmark).where(
        CustomBenchmark.benchmark_id == benchmark_id
    )
    if launch:
        query = query.where(launch_access(principal))
    elif edit is not None:
        query = query.where(benchmark_access(principal, edit=edit))
    elif not principal.is_admin:
        # Fork targets use this owner-only default; Edit grants require explicit opt-in.
        query = query.where(CustomBenchmark.owner_id == principal.user_id)
    if for_update or for_no_key_update:
        query = query.with_for_update(key_share=for_no_key_update)
    elif for_share:
        query = query.with_for_update(read=True)
    if for_update or for_no_key_update or for_share:
        query = query.execution_options(populate_existing=True)
    benchmark = await session.scalar(query)
    if benchmark is None:
        raise CustomBenchmarkNotFound(f"no custom benchmark {benchmark_id}")
    return benchmark


def require_live(benchmark: CustomBenchmark) -> None:
    """Refuse new work on archived benchmarks or an admitted deletion."""
    if benchmark.deletion_started_at is not None:
        raise CustomBenchmarkConflict("this custom benchmark deletion has started")
    if benchmark.archived_at is not None:
        raise CustomBenchmarkConflict("this custom benchmark is archived")


async def load_launchable(
    session: AsyncSession,
    principal: Principal,
    benchmark_id: UUID,
    *,
    campaign: bool,
    for_share: bool = False,
) -> CustomBenchmark:
    """The benchmark *principal* may launch on now, by the rule every launch applies; a
    campaign's needs it published. Refuses as `load_owned` and `require_live` do."""
    benchmark = await load_owned(
        session, principal, benchmark_id, for_share=for_share, launch=True
    )
    require_live(benchmark)
    # A campaign launches only on a published benchmark. An admin may run a private
    # one, so this check under the lock is what refuses a start after an unpublish.
    if campaign and not is_published(benchmark):
        raise CustomBenchmarkNotFound(f"no custom benchmark {benchmark_id}")
    return benchmark


#: Why a published benchmark refuses its owner's and editors' changes.
PUBLISHED_LOCKED = "this benchmark is published; only an admin changes it now"


def require_unpublished(benchmark: CustomBenchmark, principal: Principal) -> None:
    """Refuse a non-admin change to a published benchmark's fields or members."""
    if is_published(benchmark) and not principal.is_admin:
        raise CustomBenchmarkConflict(PUBLISHED_LOCKED)


#: Benchmarks holding a selection's first version that one match compares, newest
#: first; an owner past this many makes a new benchmark instead of a slow match.
MATCH_CANDIDATES = 100


def _task_count(principal: Principal) -> sa.ScalarSelect[int]:
    """Count benchmark members readable by the caller."""
    return (
        sa.select(sa.func.count())
        .select_from(CustomBenchmarkTask)
        .join(Task, Task.task_id == CustomBenchmarkTask.task_id)
        .where(
            CustomBenchmarkTask.benchmark_id == CustomBenchmark.benchmark_id,
            visible_to(principal),
        )
        .correlate(CustomBenchmark)
        .scalar_subquery()
    )


def _live_owned(principal: Principal) -> tuple[sa.ColumnElement[bool], ...]:
    """The caller's own unarchived benchmarks: what a list or a match may name."""
    return (
        CustomBenchmark.owner_id == principal.user_id,
        CustomBenchmark.archived_at.is_(None),
    )


def _kept_by_repository() -> sa.Exists:
    """Whether a repository keeps the selected benchmark, whoever owns that source."""
    return sa.exists().where(RepoBenchmark.benchmark_id == CustomBenchmark.benchmark_id)


def _owner_name() -> sa.ScalarSelect[str | None]:
    """The selected benchmark's owner's display name."""
    return (
        sa.select(User.display_name)
        .where(User.user_id == CustomBenchmark.owner_id)
        .correlate(CustomBenchmark)
        .scalar_subquery()
    )


async def list_owned(
    session: AsyncSession,
    principal: Principal,
    *,
    limit: int,
    offset: int,
    shared: bool = False,
    organization: bool = False,
) -> tuple[list[OwnedBenchmark], int]:
    """One page of the caller's live benchmarks, or of those shared with them or private
    to their organization, most recently changed first, and how many there are."""
    live = _live_owned(principal)
    if shared:
        live = (
            benchmark_grant(principal, CustomBenchmark.benchmark_id),
            CustomBenchmark.owner_id != principal.user_id,
            CustomBenchmark.archived_at.is_(None),
        )
    elif organization:
        live = (
            member_benchmark(principal),
            CustomBenchmark.owner_id != principal.user_id,
            CustomBenchmark.visibility == "private",
        )
    return await _benchmark_page(
        session,
        principal,
        live,
        (CustomBenchmark.updated_at.desc(), CustomBenchmark.name.asc()),
        limit=limit,
        offset=offset,
    )


def _escape_like(value: str) -> str:
    """Escape LIKE metacharacters for a literal substring search."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def list_published(
    session: AsyncSession,
    principal: Principal,
    *,
    limit: int,
    offset: int,
    q: str | None = None,
    domain: str | None = None,
    capability: str | None = None,
) -> tuple[list[OwnedBenchmark], int]:
    """One page of published live benchmarks, newest published first, matching the
    name or description and each key given."""
    where: list[sa.ColumnElement[bool]] = [public_benchmark()]
    if q and q.strip():
        literal = _escape_like(q.strip())
        pattern = f"%{literal}%"
        # Review finding (a two-character ESCAPE) is invalid: asyncpg initializes
        # the dialect for standard_conforming_strings; Postgres sees one character.
        where.append(
            sa.or_(
                CustomBenchmark.name.ilike(pattern, escape="\\"),
                CustomBenchmark.description.ilike(pattern, escape="\\"),
            )
        )
    if domain:
        where.append(CustomBenchmark.domain_keys.contains([domain]))
    if capability:
        where.append(CustomBenchmark.capability_keys.contains([capability]))
    return await _benchmark_page(
        session,
        principal,
        where,
        (CustomBenchmark.published_at.desc(), CustomBenchmark.benchmark_id.asc()),
        limit=limit,
        offset=offset,
    )


async def _benchmark_page(
    session: AsyncSession,
    principal: Principal,
    where: Sequence[sa.ColumnElement[bool]],
    order: Sequence[sa.UnaryExpression[Any]],
    *,
    limit: int,
    offset: int,
) -> tuple[list[OwnedBenchmark], int]:
    """One page of the benchmarks *where* selects, in *order*, and their total."""
    rows = await session.execute(
        sa.select(
            CustomBenchmark,
            _task_count(principal),
            benchmark_access(principal, edit=True),
            _kept_by_repository(),
            _owner_name(),
            member_benchmark(principal),
        )
        .where(*where)
        .order_by(*order)
        .limit(limit)
        .offset(offset)
    )
    total = await session.scalar(
        sa.select(sa.func.count()).select_from(CustomBenchmark).where(*where)
    )
    return (
        [
            OwnedBenchmark(benchmark, count or 0, edit_granted, kept, owner, member)
            for benchmark, count, edit_granted, kept, owner, member in rows.all()
        ],
        total or 0,
    )


async def require_runnable(
    session: AsyncSession, principal: Principal, references: Sequence[tuple[UUID, str]]
) -> None:
    """Refuse *references* naming a task twice, a version the caller cannot see, or
    one that cannot run now, with each such version's reason."""
    wanted = dict(references)
    if len(wanted) != len(references):
        raise CustomBenchmarkInvalid("a task may appear only once")
    tasks = [
        task
        for task in await session.scalars(
            sa.select(Task)
            .where(Task.task_id.in_(wanted), visible_to(principal))
            .order_by(Task.org, Task.name, Task.version)
        )
        if wanted[task.task_id] == task.digest
    ]
    if len(tasks) != len(wanted):
        raise CustomBenchmarkInvalid(
            "a selected task version is no longer there; reload and select again"
        )
    readiness = await run_readiness(session, tasks)
    blocked = [
        f"{task.org}/{task.name} v{task.version}: {read.reason or read.admission.value}"
        for task in tasks
        if not (read := readiness[task.task_id]).runnable
    ]
    if blocked:
        more = f"; and {len(blocked) - 3} more" if len(blocked) > 3 else ""
        raise CustomBenchmarkInvalid(
            f"cannot run now, so untick: {'; '.join(blocked[:3])}{more}"
        )


async def find_exact(
    session: AsyncSession,
    principal: Principal,
    references: Sequence[tuple[UUID, str]],
) -> OwnedBenchmark | None:
    """The caller's most recently changed live benchmark whose members are exactly
    *references* in any order, among the newest `MATCH_CANDIDATES` holding the first."""
    wanted = list(dict.fromkeys(references))
    if len(wanted) != len(references):
        raise CustomBenchmarkInvalid("a task may appear only once")
    member = CustomBenchmarkTask.benchmark_id == CustomBenchmark.benchmark_id
    pair = sa.tuple_(CustomBenchmarkTask.task_id, CustomBenchmarkTask.task_digest)
    # Reviewed: this scan is linear in the caller's own live benchmarks, as the list
    # read beside it is (`list_owned`: the same filter and sort, plus a count). With
    # 5,000 benchmarks all holding the first version both take under 10 ms, so no
    # membership key or quota is added for it.
    newest = (
        sa.select(CustomBenchmark.benchmark_id)
        .where(*_live_owned(principal), sa.exists().where(member, pair == wanted[0]))
        .order_by(CustomBenchmark.updated_at.desc(), CustomBenchmark.benchmark_id)
        .limit(MATCH_CANDIDATES)
    )
    # Per candidate: an index probe per asked version, and a scan that stops at the
    # first member outside them, so no benchmark's whole membership is ever read.
    held = sa.select(sa.func.count()).where(member, pair.in_(wanted)).scalar_subquery()
    found = (
        await session.execute(
            sa.select(CustomBenchmark, _kept_by_repository())
            .where(
                CustomBenchmark.benchmark_id.in_(newest),
                ~sa.exists().where(member, pair.not_in(wanted)),
                held == len(wanted),
            )
            .order_by(CustomBenchmark.updated_at.desc(), CustomBenchmark.benchmark_id)
            .limit(1)
        )
    ).first()
    if found is None:
        return None
    benchmark, kept = found
    return OwnedBenchmark(benchmark, len(wanted), kept_by_repository=kept)


async def owned_detail(
    session: AsyncSession, principal: Principal, benchmark_id: UUID
) -> OwnedBenchmark:
    """The caller's benchmark with its member count."""
    benchmark = await load_owned(session, principal, benchmark_id, edit=False)
    count, edit_granted, kept, owner, member = (
        await session.execute(
            sa.select(
                _task_count(principal),
                benchmark_access(principal, edit=True),
                _kept_by_repository(),
                _owner_name(),
                member_benchmark(principal),
            ).where(CustomBenchmark.benchmark_id == benchmark_id)
        )
    ).one()
    listing = None
    if principal.is_admin:
        listing = (
            await session.execute(
                sa.select(
                    PublicBenchmark.listed_at, PublicBenchmark.refreshed_at
                ).where(PublicBenchmark.benchmark_id == benchmark_id)
            )
        ).one_or_none()
    return OwnedBenchmark(
        benchmark,
        count or 0,
        edit_granted,
        kept,
        owner,
        member,
        *(listing or (None, None)),
    )


async def update_custom_benchmark(
    session: AsyncSession,
    principal: Principal,
    benchmark_id: UUID,
    fields: BenchmarkFields,
) -> CustomBenchmark:
    """Replaces a live benchmark's fields after registry validation."""
    benchmark = await load_owned(
        session, principal, benchmark_id, for_update=True, edit=True
    )
    require_live(benchmark)
    require_unpublished(benchmark, principal)
    valid = validate_fields(fields)
    renamed = benchmark.name != valid.name
    benchmark.name = valid.name
    benchmark.description = valid.description
    benchmark.domain_keys = list(valid.domain_keys)
    benchmark.capability_keys = list(valid.capability_keys)
    benchmark.environment_keys = list(valid.environment_keys)
    benchmark.taxonomy_version = BENCHMARK_TAXONOMY_REGISTRY.version
    benchmark.tags = list(valid.tags)
    benchmark.updated_at = datetime.now(UTC)
    await _flush_named(session)
    if renamed:
        await refresh_listings(session, CustomBenchmark.benchmark_id == benchmark_id)
    return benchmark


async def refresh_listings(
    session: AsyncSession,
    where: sa.ColumnElement[bool],
    *,
    cause: str = "listing_metadata",
) -> None:
    """Ask the refresh of each listing whose benchmark *where* picks: its card and task
    list copy names and taxonomy labels that no score change rewrites."""
    listed = await session.scalars(
        sa.select(PublicBenchmark.benchmark_id)
        .join(
            CustomBenchmark,
            CustomBenchmark.benchmark_id == PublicBenchmark.benchmark_id,
        )
        .where(where)
    )
    if owners := [(LISTING, benchmark_id) for benchmark_id in listed]:
        request_rebuilds(session, owners, cause=cause)


async def publication_changed(session: AsyncSession) -> None:
    """Ask every listing for a pass once a benchmark opens or closes to every reader: a
    published benchmark lends its groups' runs to any listing holding the same tasks."""
    await refresh_listings(session, sa.true(), cause="listing_publication")


async def close_listing(session: AsyncSession, benchmark_id: UUID) -> None:
    """Take a benchmark off the public site with its stored documents; only an admin's
    new listing brings it back."""
    await session.execute(
        sa.delete(PublicBenchmark).where(PublicBenchmark.benchmark_id == benchmark_id)
    )


async def archive_custom_benchmark(
    session: AsyncSession, principal: Principal, benchmark_id: UUID
) -> CustomBenchmark:
    """Stamps a live benchmark archived; its members and runs are kept."""
    from ge_api.services.human_review_access import lock_benchmark_reviews

    # Edit access first, unlocked, so a refused caller takes no review key; the key is
    # before the row, so a review writer commits first or reads the archive (STA-900).
    await load_owned(session, principal, benchmark_id, edit=True)
    await lock_benchmark_reviews(session, benchmark_id)
    benchmark = await load_owned(
        session, principal, benchmark_id, for_no_key_update=True, edit=True
    )
    require_live(benchmark)
    require_unpublished(benchmark, principal)
    from ge_api.services.canonical_task_counts import lock_benchmark_writes

    # Its trigger rewrites the members' keys, so member rows lock first (`lock_order`).
    await lock_benchmark_writes(session, benchmark_id)
    benchmark.archived_at = datetime.now(UTC)
    benchmark.updated_at = benchmark.archived_at
    await close_listing(session, benchmark_id)
    from ge_api.services.canonical_task_counts import queue_benchmark_families

    await queue_benchmark_families(session, benchmark_id)
    if is_published(benchmark):
        from ge_api.services.campaigns import end_benchmark_campaigns

        await publication_changed(session)
        await close_benchmark_pages(session, benchmark_id)
        await session.flush()
        await end_benchmark_campaigns(session, benchmark_id, mark_boards=True)
    else:
        if benchmark.organization_id is not None:
            await close_benchmark_pages(
                session, benchmark_id, organization_id=benchmark.organization_id
            )
        await session.flush()
    return benchmark


async def _rewrite_members(
    session: AsyncSession, benchmark_id: UUID, task_ids: Sequence[UUID]
) -> set[UUID]:
    """Keeps only these members, renumbered from 0 in this order, in place, and returns
    the dropped ones; nothing re-inserts, so no foreign key re-checks a task row."""
    from ge_api.services.canonical_task_counts import lock_benchmark_writes

    # Two statements write members: their trigger locks come in order first.
    await lock_benchmark_writes(session, benchmark_id)
    # The ids go as one array parameter: one bind each would pass Postgres's 32,767.
    ids = sa.bindparam("ids", list(task_ids), type_=postgresql.ARRAY(sa.Uuid))
    dropped = set(
        await session.scalars(
            sa.text(
                "DELETE FROM custom_benchmark_tasks"
                " WHERE benchmark_id = :benchmark_id AND NOT (task_id = ANY(:ids))"
                " RETURNING task_id"
            ).bindparams(ids, benchmark_id=benchmark_id)
        )
    )
    # One UPDATE: a second would re-check (and lock) every task key it touched, and the
    # deferrable key lets it permute the ordinals; it writes only places that moved.
    updated = await session.execute(
        sa.text(
            "UPDATE custom_benchmark_tasks AS member SET ordinal = wanted.place - 1"
            " FROM unnest(:ids) WITH ORDINALITY AS wanted(task_id, place)"
            " WHERE member.benchmark_id = :benchmark_id"
            " AND member.task_id = wanted.task_id"
            " AND member.ordinal IS DISTINCT FROM wanted.place - 1"
        ).bindparams(ids, benchmark_id=benchmark_id)
    )
    # Raw SQL skips the identity map, so member rows loaded before are stale now.
    for stale in [
        row
        for row in session.identity_map.values()
        if isinstance(row, CustomBenchmarkTask) and row.benchmark_id == benchmark_id
    ]:
        session.expunge(stale)
    if dropped or updated.rowcount:  # type: ignore[attr-defined]
        # Review finding (6875fU) shown invalid: this import runs after module
        # initialization, as the notice in analyses.py does.
        from ge_api.services.live_changes import notify_comparison_definition

        benchmark = await session.get_one(CustomBenchmark, benchmark_id)
        await notify_comparison_definition(session, benchmark_id, benchmark=benchmark)
    return dropped


async def require_members(
    session: AsyncSession, benchmark_id: UUID, expected_task_ids: Sequence[UUID]
) -> dict[UUID, str]:
    """The live members and their digests, refused unless they are the set expected."""
    current = {
        row.task_id: row.task_digest
        for row in await session.scalars(
            sa.select(CustomBenchmarkTask).where(
                CustomBenchmarkTask.benchmark_id == benchmark_id
            )
        )
    }
    if set(expected_task_ids) != set(current):
        raise MembersChanged(
            "the benchmark's members changed since they were read; reload before saving"
        )
    return current


async def set_member_order(
    session: AsyncSession,
    principal: Principal,
    benchmark_id: UUID,
    task_ids: Sequence[UUID],
    expected_task_ids: Sequence[UUID],
) -> CustomBenchmark:
    """Reorder or drop existing members without adding tasks."""
    benchmark = await load_owned(
        session, principal, benchmark_id, for_update=True, edit=True
    )
    require_live(benchmark)
    require_unpublished(benchmark, principal)
    if len(set(task_ids)) != len(task_ids):
        raise CustomBenchmarkInvalid("a task may appear only once")
    current = await require_members(session, benchmark_id, expected_task_ids)
    strangers = [str(task_id) for task_id in task_ids if task_id not in current]
    if strangers:
        raise CustomBenchmarkConflict(
            f"not members of this benchmark: {', '.join(strangers)}"
        )
    dropped = await _rewrite_members(session, benchmark_id, task_ids)
    benchmark.updated_at = datetime.now(UTC)
    await session.flush()
    await _mark_member_boards(session, benchmark, dropped, follow=True, adding=False)
    return benchmark


async def _follow_dropped(
    session: AsyncSession,
    benchmark_id: UUID,
    dropped: Collection[UUID],
    extra: Collection[UUID] = (),
    *,
    mark_boards: bool = False,
) -> None:
    """Follow the carries a dropped member's publication kept counting, as a task change
    does; the rows the member and publish triggers queued project first."""
    # Local: the campaign and projection modules import this one.
    from ge_api.services.campaign_cells import follow_queued_jobs
    from ge_api.services.comparison_verdicts import follow_comparisons
    from ge_api.services.lock_order import lock_owners
    from ge_api.services.score_projection import project_before_locks

    projected, changed = await project_before_locks(session, [benchmark_id], defer=True)
    # A close with no queued scores still needs the owner's lock before its outside
    # score read. The benchmark row allows the regrade's board FK key share.
    await lock_owners(session, [benchmark_id])
    if mark_boards:
        from ge_api.services.analyze_stats import mark_publication_scope_boards

        await mark_publication_scope_boards(session, benchmark_id)
    families = changed | set((await _member_families(session, dropped)).values())
    await follow_queued_jobs(
        session, projected, extra, families=families, withdrawing=True
    )
    await follow_comparisons(session, projected)


async def follow_closed(
    session: AsyncSession,
    benchmark_id: UUID,
    extra: Collection[UUID] = (),
    *,
    mark_boards: bool = False,
) -> None:
    """Follow the carries a closing benchmark's members held; its own live campaigns
    (*extra*) lock FOR UPDATE with the touched ones in one id-sorted pass."""
    await session.flush()
    members = await session.scalars(
        sa.select(CustomBenchmarkTask.task_id).where(
            CustomBenchmarkTask.benchmark_id == benchmark_id
        )
    )
    await _follow_dropped(
        session, benchmark_id, set(members), extra, mark_boards=mark_boards
    )


async def append_forks(
    session: AsyncSession, benchmark: CustomBenchmark, forks: Sequence[Task]
) -> None:
    """Add the owner's own forks at the end, in the order given."""
    require_live(benchmark)
    for fork in forks:
        if fork.contributor_id != benchmark.owner_id or fork.forked_from_digest is None:
            raise CustomBenchmarkConflict(
                f"{fork.qualified_name} is not a fork this benchmark's owner made"
            )
    await _append_members(session, benchmark, forks)
    if forks:
        await _mark_member_boards(session, benchmark)


async def _append_members(
    session: AsyncSession, benchmark: CustomBenchmark, tasks: Sequence[Task]
) -> None:
    """Append validated versions within the caller-held benchmark lock; the public
    edit that called it recalculates the boards once its member list is final."""
    # Review finding (STA-338, update the in-app guide) shown invalid: no guide
    # in docs_seed stated the member cap, and the removal adds no check for a
    # guide to list. Adding "there is no limit" would document an absence.
    from ge_api.services.canonical_task_counts import lock_benchmark_writes

    await lock_benchmark_writes(
        session, benchmark.benchmark_id, [task.task_id for task in tasks]
    )
    (start,) = (
        await session.execute(
            sa.select(
                sa.func.coalesce(sa.func.max(CustomBenchmarkTask.ordinal) + 1, 0),
            ).where(CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id)
        )
    ).one()
    if is_published(benchmark):
        # Publish admits only approved members, so an admin's append must keep that.
        # Local: sharing imports this module.
        from ge_api.services.benchmark_sharing import require_approved_members

        await require_approved_members(
            session, benchmark.benchmark_id, adding=[task.task_id for task in tasks]
        )
    session.add_all(
        CustomBenchmarkTask(
            benchmark_id=benchmark.benchmark_id,
            ordinal=(start or 0) + offset,
            task_id=fork.task_id,
            task_digest=fork.digest,
        )
        for offset, fork in enumerate(tasks)
    )
    # A member of a published or shared benchmark queues its family by trigger
    # (20261202_benchmark_access_marks_boards), as its drop and repoint do.
    benchmark.updated_at = datetime.now(UTC)
    await session.flush()
    if tasks:
        from ge_api.services.live_changes import notify_comparison_definition

        await notify_comparison_definition(
            session, benchmark.benchmark_id, benchmark=benchmark
        )


async def _mark_member_boards(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    changed: Iterable[UUID] = (),
    *,
    follow: bool = False,
    adding: bool = True,
) -> None:
    """Mark the boards that compare the member list, after it changed, and when *adding*
    give live campaigns its added members; with *follow* changed carries follow."""
    # Review finding (PR 1174, the import cycle lets leaderboard code break member
    # writes) does not hold: `mark_saved_groups` only writes marks and rebuilds nothing
    # in this commit. Local: the leaderboard imports this.
    from ge_api.services.analyze_stats import mark_member_boards
    from ge_api.services.campaign_cells import (
        PINNED_STATUSES,
        follow_added_members,
        follow_queued_jobs,
    )
    from ge_api.services.comparison_verdicts import follow_comparisons
    from ge_api.services.score_projection import project_before_locks

    # Queued scores project first (`lock_order.STAGES`), this owner locked with theirs;
    # their campaign and comparison steps wait for the marks, as `repoint_members` does.
    projected, families = await project_before_locks(
        session, [benchmark.benchmark_id], defer=True
    )
    members = await _member_families(session, changed)
    await mark_member_boards(session, benchmark, members)
    if follow:
        families |= set(members.values())
    pinned = sa.select(Campaign.campaign_id).where(
        Campaign.custom_benchmark_id == benchmark.benchmark_id,
        Campaign.status.in_(PINNED_STATUSES),
    )
    # Passed as *extra* so they lock FOR UPDATE at once, as a repoint's campaigns do;
    # a reorder or drop adds nothing, so it leaves joins their key shares.
    extra = list(await session.scalars(pinned)) if adding else []
    added = await follow_queued_jobs(
        session, projected, extra, families=families, withdrawing=follow, adding=adding
    )
    if extra and not added:
        # Again here only for a follow whose savepoint failed; its ask commits with this
        # add, so the ask's recount sees the grown total. Review findings shown invalid:
        # that recount runs before the add, or a campaign appears between the reads.
        campaigns = await session.scalars(
            pinned.order_by(Campaign.campaign_id).with_for_update()
        )
        await follow_added_members(session, list(campaigns))
    await follow_comparisons(session, projected)


async def _mark_member_boards_batch(
    session: AsyncSession, benchmark_ids: Collection[UUID], changed: Iterable[UUID] = ()
) -> None:
    """Mark the affected benchmarks' boards after their member lists change."""
    # Review finding (no Evidence rule 4 timings) does not hold: PR 2406's body records
    # the flow, dataset, cold and warm timings and target, and calls the timing gain
    # unverified; the batch-marks test pins the statement count this changes.
    from ge_api.services.analyze_stats import mark_member_boards_batch

    await mark_member_boards_batch(
        session, benchmark_ids, await _member_families(session, changed)
    )


async def _member_families(
    session: AsyncSession, changed: Iterable[UUID]
) -> dict[UUID, tuple[str, str]]:
    """Read the families of member versions affected by a write."""
    ids = list(changed)
    return (
        {
            row.task_id: (row.org, row.name)
            for row in await session.execute(
                sa.select(Task.task_id, Task.org, Task.name).where(
                    Task.task_id == sa.any_(uuid_array(ids))
                )
            )
        }
        if ids
        else {}
    )


def moves_on_save(
    principal: Principal, owner_id: str, *, new_task_id: UUID
) -> sa.ColumnElement[bool]:
    """The benchmarks a save by *principal* moves to *new_task_id*: editable live
    ones, and published ones only for an admin when it is not unapproved."""
    return sa.and_(
        CustomBenchmark.owner_id == owner_id,
        benchmark_access(principal, edit=True),
        CustomBenchmark.archived_at.is_(None),
        CustomBenchmark.deletion_started_at.is_(None),
        # A published benchmark keeps its version for non-admins and on any
        # unapproved generated version (checked in SQL since inserts skip refresh).
        sa.or_(~public_benchmark(), ~unapproved_origin(new_task_id))
        if principal.is_admin
        else ~public_benchmark(),
    )


async def repoint_members(
    session: AsyncSession,
    principal: Principal,
    old: Task,
    new: Task,
    *,
    keep: Collection[UUID] = (),
) -> None:
    """Move editable live benchmarks and open tiles, then mark their boards.
    Archived, deleting and ineligible published benchmarks stay on the old version."""
    # The member trigger queues a move on a published or shared benchmark, since the old
    # version leaves what its readers see.
    # Local: the campaign and projection modules import this one.
    from ge_api.services.campaign_cells import (
        PINNED_STATUSES,
        follow_new_versions,
        follow_queued_jobs,
    )
    from ge_api.services.comparison_verdicts import follow_comparisons
    from ge_api.services.live_changes import notify_comparison_definition
    from ge_api.services.score_projection import project_before_locks

    moved_benchmarks = (
        await session.scalars(
            sa.select(CustomBenchmark)
            .join(
                CustomBenchmarkTask,
                CustomBenchmarkTask.benchmark_id == CustomBenchmark.benchmark_id,
            )
            .where(
                moves_on_save(principal, old.contributor_id, new_task_id=new.task_id),
                CustomBenchmarkTask.task_id == old.task_id,
                CustomBenchmark.benchmark_id.not_in(list(keep)),
            )
            # By id, whatever the plan, so saves sharing benchmarks lock them alike.
            .order_by(CustomBenchmark.benchmark_id)
            .with_for_update(of=CustomBenchmark)
        )
    ).all()
    if not moved_benchmarks:
        return
    moved = [benchmark.benchmark_id for benchmark in moved_benchmarks]
    from ge_api.services.canonical_task_counts import lock_task_writes

    # The move's trigger locks the family's members and the new version's key.
    # Review (2026-12-05, #3585): both callers insert `new` in this transaction, so the
    # label write before this refreshes only `new`'s own rows (no member row names it
    # yet), and no other session can lock its uncommitted key and wait in a cycle.
    await lock_task_writes(session, keys=[new.task_id], task_ids=[old.task_id])
    # Rows first: the member trigger queues the move, which projects with the rest.
    await session.execute(
        sa.update(CustomBenchmarkTask)
        .where(
            CustomBenchmarkTask.task_id == old.task_id,
            CustomBenchmarkTask.benchmark_id.in_(moved),
        )
        .values(task_id=new.task_id, task_digest=new.digest)
    )
    await session.execute(
        sa.update(CustomBenchmark)
        .where(CustomBenchmark.benchmark_id.in_(moved))
        .values(updated_at=datetime.now(UTC))
    )
    # Queued scores project first (`lock_order.STAGES`): their families, turns and
    # owners lock with the moved owners, so nothing below asks an earlier stage.
    projected, changed = await project_before_locks(session, moved, defer=True)
    await _mark_member_boards_batch(session, moved, [old.task_id, new.task_id])
    pinned = sa.select(Campaign.campaign_id).where(
        Campaign.custom_benchmark_id.in_(moved), Campaign.status.in_(PINNED_STATUSES)
    )
    # The projection's campaigns and the pinned ones lock in one id order, then its
    # campaign step runs; its comparisons come last, as the drain's issues do.
    await follow_queued_jobs(
        session, projected, list(await session.scalars(pinned)), changed
    )
    # FOR UPDATE waits out a join's key share, so no claim reads a tile this moves; a
    # claimed, running or finished tile keeps the version its run was launched on.
    # Review finding shown invalid: no cycle with a job's tile-then-recount order. Job,
    # join and reconcile paths hold the campaign before any tile, open returned ones
    # included, and `follow_queued_jobs` took it FOR UPDATE before its own tiles.
    campaigns = await session.scalars(
        pinned.order_by(Campaign.campaign_id).with_for_update()
    )
    await follow_new_versions(session, [(c, old.task_id) for c in campaigns])
    await follow_comparisons(session, projected)
    await notify_comparison_definition(session, benchmarks=moved_benchmarks)


def member_rows_query(benchmark_id: UUID, principal: Principal) -> sa.Select:
    """Members joined to their exact task version, in benchmark order."""
    return (
        sa.select(CustomBenchmarkTask, Task)
        .join(
            Task,
            sa.and_(
                Task.task_id == CustomBenchmarkTask.task_id,
                Task.digest == CustomBenchmarkTask.task_digest,
            ),
        )
        .where(CustomBenchmarkTask.benchmark_id == benchmark_id, visible_to(principal))
        .order_by(CustomBenchmarkTask.ordinal.asc())
    )


def newest_by_name(members: Iterable[Task]) -> dict[tuple[str, str], Task]:
    """Each `org/name` among *members* with its highest version, in first-seen order."""
    newest: dict[tuple[str, str], Task] = {}
    for task in members:
        name = (task.org, task.name)
        if name not in newest or task.version > newest[name].version:
            newest[name] = task
    return newest


async def list_members(
    session: AsyncSession,
    principal: Principal,
    benchmark_id: UUID,
    *,
    limit: int,
    offset: int,
) -> tuple[list[MemberRow], int]:
    """One page of the benchmark's members in ordinal order, and the total."""
    await load_owned(session, principal, benchmark_id, edit=False)
    query = member_rows_query(benchmark_id, principal)
    total = await session.scalar(
        sa.select(sa.func.count()).select_from(query.order_by(None).subquery())
    )
    rows = (
        await session.execute(
            query.add_columns(runnable_to(principal)).limit(limit).offset(offset)
        )
    ).all()
    counts = await graded_counts(session, principal, (row[1] for row in rows))
    return (
        [
            MemberRow(
                membership,
                task,
                *counts.get((task.org, task.name), (0, 0)),
                bool(can_run),
            )
            for membership, task, can_run in rows
        ],
        total or 0,
    )


async def member_counts(
    session: AsyncSession,
    principal: Principal,
    benchmark_id: UUID,
    task_ids: Sequence[UUID],
    *,
    include_unrunnable: bool = False,
) -> tuple[dict[UUID, MemberCountRow], list[UUID] | None]:
    """Viewer-scoped counts, `runnable_to` grant, and readiness for named members,
    plus optional benchmark-wide unrunnable ids when `include_unrunnable` is set."""
    await load_owned(session, principal, benchmark_id, edit=False)
    wanted = set(task_ids)
    # Review (STA-663 pre-push) shown invalid: API schema requires nonempty task_ids.
    # This internal behavior is specified; the ticket leaves the API boundary unchanged.
    if not wanted and not include_unrunnable:
        return {}, None
    stmt = member_rows_query(benchmark_id, principal).add_columns(
        runnable_to(principal)
    )
    if not include_unrunnable:
        stmt = stmt.where(Task.task_id == sa.any_(uuid_array(wanted)))
    rows = (await session.execute(stmt)).all()
    all_tasks = [task for _, task, _ in rows]
    readiness = await run_readiness(session, all_tasks)
    unrunnable = (
        [task.task_id for task in all_tasks if not readiness[task.task_id].runnable]
        if include_unrunnable
        else None
    )
    page_rows = [
        (task, bool(can_run)) for _, task, can_run in rows if task.task_id in wanted
    ]
    counts = await graded_counts(session, principal, (task for task, _ in page_rows))
    facts = {
        task.task_id: MemberCountRow(
            task=task,
            run_count=counts.get((task.org, task.name), (0, 0))[0],
            graded_trial_count=counts.get((task.org, task.name), (0, 0))[1],
            can_run=can_run,
            run_readiness=readiness[task.task_id],
        )
        for task, can_run in page_rows
    }
    return facts, unrunnable


async def _owned_versions(
    session: AsyncSession, owner_id: str, references: Sequence[tuple[UUID, str]]
) -> list[Task]:
    """The owner's exact task versions in *references* order, share-locked; a
    repeated task, another owner's or another digest is refused."""
    wanted = dict(references)
    if len(wanted) != len(references):
        raise CustomBenchmarkInvalid("a task may appear only once")
    by_id = {
        task.task_id: task
        for task in await session.scalars(
            sa.select(Task)
            .where(Task.task_id.in_(wanted), Task.contributor_id == owner_id)
            .order_by(Task.task_id)
            .with_for_update(read=True)
        )
    }
    if len(by_id) != len(wanted) or any(
        wanted[task_id] != task.digest for task_id, task in by_id.items()
    ):
        raise CustomBenchmarkInvalid(
            "select exact task versions belonging to this benchmark's owner"
        )
    return [by_id[task_id] for task_id, _ in references]


async def append_owned_tasks(
    session: AsyncSession,
    principal: Principal,
    benchmark_id: UUID,
    references: Sequence[tuple[UUID, str]],
) -> CustomBenchmark:
    """Append exact owner tasks, ignoring identical members, and recalculate the
    boards when any was added."""
    benchmark, added = await _append_owned(session, principal, benchmark_id, references)
    if added:
        await _mark_member_boards(session, benchmark, added)
    return benchmark


async def _append_owned(
    session: AsyncSession,
    principal: Principal,
    benchmark_id: UUID,
    references: Sequence[tuple[UUID, str]],
) -> tuple[CustomBenchmark, list[UUID]]:
    """Lock exact owner tasks before their benchmark, ignoring identical members;
    returns the benchmark and the task ids it added."""
    benchmark = await load_owned(session, principal, benchmark_id)
    require_live(benchmark)
    require_unpublished(benchmark, principal)
    tasks = await _owned_versions(session, benchmark.owner_id, references)
    benchmark = await load_owned(session, principal, benchmark_id, for_update=True)
    await session.refresh(benchmark)
    require_live(benchmark)
    require_unpublished(benchmark, principal)
    current = {
        row.task_id: row.task_digest
        for row in await session.scalars(
            sa.select(CustomBenchmarkTask).where(
                CustomBenchmarkTask.benchmark_id == benchmark_id
            )
        )
    }
    additions = []
    for task in tasks:
        if task.task_id in current:
            if current[task.task_id] != task.digest:
                raise CustomBenchmarkConflict("existing member has another digest")
            continue
        additions.append(task)
    await _append_members(session, benchmark, additions)
    return benchmark, [task.task_id for task in additions]


async def replace_owned_tasks(
    session: AsyncSession,
    principal: Principal,
    benchmark_id: UUID,
    references: Sequence[tuple[UUID, str]],
) -> CustomBenchmark:
    """Make the members exactly these owner versions, in this order."""
    # Review note (PR 804): appending first, then rewriting, keeps the lock order
    # every member write uses. Deleting first would lock the benchmark before its
    # tasks. A refusal is reported as "the benchmark was not moved".
    benchmark, added = await _append_owned(session, principal, benchmark_id, references)
    dropped = await _rewrite_members(
        session, benchmark_id, [task_id for task_id, _ in references]
    )
    # No follow and no campaign: its one caller imports as a contributor, which
    # `require_unpublished` refuses on a published benchmark, and only those have
    # campaigns. Review finding (a drop-only import locks live campaigns) shown invalid
    # for that reason: the pinned select finds none, so nothing waits on a join.
    await _mark_member_boards(session, benchmark, {*added, *dropped})
    return benchmark
