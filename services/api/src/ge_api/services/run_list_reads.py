"""REST pages read from the stored run rows. Until a build finishes, or while a waiting
ask moves a run into or out of a page, the live queries answer the page instead."""

from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import Any, NamedTuple
from uuid import UUID

import sqlalchemy as sa
from pydantic import ValidationError
from sqlalchemy.dialects.postgresql import JSONB, aggregate_order_by
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.base import text_array, uuid_array
from ge_api.db.plan_mode import plan_as
from ge_api.db.tables import (
    JobSubmission,
    RunListAsk,
    RunListKey,
    RunListPart,
    RunListRow,
    RunListState,
    Task,
)
from ge_api.schemas import RunRead
from ge_api.services.run_list_rows import (
    OWNER_KEY,
    PARTS,
    SHAPE,
    assemble_run,
    stored_text_search,
)
from ge_api.services.run_visibility import (
    run_family,
    task_graded_counts,
    viewer_run_grants,
    viewer_run_keys,
    withheld_runs,
)
from ge_api.services.runs import (
    RunFilters,
    RunSort,
    SortOrder,
    _order_by,
    after_cursor,
    graded_run_conditions,
    list_graded_runs_by_tasks,
    list_runs,
    live_run_reads,
    retry_access,
    run_conditions,
    run_read,
)
from ge_api.services.visibility import visible_to
from ge_core.ports.identity import Principal

logger = logging.getLogger(__name__)

#: What a page carries from a stored row: the row, the shape it was written for, the
#: submitter, and what the sorts read.
_CARRIED = ("job_id", "row", "shape", "submitted_by", "submitted_at", "status_rank")


class Viewer(NamedTuple):
    """A reader's row keys, live-shared runs, and preference-only part keys."""

    principal: Principal | None
    keys: list[str]
    live: list[UUID]
    preference_keys: Sequence[str] = ()

    @property
    def part_keys(self) -> list[str]:
        """The keys a part is stored under that this reader holds, and a `live:` key for
        each live share."""
        # Review finding (preference-only key unlocks other fields) shown invalid:
        # the real regrade writer's source-only part holds only human_preference.
        prefixes = tuple(prefix for part in PARTS for prefix in part.keys)
        return [
            *(key for key in self.keys if key.startswith(prefixes)),
            *(f"live:{job_id}" for job_id in self.live),
            *self.preference_keys,
        ]


async def _viewer(session: AsyncSession, principal: Principal | None) -> Viewer:
    """The access keys *principal* holds, its live-shared runs beyond them, and the
    live keys of the preference sources it reads."""
    extras, preference_keys = await viewer_run_grants(session, principal)
    keys = await viewer_run_keys(
        session, principal, include_filter_keys=False, live=extras
    )
    return Viewer(
        principal,
        [key for key in keys if not key.startswith("live:")],
        extras,
        preference_keys,
    )


def _has_key(keys: Sequence[str]) -> sa.ColumnElement[bool]:
    """Whether the run holds any of *keys*."""
    return sa.exists().where(
        RunListKey.job_id == RunListRow.job_id,
        RunListKey.key == sa.any_(text_array(keys)),
    )


def _readable(viewer: Viewer) -> sa.ColumnElement[bool]:
    """Whether the viewer may read the stored run: it holds a key of the run, or the run
    is one it shares through a live check."""
    held = _has_key(viewer.keys)
    if not viewer.live:
        return held
    return sa.or_(held, RunListRow.job_id == sa.any_(uuid_array(viewer.live)))


