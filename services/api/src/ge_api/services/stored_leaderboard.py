"""A saved group's leaderboard page, read from the row its board refresh stored."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from uuid import UUID

import sqlalchemy as sa
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import uuid_array
from ge_api.db.tables import AnalyzeGroupStats, CustomBenchmark, RunGroup, Task
from ge_api.schemas import BenchmarkLeaderboardPage
from ge_api.services.leaderboard_groups import saved_groups, visible_run_scope
from ge_api.services.leaderboard_sort import SortKey, sort_rows
from ge_api.services.observability import authorize_trial_set
from ge_api.services.score_state import scores_state
from ge_api.services.visibility import visible_to
from ge_core.ports.identity import Principal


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
    default = AnalyzeGroupStats.document["group"]["default"].as_boolean()
    where = (
        AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id,
        AnalyzeGroupStats.group_id == group_id,
        AnalyzeGroupStats.page.is_not(None),
        AnalyzeGroupStats.partition_id == partition_id
        if partition_id
        else default.is_(True),
    )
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
    if not await viewer_reads_all(
        session, principal, benchmark, row.trial_ids, row.run_group_ids
    ):
        return None
    # A task the viewer cannot read is aliased in the live page, so it answers.
    hidden = await session.scalar(
        sa.select(
            sa.exists().where(
                Task.task_id == sa.any_(uuid_array(row.task_ids)),
                ~visible_to(principal),
            )
        )
    )
    if hidden:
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
