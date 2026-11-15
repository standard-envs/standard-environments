"""REST reads of the stored run rows: how many runs a reader's filters match, counted
from the rows once a build finished and by `list_runs` until then."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import NamedTuple
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    JobSubmission,
    RunListKey,
    RunListRow,
    RunListState,
    Task,
)
from ge_api.services.benchmark_access import shared_job
from ge_api.services.run_list_rows import SHAPE, stored_text_search
from ge_api.services.run_visibility import AUDIENCES, viewer_run_keys
from ge_api.services.runs import list_runs
from ge_api.services.visibility import visible_to
from ge_core.ports.identity import Principal
from ge_core.ports.runner import RunStatus

logger = logging.getLogger(__name__)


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
    """A reader of stored runs: who, the keys its rows unlock by, and the runs it shares
    only through `shared_job`'s per-reader check (`run_live_checks`)."""

    principal: Principal | None
    keys: list[str]
    live: list[UUID]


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
        RunListKey.key == sa.any_(sa.literal(list(keys), sa.ARRAY(sa.Text))),
    )


def _conditions(viewer: Viewer, filters: RunFilters) -> list[sa.ColumnElement[bool]]:
    """`list_runs`' visibility and filters over the stored columns and keys."""
    held = _has_key(viewer.keys)
    where = [
        sa.or_(
            held,
            RunListRow.job_id == sa.any_(sa.literal(viewer.live, sa.ARRAY(sa.Uuid))),
        )
        if viewer.live
        else held
    ]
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