def _conditions(viewer: Viewer, filters: RunFilters) -> list[sa.ColumnElement[bool]]:
    """`list_runs`' visibility and filters over the stored columns and keys, less the
    asked runs no stored row serves this viewer yet (`withheld_runs`)."""
    # NOT IN over the primary key: `withheld_runs` is uncorrelated, over its own rows.
    withheld = withheld_runs(
        viewer.principal, viewer.keys, viewer.live, viewer.preference_keys
    )
    where = [_readable(viewer), RunListRow.job_id.not_in(withheld)]
    if filters.graded_only:
        where.append(RunListRow.graded.is_(True))
    if not filters.include_purged:
        where.append(RunListRow.purged.is_(False))
    if filters.statuses:
        where.append(RunListRow.status.in_(list(filters.statuses)))
    if filters.task_id is not None and filters.all_versions:
        # Only a task the reader can see names its family; a hidden id reads nothing.
        family = (
            sa.select(_family_key(Task))
            .where(Task.task_id == filters.task_id, visible_to(viewer.principal))
            .scalar_subquery()
        )
        where.append(
            sa.exists().where(
                RunListKey.job_id == RunListRow.job_id, RunListKey.key == family
            )
        )
    elif filters.task_id is not None:
        where.append(RunListRow.task_id == filters.task_id)
    if filters.submitted_by:
        where.append(RunListRow.submitted_by == filters.submitted_by)
    if filters.q:
        where.append(stored_text_search(filters.q))
    for prefix, value in (
        ("dataset:", filters.dataset_id),
        ("cb:", filters.custom_benchmark_id),
        ("agent:", filters.agent or None),
    ):
        if value is not None:
            where.append(_has_key([f"{prefix}{value}"]))
    if filters.grouped is not None:
        where.append(RunListRow.grouped == filters.grouped)
    if filters.since is not None:
        where.append(RunListRow.submitted_at >= filters.since)
    return where


def _family_key(source: Any) -> sa.ColumnElement[str]:
    """The `family:` key the rows give a run of *source*'s `org`/`name` family."""
    return sa.literal("family:") + source.org + "/" + source.name


def _requested_families(
    principal: Principal | None, task_ids: Sequence[UUID]
) -> sa.Subquery:
    """The family and `family:` key of each task in *task_ids* the reader can see."""
    return (
        sa.select(Task.org, Task.name, _family_key(Task).label("key"))
        .where(Task.task_id == sa.any_(uuid_array(task_ids)), visible_to(principal))
        .subquery("requested_families")
    )


def _moving(
    stored: Sequence[sa.ColumnElement[bool]],
    live: sa.ColumnElement[bool],
    families: sa.Subquery | None = None,
) -> sa.ColumnElement[bool]:
    """Whether a run whose ask waits meets the *live* rule and not the *stored* one, or
    the reverse, under each of *families* if given, so the rows would list others."""
    asked = sa.select(RunListAsk.job_id)
    lives: sa.Select[Any] = (
        sa.select(JobSubmission.job_id)
        .outerjoin(Task, Task.task_id == JobSubmission.task_id)
        .where(JobSubmission.job_id.in_(asked), live)
    )
    rows: sa.Select[Any] = sa.select(RunListRow.job_id).where(
        RunListRow.job_id.in_(asked), *stored
    )
    if families is not None:
        ran, held = run_family("ran"), aliased(RunListKey)
        lives = (
            lives.join(ran, ran.c.task_id == JobSubmission.task_id)
            .join(
                families,
                sa.and_(families.c.org == ran.c.org, families.c.name == ran.c.name),
            )
            .add_columns(families.c.key)
        )
        rows = (
            rows.join(held, held.job_id == RunListRow.job_id)
            .where(held.key.in_(sa.select(families.c.key)))
            .add_columns(held.key)
        )
    # Review: "a status change leaves a status-sorted page in its old order" stands as
    # designed: a stored page orders by its rows' columns until the pass rewrites them,
    # as the REST reads note and the Runs guide say; Zero's list orders the same way.
    # Both EXCEPTs use the same inputs. Compiling them twice for JIT took over 10 s
    # on 2026-11-27, even when the build check skipped both inputs at execution.
    live_set = sa.select(lives.cte("moving_live").prefix_with("MATERIALIZED"))
    stored_set = sa.select(rows.cte("moving_rows").prefix_with("MATERIALIZED"))
    return sa.or_(
        live_set.except_(stored_set).exists(), stored_set.except_(live_set).exists()
    )


def _served(moving: sa.ColumnElement[bool]) -> tuple[sa.ColumnElement[Any], ...]:
    """The build's shape and, only once it is `SHAPE`, whether *moving* holds, for a
    statement to read beside its own columns."""
    shape = sa.select(RunListState.shape).scalar_subquery()
    return shape, sa.case((shape == SHAPE, moving), else_=sa.false())


