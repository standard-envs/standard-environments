"""REST reads of the stored run rows: a page, its count, and what no row holds for
everyone; until a build is finished they are `list_runs`' own."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, NamedTuple
from uuid import UUID

import sqlalchemy as sa
from pydantic import ValidationError
from sqlalchemy.dialects.postgresql import JSONB, aggregate_order_by
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import text_array, uuid_array
from ge_api.db.tables import (
    JobSubmission,
    RunListAsk,
    RunListKey,
    RunListPart,
    RunListRow,
    RunListState,
    Task,
)
from ge_api.schemas import RunRead, ViewerReadsRead
from ge_api.services.benchmark_access import shared_job
from ge_api.services.run_list_rows import (
    OWNER_KEY,
    PARTS,
    SHAPE,
    assemble_run,
    stored_text_search,
)
from ge_api.services.run_visibility import (
    AUDIENCES,
    HARBOR_RUN_KIND,
    job_visible_to,
    viewer_run_keys,
    withheld_runs,
)
from ge_api.services.runs import (
    RunSort,
    SortOrder,
    list_graded_runs_by_tasks,
    list_runs,
    live_run_reads,
    retry_access,
    run_read,
)
from ge_api.services.visibility import visible_to
from ge_core.ports.identity import Principal
from ge_core.ports.runner import RunStatus

logger = logging.getLogger(__name__)

#: What a page carries from a stored row: the row, the shape it was written for, the
#: submitter, and what the sorts read.
_CARRIED = ("job_id", "row", "shape", "submitted_by", "submitted_at", "status_rank")


@dataclass(frozen=True, slots=True)
class RunFilters:
    """What narrows a list of runs, as `list_runs` takes it."""

    statuses: Sequence[RunStatus] | None = None
    task_id: UUID | None = None
    all_versions: bool = False
    dataset_id: UUID | None = None
    custom_benchmark_id: UUID | None = None
    grouped: bool | None = None
    graded_only: bool = False
    agent: str | None = None
    submitted_by: str | None = None
    q: str | None = None
    since: datetime | None = None
    include_purged: bool = False


class Viewer(NamedTuple):
    """A reader of stored runs: who, the keys its rows and parts unlock by, and the runs
    it shares only through `shared_job`'s per-reader check (`run_live_checks`)."""

    principal: Principal | None
    keys: list[str]
    live: list[UUID]

    @property
    def part_keys(self) -> list[str]:
        """The keys a part is stored under that this reader holds, and a `live:` key for
        each live share."""
        prefixes = tuple(prefix for part in PARTS for prefix in part.keys)
        return [
            *(key for key in self.keys if key.startswith(prefixes)),
            *(f"live:{job_id}" for job_id in self.live),
        ]


async def _viewer(session: AsyncSession, principal: Principal | None) -> Viewer:
    """The keys *principal* holds, and the live-checked runs `shared_job` shares with
    them; a visitor and an operator hold no such share."""
    keys = await viewer_run_keys(session, principal)
    if principal is None or principal.is_admin:
        return Viewer(principal, keys, [])
    live = await session.scalars(
        sa.select(RunListRow.job_id)
        .join(JobSubmission, JobSubmission.job_id == RunListRow.job_id)
        .where(
            RunListRow.live_check,
            AUDIENCES["evidence"](),
            shared_job(principal, JobSubmission.job_id),
        )
    )
    return Viewer(principal, keys, list(live))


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
    withheld = withheld_runs(viewer.principal, viewer.keys, viewer.live)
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
            sa.select(sa.literal("family:") + Task.org + "/" + Task.name)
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


def _not_built() -> None:
    """Log that a read came from the live queries because no build finished."""
    logger.warning("run_list_live_read reason=building")


async def _stored_count(
    session: AsyncSession, viewer: Viewer, filters: RunFilters
) -> int | None:
    """How many runs the viewer's filters match, with the build's shape read in the same
    statement; None when no build finished for this reader's `SHAPE`."""
    total, built = (
        await session.execute(
            sa.select(sa.func.count(), sa.select(RunListState.shape).scalar_subquery())
            .select_from(RunListRow)
            .where(*_conditions(viewer, filters))
        )
    ).one()
    if built == SHAPE:
        return int(total)
    _not_built()
    return None


async def count_runs(
    session: AsyncSession, principal: Principal | None, filters: RunFilters
) -> int:
    """How many runs *principal* may read under *filters*: the stored count, or the
    live total of a one-run page until a build finished."""
    viewer = await _viewer(session, principal)
    total = await _stored_count(session, viewer, filters)
    if total is not None:
        return total
    _rows, total = await list_runs(
        session, principal, **asdict(filters), limit=1, offset=0
    )
    return total


def _unlocked(source: Any, viewer: Viewer) -> sa.ColumnElement[Any]:
    """The part bodies *viewer*'s keys unlock for each run of *source*; the owner part
    is never read here, since it carries no preference."""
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
    """The owner part of each run of *source* where `viewer_owns` holds: every row to an
    operator, the reader's own else, none to a visitor."""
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


