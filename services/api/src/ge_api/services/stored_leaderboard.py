"""A saved group's leaderboard page, stored by its board refresh, read from the row."""

from __future__ import annotations

import hashlib
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid5

import sqlalchemy as sa
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import uuid_array
from ge_api.db.tables import AnalyzeGroupStats, CustomBenchmark, RunGroup, Task
from ge_api.schemas import (
    BenchmarkLeaderboardPage,
    BenchmarkLeaderboardRow,
    LeaderboardComparisonGroup,
    LeaderboardGroupsSummary,
)
from ge_api.services.leaderboard_groups import saved_groups, visible_run_scope
from ge_api.services.leaderboard_sort import COLUMNS, SortKey, sort_rows
from ge_api.services.observability import authorize_trial_set
from ge_api.services.score_state import scores_state
from ge_api.services.visibility import visible_to
from ge_core.ports.identity import Principal

#: Namespaces the ids of stored pages, so a page id is reproducible from its coverage.
PAGE_NAMESPACE = UUID("6f0b5a3e-21c4-4f0e-9d2a-5b1c7e8a4d30")


def page_id_for(
    benchmark_id: UUID,
    group_id: UUID,
    partition_id: str,
    trials: Iterable[UUID],
    runs: Iterable[UUID],
    tasks: Iterable[UUID],
) -> UUID:
    """The id of a stored page, derived from the partition and the trials, runs and
    tasks it covers: a refresh that changes any of them changes the id, so a viewer's
    allow list for the old id matches nothing and the new coverage is checked afresh."""
    digest = hashlib.sha256()
    for ids in (trials, runs, tasks):
        digest.update(b"|" + b",".join(sorted(str(i).encode() for i in ids)))
    return uuid5(
        PAGE_NAMESPACE, f"{benchmark_id}/{group_id}/{partition_id}/{digest.hexdigest()}"
    )


def page_orders(items: Sequence[BenchmarkLeaderboardRow]) -> dict[str, list[int]]:
    """Each single-column order of the page as row indexes, built by `sort_rows`, which
    stays the one place that knows how text, numbers, absent values and ties order. A
    `pass@<k>` column exists for each k some row estimated."""
    columns = [
        *COLUMNS,
        *(f"pass@{k}" for k in sorted({k for row in items for k in row.pass_at_k})),
    ]
    position = {id(row): index for index, row in enumerate(items)}
    return {
        f"{column}:{direction}": [
            position[id(row)] for row in sort_rows(list(items), [(column, descending)])
        ]
        for column in columns
        for direction, descending in (("asc", False), ("desc", True))
    }


async def viewer_reads_all(
    session: AsyncSession,
    principal: Principal,
    benchmark: CustomBenchmark,
    trial_ids: Collection[UUID],
    run_ids: Collection[UUID],
) -> bool:
    """Whether the viewer can read every trial (the trial-set rule) and see every run
    (the leaderboard's run rule: one private job makes a run owner-only)."""
    try:
        await authorize_trial_set(session, principal, frozenset(trial_ids))
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
        return False
    visible = set(
        await session.scalars(
            sa.select(RunGroup.group_id).where(
                *visible_run_scope(benchmark, principal),
                RunGroup.group_id == sa.any_(uuid_array(list(run_ids))),
            )
        )
    )
    return set(run_ids) <= visible


@dataclass(frozen=True)
class StoredCoverage:
    """What a stored page covers, which is all a viewer's right to it depends on."""

    trial_ids: Sequence[UUID]
    run_group_ids: Sequence[UUID]
    task_ids: Sequence[UUID]


async def viewer_may_read_stored_page(
    session: AsyncSession,
    principal: Principal,
    benchmark: CustomBenchmark,
    coverage: StoredCoverage,
) -> bool:
    """Whether the viewer sees everything the page covers: every trial and run
    (`viewer_reads_all`) and every task, since a task the viewer cannot read is aliased
    in the live page. The REST reader and the permission endpoint both ask this."""
    if not await viewer_reads_all(
        session, principal, benchmark, coverage.trial_ids, coverage.run_group_ids
    ):
        return False
    hidden = await session.scalar(
        sa.select(
            sa.exists().where(
                Task.task_id == sa.any_(uuid_array(list(coverage.task_ids))),
                ~visible_to(principal),
            )
        )
    )
    return not hidden


def _selected(
    benchmark: CustomBenchmark, group_id: UUID | None, partition_id: str | None
) -> tuple[sa.ColumnElement[bool], ...]:
    """The row a read names: the group (the first saved one when none) and partition
    (the group's default when none)."""
    return (
        AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id,
        AnalyzeGroupStats.group_id == group_id
        if group_id is not None
        else AnalyzeGroupStats.group_position == 0,
        AnalyzeGroupStats.partition_id == partition_id
        if partition_id
        else AnalyzeGroupStats.is_default.is_(True),
        AnalyzeGroupStats.page.is_not(None),
        AnalyzeGroupStats.page_id.is_not(None),
    )