def _live_reason(shape: str | None, moving: bool) -> str | None:
    """Why a read comes from the live queries: no build of `SHAPE` finished, or a
    waiting ask moves a run into or out of it; None when the rows serve it."""
    if shape != SHAPE:
        return "building"
    return "pending" if moving else None


def _read_live(reason: str) -> None:
    """Log that a whole read came from the live queries, and why."""
    logger.warning("run_list_live_read reason=%s", reason)


async def _stored_count(
    session: AsyncSession, viewer: Viewer, filters: RunFilters
) -> int | None:
    """How many stored runs match the viewer's filters, read with whether the rows can
    serve the page; None, after logging why, when the live queries must answer it."""
    stored = _conditions(viewer, filters)
    live = run_conditions(viewer.principal, filters)
    counted = sa.select(sa.func.count()).select_from(RunListRow).where(*stored)
    total, shape, moving = (
        await session.execute(
            sa.select(counted.scalar_subquery(), *_served(_moving(stored, live)))
        )
    ).one()
    if reason := _live_reason(shape, moving):
        _read_live(reason)
        return None
    return int(total)


def _unlocked(source: Any, viewer: Viewer) -> sa.ColumnElement[Any]:
    """The part bodies *viewer*'s keys unlock for each run of *source*; no viewer holds
    the owner part's key (`OWNER_KEY`), so `_owner` reads that part."""
    held = viewer.part_keys
    unlocked: sa.ColumnElement[Any] = sa.null()
    if held:
        unlocked = (
            sa.select(
                sa.func.jsonb_agg(
                    aggregate_order_by(
                        RunListPart.body, RunListPart.part, RunListPart.key
                    ),
                    type_=JSONB,
                )
            )
            .where(
                RunListPart.job_id == source.c.job_id,
                RunListPart.key == sa.any_(text_array(held)),
            )
            .scalar_subquery()
        )
    return unlocked


def _owner(source: Any, principal: Principal | None) -> sa.ColumnElement[Any]:
    """The owner part of each run of *source* where `viewer_owns` holds: every row for
    an operator, otherwise the reader's own runs, and none for a visitor."""
    owner = (
        sa.select(RunListPart.body)
        .where(RunListPart.job_id == source.c.job_id, RunListPart.key == OWNER_KEY)
        .scalar_subquery()
    )
    if principal is None:
        return sa.null()
    if principal.is_admin:
        return owner
    return sa.case((source.c.submitted_by == principal.user_id, owner))


def _asked(source: Any) -> sa.ColumnElement[bool]:
    """Whether an ask for the run of *source* waits in `run_list_asks`."""
    return sa.exists().where(RunListAsk.job_id == source.c.job_id)


def _stale(row: Any, shape: str, asked: bool) -> str | None:
    """Why a stored row cannot serve its reader, read live instead: another shape, a run
    whose ask waits, or no reward map to lay parts over; None when the row serves."""
    if shape != SHAPE:
        return "shape"
    if asked:
        return "asked"
    return None if isinstance(row.get("trial_rewards"), dict) else "schema"


def _order(sort: RunSort, order: SortOrder, source: Any) -> list[sa.ColumnElement[Any]]:
    """`list_runs`' `ORDER BY` (`runs._order_by`) over *source*'s stored columns."""
    return _order_by(
        sort,
        order,
        source.best_reward,
        submitted_at=source.submitted_at,
        status=source.status_rank,
        job_id=source.job_id,
    )


def _page(
    viewer: Viewer,
    filters: RunFilters,
    sort: RunSort,
    order: SortOrder,
    limit: int,
    offset: int,
    after: tuple[datetime, UUID] | None = None,
) -> sa.Select[Any]:
    """One page of the viewer's runs with each run's unlocked parts and owner part."""
    columns = RunListRow.__table__.c
    where = [*_conditions(viewer, filters)]
    if after is not None:
        where.append(after_cursor(columns.submitted_at, columns.job_id, after))
    ranked = (
        sa.select(*(columns[name] for name in (*_CARRIED, "best_reward")))
        .where(*where)
        .order_by(*_order(sort, order, columns))
        .limit(limit)
        .offset(offset)
        .subquery("ranked")
    )
    return sa.select(
        # The submit time too: a page's last row keys the cursor of the next page.
        *(ranked.c[name] for name in _CARRIED[:5]),
        _asked(ranked).label("asked"),
        _unlocked(ranked, viewer).label("unlocked"),
        _owner(ranked, viewer.principal).label("owner"),
    ).order_by(*_order(sort, order, ranked.c))