def _stale(shape: str, asked: bool) -> str | None:
    """Why a stored row cannot serve its reader, read live instead: a row of another
    shape, or a run whose ask waits; None when the row serves."""
    if shape != SHAPE:
        return "shape"
    return "asked" if asked else None


async def _built(session: AsyncSession) -> bool:
    """Whether a build of the stored rows finished for `SHAPE`."""
    return await session.scalar(sa.select(RunListState.shape)) == SHAPE


async def _live_preferences(
    session: AsyncSession,
    principal: Principal,
    job_ids: Sequence[UUID],
    shown: Mapping[UUID, Any] | None,
) -> dict[UUID, dict[str, Any] | None]:
    """Each run's preference as the live reads give *principal* where it differs from
    the one *shown* holds, or with no row a signed-out reader's; null where none."""
    mine = await live_run_reads(session, principal, job_ids)
    if shown is None:
        public = await live_run_reads(session, None, job_ids)
        shown = {
            job_id: read.human_preference.model_dump(mode="json")
            if read.human_preference
            else None
            for job_id, read in public.items()
        }
    changed: dict[UUID, dict[str, Any] | None] = {}
    for job_id, read in mine.items():
        preference = read.human_preference
        told = preference.model_dump(mode="json") if preference else None
        if told != shown.get(job_id):
            changed[job_id] = told
    return changed


async def _live_viewer_reads(
    session: AsyncSession,
    principal: Principal,
    job_ids: Sequence[UUID],
    shown: Mapping[UUID, Any] | None = None,
) -> tuple[list[UUID], dict[UUID, dict[str, Any] | None]]:
    """The runs among *job_ids* `list_runs` would list for *principal*, purged or not,
    and the preferences they read other than *shown*'s; the answer no row can give."""
    visible = list(
        await session.scalars(
            sa.select(JobSubmission.job_id).where(
                JobSubmission.job_id == sa.any_(uuid_array(job_ids)),
                JobSubmission.kind == HARBOR_RUN_KIND,
                job_visible_to(principal),
                ~JobSubmission.adds_grade,
            )
        )
    )
    return visible, await _live_preferences(session, principal, visible, shown)


async def _stored_viewer_reads(
    session: AsyncSession,
    principal: Principal,
    viewer: Viewer,
    job_ids: Sequence[UUID],
) -> tuple[list[UUID], dict[UUID, dict[str, Any] | None]]:
    """The stored runs among *job_ids* the viewer may read, from one statement, and each
    preference their parts change; an asked run or another shape's row is read live."""
    source = RunListRow.__table__
    fetched = (
        await session.execute(
            sa.select(
                source.c.job_id,
                source.c.row,
                source.c.shape,
                _asked(source),
                _unlocked(source, viewer),
            ).where(source.c.job_id == sa.any_(uuid_array(job_ids)), _readable(viewer))
        )
    ).all()
    readable: list[UUID] = []
    changed: dict[UUID, dict[str, Any] | None] = {}
    shown: dict[UUID, Any] = {}
    for job_id, row, shape, asked, unlocked in fetched:
        if reason := _stale(shape, asked):
            logger.warning("run_list_live_read job=%s reason=%s", job_id, reason)
            shown[job_id] = row.get("human_preference")
            continue
        readable.append(job_id)
        body = assemble_run(row, unlocked or [])
        if body.get("human_preference") != row.get("human_preference"):
            changed[job_id] = body.get("human_preference")
    if shown:
        visible, live = await _live_viewer_reads(session, principal, list(shown), shown)
        readable += visible
        changed |= live
    return readable, changed


async def viewer_reads(
    session: AsyncSession, principal: Principal, job_ids: Sequence[UUID]
) -> ViewerReadsRead:
    """Of the runs among *job_ids* *principal* reads: those they may retry the agent of
    and each preference that differs from the row's; live until a build finished."""
    if not job_ids:
        return ViewerReadsRead(can_retry_agent=[], human_preference={})
    viewer = await _viewer(session, principal)
    if await _built(session):
        readable, changed = await _stored_viewer_reads(
            session, principal, viewer, job_ids
        )
    else:
        _not_built()
        readable, changed = await _live_viewer_reads(session, principal, job_ids)
    retry = await retry_access(session, principal, readable) if readable else set()
    return ViewerReadsRead.model_validate(
        {
            "can_retry_agent": [job_id for job_id in job_ids if job_id in retry],
            "human_preference": changed,
        }
    )


def _order(sort: RunSort, order: SortOrder, source: Any) -> list[sa.ColumnElement[Any]]:
    """`list_runs`' `ORDER BY` over *source*'s columns: nulls last, then `job_id`."""
    column = {
        RunSort.SUBMITTED_AT: source.submitted_at,
        RunSort.STATUS: source.status_rank,
        RunSort.REWARD: source.best_reward,
    }[sort]
    directed = column.asc() if order is SortOrder.ASC else column.desc()
    return [directed.nullslast(), source.job_id.desc()]


