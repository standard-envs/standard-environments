"""REST reads of the stored run rows: the count a reader's filters match, and what no
row holds for everyone, read live (`list_runs`) until a build finished."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, NamedTuple
from uuid import UUID

import sqlalchemy as sa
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
from ge_api.schemas import ViewerReadsRead
from ge_api.services.benchmark_access import shared_job
from ge_api.services.run_list_rows import (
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
from ge_api.services.runs import list_runs, live_run_reads, retry_access
from ge_api.services.visibility import visible_to
from ge_core.ports.identity import Principal
from ge_core.ports.runner import RunStatus

logger = logging.getLogger(__name__)

#: The prefix of a part's key for a share only `shared_job`'s check can answer.
LIVE = "live:"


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
            *(f"{LIVE}{job_id}" for job_id in self.live),
        ]


async def _viewer(
    session: AsyncSession,
    principal: Principal | None,
    job_ids: Sequence[UUID] | None = None,
) -> Viewer:
    """The keys *principal* holds and the live-checked runs `shared_job` shares with
    them, among those *job_ids* and their parts name if given; a visitor has none."""
    keys = await viewer_run_keys(session, principal)
    if principal is None or principal.is_admin:
        return Viewer(principal, keys, [])
    where = [
        RunListRow.live_check,
        AUDIENCES["evidence"](),
        shared_job(principal, JobSubmission.job_id),
    ]
    if job_ids is not None:
        asked = uuid_array(job_ids)
        # A part is keyed by the run its share was checked for, which may be a source.
        named = sa.select(
            sa.cast(sa.func.substr(RunListPart.key, len(LIVE) + 1), sa.Uuid)
        ).where(RunListPart.job_id == sa.any_(asked), RunListPart.key.startswith(LIVE))
        where.append(
            sa.or_(RunListRow.job_id == sa.any_(asked), RunListRow.job_id.in_(named))
        )
    live = await session.scalars(
        sa.select(RunListRow.job_id)
        .join(JobSubmission, JobSubmission.job_id == RunListRow.job_id)
        .where(*where)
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
    # Review finding (the key prefixes are written in two services) shown invalid: a
    # writer-side change fails `test_every_filter_counts_as_rest_totals_it` for every
    # viewer, as changing a prefix here showed (2026-11-15); none matches silently.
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
    live total, with no page read, until a build finished."""
    viewer = await _viewer(session, principal)
    total = await _stored_count(session, viewer, filters)
    if total is not None:
        return total
    _rows, total = await list_runs(
        session, principal, **asdict(filters), limit=0, offset=0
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
                sa.exists().where(RunListAsk.job_id == source.c.job_id),
                _unlocked(source, viewer),
            ).where(source.c.job_id == sa.any_(uuid_array(job_ids)), _readable(viewer))
        )
    ).all()
    readable: list[UUID] = []
    changed: dict[UUID, dict[str, Any] | None] = {}
    shown: dict[UUID, Any] = {}
    for job_id, row, shape, asked, unlocked in fetched:
        if shape != SHAPE or asked:
            reason = "shape" if shape != SHAPE else "asked"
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
    if await _built(session):
        viewer = await _viewer(session, principal, job_ids)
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