async def _read(
    session: AsyncSession,
    viewer: Viewer,
    fetched: Sequence[Any],
    listed: sa.ColumnElement[bool],
) -> list[RunRead]:
    """Each fetched run's `RunRead`: its row with the viewer's parts laid over, and the
    one field no row holds; a row that cannot serve is read live under *listed*."""
    principal = viewer.principal
    # `own` only spares a statement for runs `retry_access` refuses (it needs the
    # submitter); the retry-access test holds the two together.
    own = [
        run.job_id
        for run in fetched
        if principal is not None and run.submitted_by == principal.user_id
    ]
    retry = await retry_access(session, principal, own) if principal and own else set()
    reads: dict[UUID, RunRead] = {}
    unread: dict[UUID, str] = {}
    for run in fetched:
        if reason := _stale(run.row, run.shape, run.asked):
            unread[run.job_id] = reason
            continue
        owner = [run.owner] if run.owner else []
        body = assemble_run(run.row, [*(run.unlocked or []), *owner])
        try:
            reads[run.job_id] = RunRead.model_validate(
                {**body, "can_retry_agent": run.job_id in retry}
            )
        except ValidationError:
            unread[run.job_id] = "schema"
    for job_id, reason in unread.items():
        logger.warning("run_list_live_read job=%s reason=%s", job_id, reason)
    if unread:
        # The page's live rule again: a run that left it after `_moving` looked (an
        # ask committed between the statements) drops out instead of showing changed.
        reads.update(await live_run_reads(session, principal, list(unread), listed))
    return [reads[run.job_id] for run in fetched if run.job_id in reads]


async def read_runs(
    session: AsyncSession,
    principal: Principal | None,
    filters: RunFilters,
    *,
    sort: RunSort = RunSort.SUBMITTED_AT,
    order: SortOrder = SortOrder.DESC,
    limit: int,
    offset: int,
) -> tuple[list[RunRead], int]:
    """A page of the runs *principal* may read and their total: the stored rows once a
    build finished, `list_runs` until then or while an ask moves one."""
    items, total, _ = await read_runs_page(
        session,
        principal,
        filters,
        sort=sort,
        order=order,
        limit=limit,
        offset=offset,
    )
    return items, total


async def read_runs_page(
    session: AsyncSession,
    principal: Principal | None,
    filters: RunFilters,
    *,
    sort: RunSort = RunSort.SUBMITTED_AT,
    order: SortOrder = SortOrder.DESC,
    limit: int,
    offset: int,
    after: tuple[datetime, UUID] | None = None,
) -> tuple[list[RunRead], int, tuple[datetime, UUID] | None]:
    """`read_runs` and the last fetched run's key, or None if the fetch came back short.
    A dropped run still counts as fetched, so a short page can have a next one."""
    ordered = (sort, order) == (RunSort.SUBMITTED_AT, SortOrder.DESC)
    if after is not None and not ordered:
        raise ValueError("a cursor pages only the submit-time, newest-first order")
    viewer = await _viewer(session, principal)
    total = await _stored_count(session, viewer, filters)
    if total is None:
        rows, total = await list_runs(
            session,
            principal,
            filters,
            sort=sort,
            order=order,
            limit=limit,
            offset=offset,
            after=after,
        )
        return (
            [run_read(row, principal) for row in rows],
            total,
            _last_fetched([row.job for row in rows], limit),
        )
    if offset >= total:
        return [], total, None
    page = (
        await session.execute(_page(viewer, filters, sort, order, limit, offset, after))
    ).all()
    listed = run_conditions(viewer.principal, filters)
    return await _read(session, viewer, page, listed), total, _last_fetched(page, limit)