def _page(
    viewer: Viewer,
    filters: RunFilters,
    sort: RunSort,
    order: SortOrder,
    limit: int,
    offset: int,
) -> sa.Select[Any]:
    """One page of the viewer's runs with each run's unlocked parts and owner part."""
    columns = RunListRow.__table__.c
    ranked = (
        sa.select(*(columns[name] for name in (*_CARRIED, "best_reward")))
        .where(*_conditions(viewer, filters))
        .order_by(*_order(sort, order, columns))
        .limit(limit)
        .offset(offset)
        .subquery("ranked")
    )
    return sa.select(
        *(ranked.c[name] for name in _CARRIED[:4]),
        _asked(ranked),
        _unlocked(ranked, viewer),
        _owner(ranked, viewer.principal),
    ).order_by(*_order(sort, order, ranked.c))


async def _read(
    session: AsyncSession, viewer: Viewer, fetched: Sequence[Any]
) -> list[RunRead]:
    """Each fetched run's `RunRead`: its row with the viewer's parts laid over, and the
    one field no row holds, computed here; a row that cannot serve is read live."""
    principal = viewer.principal
    own = [
        job_id
        for job_id, _row, _shape, submitted_by, *_ in fetched
        if principal is not None and submitted_by == principal.user_id
    ]
    retry = await retry_access(session, principal, own) if principal and own else set()
    reads: dict[UUID, RunRead] = {}
    unread: dict[UUID, str] = {}
    for job_id, row, shape, _submitted_by, asked, unlocked, owner in fetched:
        if reason := _stale(shape, asked):
            unread[job_id] = reason
            continue
        body = assemble_run(row, [*(unlocked or []), *([owner] if owner else [])])
        try:
            reads[job_id] = RunRead.model_validate(
                {**body, "can_retry_agent": job_id in retry}
            )
        except ValidationError:
            unread[job_id] = "schema"
    for job_id, reason in unread.items():
        logger.warning("run_list_live_read job=%s reason=%s", job_id, reason)
    if unread:
        reads.update(await live_run_reads(session, principal, list(unread)))
    return [reads[job_id] for job_id, *_ in fetched if job_id in reads]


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
    """A page of the runs *principal* may read and how many there are, from the stored
    rows once a build finished and by `list_runs` until then."""
    viewer = await _viewer(session, principal)
    total = await _stored_count(session, viewer, filters)
    if total is None:
        rows, total = await list_runs(
            session,
            principal,
            **asdict(filters),
            sort=sort,
            order=order,
            limit=limit,
            offset=offset,
        )
        return [run_read(row, principal) for row in rows], total
    if offset >= total:
        return [], total
    page = (
        await session.execute(_page(viewer, filters, sort, order, limit, offset))
    ).all()
    return await _read(session, viewer, page), total


def _graded_page(
    viewer: Viewer, task_ids: Sequence[UUID], limit: int, offset: int
) -> sa.Select[Any]:
    """Each requested task's newest graded runs the viewer may read, one more than
    *limit* each so a caller can tell whether there are more; a run of any version of
    the task or of a fork returned to it counts, and a hidden task reads nothing."""
    requested = (
        sa.values(sa.column("task_id", sa.Uuid), name="requested_tasks")
        .data([(task_id,) for task_id in task_ids])
        .alias()
    )
    seeds = (
        sa.select(
            requested.c.task_id.label("requested_id"),
            (sa.literal("family:") + Task.org + "/" + Task.name).label("family"),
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
        _asked(picked),
        _unlocked(picked, viewer),
        _owner(picked, viewer.principal),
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
    """The newest completed graded runs of each task and whether there are more, from
    the stored rows once a build finished and by `list_graded_runs_by_tasks` until
    then."""
    requested = list(task_ids)
    if not requested:
        return {}
    viewer = await _viewer(session, principal)
    if not await _built(session):
        _not_built()
        live = await list_graded_runs_by_tasks(
            session, principal, task_ids=requested, limit=limit, offset=offset
        )
        return {
            task_id: ([run_read(row, principal) for row in rows], more)
            for task_id, (rows, more) in live.items()
        }
    fetched = (
        await session.execute(_graded_page(viewer, requested, limit, offset))
    ).all()
    reads = {
        read.job_id: read
        for read in await _read(session, viewer, [row[1:] for row in fetched])
    }
    held: dict[UUID, list[RunRead]] = {task_id: [] for task_id in requested}
    for requested_id, job_id, *_ in fetched:
        if job_id in reads:
            held[requested_id].append(reads[job_id])
    return {
        task_id: (runs[:limit], len(runs) > limit) for task_id, runs in held.items()
    }