async def stored_leaderboard_page(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    principal: Principal,
    *,
    revision: str | None,
    group_id: UUID | None,
    partition_id: str | None,
    sort: Sequence[SortKey],
    offset: int,
    limit: int,
) -> BenchmarkLeaderboardPage | None:
    """The page the group's last board refresh stored, sorted and cut for this read;
    None when the live computation must answer: a named revision, a group or partition
    with no stored page, or a viewer who cannot see everything the page covers."""
    if revision is not None or group_id is None:
        return None
    if group_id not in {g.group_id for g in saved_groups(benchmark)}:
        return None
    where = _selected(benchmark, group_id, partition_id)
    # The flags come first, so a refresh that commits between the two reads shows as
    # updating beside a newer page, never as current beside an older one.
    flagged = await session.scalar(sa.select(AnalyzeGroupStats.task_ids).where(*where))
    if flagged is None:
        return None
    updating, stale = await scores_state(session, flagged)
    row = (
        await session.execute(
            sa.select(
                AnalyzeGroupStats.page,
                AnalyzeGroupStats.trial_ids,
                AnalyzeGroupStats.run_group_ids,
                AnalyzeGroupStats.task_ids,
                AnalyzeGroupStats.computed_at,
            ).where(*where)
        )
    ).first()
    if row is None or row.task_ids is None:
        return None
    if not await viewer_may_read_stored_page(
        session,
        principal,
        benchmark,
        StoredCoverage(row.trial_ids, row.run_group_ids, row.task_ids),
    ):
        return None
    try:
        page = BenchmarkLeaderboardPage.model_validate(row.page)
    except ValidationError:
        # A page stored before a schema change reads live until its next refresh.
        return None
    return page.model_copy(
        update={
            "items": sort_rows(page.items, sort)[offset : offset + limit],
            "limit": limit,
            "offset": offset,
            "scores_updating": updating,
            "scores_stale": stale,
            "computed_at": row.computed_at,
        }
    )


async def stored_groups_summary(
    session: AsyncSession, benchmark: CustomBenchmark, principal: Principal
) -> LeaderboardGroupsSummary | None:
    """The groups summary from the entries the board refresh stored, as the owner sees
    them; None when the live read must answer: a saved group with no stored page, or one
    whose page the viewer cannot see everything of (the live read then marks it
    unavailable or aliases its tasks)."""
    groups = saved_groups(benchmark)
    rows = (
        await session.execute(
            sa.select(
                AnalyzeGroupStats.group_id,
                AnalyzeGroupStats.group_summary,
                AnalyzeGroupStats.trial_ids,
                AnalyzeGroupStats.run_group_ids,
                AnalyzeGroupStats.task_ids,
            ).where(
                AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id,
                AnalyzeGroupStats.is_default.is_(True),
                AnalyzeGroupStats.page_id.is_not(None),
                AnalyzeGroupStats.group_summary.is_not(None),
            )
        )
    ).all()
    stored = {row.group_id: row for row in rows}
    entries: list[LeaderboardComparisonGroup] = []
    for group in groups:
        row = stored.get(group.group_id)
        if row is None or row.task_ids is None:
            return None
        if not await viewer_may_read_stored_page(
            session,
            principal,
            benchmark,
            StoredCoverage(row.trial_ids, row.run_group_ids, row.task_ids),
        ):
            return None
        entries.append(LeaderboardComparisonGroup.model_validate(row.group_summary))
    return LeaderboardGroupsSummary(
        archived=benchmark.archived_at is not None, groups=entries
    )


@dataclass(frozen=True)
class PageRequest:
    """One stored page a viewer asks to read: a benchmark, and a group and partition
    (the first group and its default partition when none)."""

    benchmark_id: UUID
    group_id: UUID | None
    partition_id: str | None


async def allowed_page_ids(
    session: AsyncSession,
    principal: Principal,
    benchmark: CustomBenchmark,
    request: PageRequest,
) -> list[UUID]:
    """The ids of the stored page a request names when the viewer may read it, else
    none. Nothing is written: the answer lives until the viewer is asked again."""
    row = (
        await session.execute(
            sa.select(
                AnalyzeGroupStats.page_id,
                AnalyzeGroupStats.trial_ids,
                AnalyzeGroupStats.run_group_ids,
                AnalyzeGroupStats.task_ids,
            ).where(*_selected(benchmark, request.group_id, request.partition_id))
        )
    ).first()
    if row is None or row.task_ids is None or row.page_id is None:
        return []
    allowed = await viewer_may_read_stored_page(
        session,
        principal,
        benchmark,
        StoredCoverage(row.trial_ids, row.run_group_ids, row.task_ids),
    )
    return [row.page_id] if allowed else []


def group_entry(summary: LeaderboardGroupsSummary, group_id: UUID) -> dict[str, Any]:
    """One group's entry of the summary as JSON, for the row that stores it."""
    entry = next(g for g in summary.groups if g.group_id == group_id)
    return entry.model_dump(mode="json")