def _last_fetched(fetched: Sequence[Any], limit: int) -> tuple[datetime, UUID] | None:
    """The submit time and job id of the last of *fetched*, when *limit* is filled."""
    if len(fetched) < limit:
        return None
    last = fetched[-1]
    return last.submitted_at, last.job_id


async def _families_live_reason(
    session: AsyncSession, viewer: Viewer, families: sa.Subquery
) -> str | None:
    """Why a graded read of *families* comes from the live queries, read in one
    statement; None when the rows serve it (`_live_reason`)."""
    moving = _moving(
        _conditions(viewer, RunFilters(graded_only=True)),
        graded_run_conditions(viewer.principal),
        families=families,
    )
    shape, moved = (await session.execute(sa.select(*_served(moving)))).one()
    return _live_reason(shape, moved)


async def _graded_live_reason(
    session: AsyncSession, viewer: Viewer, task_ids: Sequence[UUID]
) -> str | None:
    """Why the by-tasks read of *task_ids* comes from the live queries."""
    return await _families_live_reason(
        session, viewer, _requested_families(viewer.principal, task_ids)
    )


def _graded_page(
    viewer: Viewer, task_ids: Sequence[UUID], limit: int, offset: int
) -> sa.Select[Any]:
    """Each requested task's newest graded runs the viewer may read, of any version or
    returned fork, *limit* + 1 of each so a caller sees whether more follow."""
    requested = (
        sa.values(sa.column("task_id", sa.Uuid), name="requested_tasks")
        .data([(task_id,) for task_id in task_ids])
        .alias()
    )
    seeds = (
        sa.select(
            requested.c.task_id.label("requested_id"),
            _family_key(Task).label("family"),
        )
        .join(Task, Task.task_id == requested.c.task_id)
        .where(visible_to(viewer.principal))
        .cte("requested_families")
    )
    columns = RunListRow.__table__.c
    candidates = (
        sa.select(*(columns[name] for name in _CARRIED))
        .where(
            *_conditions(viewer, RunFilters(graded_only=True)),
            sa.exists()
            .where(
                RunListKey.job_id == RunListRow.job_id, RunListKey.key == seeds.c.family
            )
            .correlate(seeds, RunListRow),
        )
        .order_by(columns.submitted_at.desc().nullslast(), columns.job_id.desc())
        .limit(limit + 1)
        .offset(offset)
        .correlate(seeds)
        .lateral("candidate_runs")
    )
    picked = (
        sa.select(seeds.c.requested_id, *(candidates.c[name] for name in _CARRIED))
        .select_from(seeds)
        .join(candidates, sa.true())
        .subquery("picked")
    )
    return sa.select(
        picked.c.requested_id,
        *(picked.c[name] for name in _CARRIED[:4]),
        _asked(picked).label("asked"),
        _unlocked(picked, viewer).label("unlocked"),
        _owner(picked, viewer.principal).label("owner"),
    ).order_by(
        picked.c.requested_id,
        picked.c.submitted_at.desc().nullslast(),
        picked.c.job_id.desc(),
    )


async def graded_runs_by_tasks(
    session: AsyncSession,
    principal: Principal,
    *,
    task_ids: Sequence[UUID],
    limit: int,
    offset: int = 0,
) -> dict[UUID, tuple[list[RunRead], bool]]:
    """Each task's newest completed graded runs and whether more follow: the stored
    rows once a build finished, else `list_graded_runs_by_tasks` (`_live_reason`)."""
    requested = list(task_ids)
    if not requested:
        return {}
    viewer = await _viewer(session, principal)
    if reason := await _graded_live_reason(session, viewer, requested):
        _read_live(reason)
        live = await list_graded_runs_by_tasks(
            session, principal, task_ids=requested, limit=limit, offset=offset
        )
        return {
            task_id: ([run_read(row, principal) for row in rows], more)
            for task_id, (rows, more) in live.items()
        }
    # Its custom plan scans every stored run once per asked task, and `auto` plans a
    # connection's first five runs that way (timings: the cutover runbook).
    async with plan_as(session, "force_generic_plan"):
        page = await session.execute(_graded_page(viewer, requested, limit, offset))
    fetched = page.all()
    listed = graded_run_conditions(viewer.principal)
    reads = {
        read.job_id: read for read in await _read(session, viewer, fetched, listed)
    }
    held: dict[UUID, list[RunRead]] = {task_id: [] for task_id in requested}
    seen = dict.fromkeys(requested, 0)
    for run in fetched:
        seen[run.requested_id] += 1
        if seen[run.requested_id] <= limit and run.job_id in reads:
            held[run.requested_id].append(reads[run.job_id])
    return {task_id: (held[task_id], seen[task_id] > limit) for task_id in requested}


def _asked_families(families: Sequence[tuple[str, str]]) -> sa.Subquery:
    """The `org`, `name` and `family:` key of each of *families*, from arrays so the
    statement keeps a cache key; `_requested_families` gives them for tasks."""
    asked = (
        sa.func.unnest(
            text_array([org for org, _ in families]),
            text_array([name for _, name in families]),
        )
        .table_valued(sa.column("org", sa.Text), sa.column("name", sa.Text))
        .render_derived()
    )
    return sa.select(
        asked.c.org, asked.c.name, _family_key(asked.c).label("key")
    ).subquery("requested_families")


def _stored_counts(viewer: Viewer, keys: Sequence[str]) -> sa.Select[Any]:
    """Per `family:` key of *keys*: the graded runs the viewer reads, their counted
    trials, and how many of those cannot answer for every reader or wait on an ask."""
    family = aliased(RunListKey, name="family_key")
    unsure = sa.or_(
        RunListRow.shape != SHAPE,
        RunListRow.counted_trials.is_(None),
        RunListRow.counted_trials_open.is_(None),
        RunListRow.counted_trials != RunListRow.counted_trials_open,
        _asked(RunListRow.__table__),
    )
    # Review finding (an added-grade job is a run to the live count, none to the rows)
    # shown invalid: every trial of such a job is non-authoritative, so the live count
    # has no run for it either; held by
    # `test_another_judges_added_grade_is_no_run_to_either_count`.
    return (
        sa.select(
            family.key,
            sa.func.count(),
            sa.func.sum(RunListRow.counted_trials),
            sa.func.count().filter(unsure),
        )
        .select_from(family)
        .join(RunListRow, RunListRow.job_id == family.job_id)
        .where(
            family.key == sa.any_(text_array(keys)),
            *_conditions(viewer, RunFilters(graded_only=True)),
        )
        .group_by(family.key)
    )


async def graded_counts(
    session: AsyncSession, principal: Principal | None, tasks: Iterable[Task]
) -> dict[tuple[str, str], tuple[int, int]]:
    """`task_graded_counts` from the stored rows once a build finished; a family with a
    run that cannot answer for all readers, or waits on an ask, is answered live."""
    asked = list(tasks)
    families = sorted({(task.org, task.name) for task in asked})
    if not families:
        return {}
    viewer = await _viewer(session, principal)
    if reason := await _families_live_reason(
        session, viewer, _asked_families(families)
    ):
        _read_live(reason)
        return await task_graded_counts(session, principal, asked)
    named = {f"family:{org}/{name}": (org, name) for org, name in families}
    # Review findings (pre-push, no plan pin; more round trips than one live statement)
    # shown invalid: on the seed the member's and operator's statement ran no generic
    # plan in 24 reads and DB time fell for all four readers ("Member counts", okf).
    # Review finding (a run graded between the gate and this read is omitted) shown
    # invalid: the answer equals a read just before that grade, and the next gate sees
    # its ask and goes live; `graded_runs_by_tasks` has the same gate-then-read pair.
    rows = (await session.execute(_stored_counts(viewer, list(named)))).all()
    counts = {named[key]: (runs, int(trials or 0)) for key, runs, trials, _ in rows}
    live = {named[key] for key, _runs, _trials, unsure in rows if unsure}
    if live:
        _read_live("mixed")
        for family in live:
            counts.pop(family, None)
        counts.update(
            await task_graded_counts(
                session,
                principal,
                [task for task in asked if (task.org, task.name) in live],
            )
        )
    return counts
