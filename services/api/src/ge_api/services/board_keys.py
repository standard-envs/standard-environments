"""Each Analyze board's stored keys: an account reads a board's parts through Zero when
`users.permissions` holds one, the rule `zero_readable_boards` answers per viewer."""

from __future__ import annotations

from collections.abc import Collection
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import in_arrays, text_array, uuid_array
from ge_api.db.tables import (
    AnalyzeBoardKey,
    AnalyzeBoardPart,
    AnalyzeDatasetJudgeStats,
    AnalyzeDatasetModelStats,
    AnalyzeDatasetStats,
    AnalyzeGroupStats,
    AnalyzeJudgeStats,
    AnalyzeModelStats,
    CustomBenchmark,
    LeaderboardGroup,
    LeaderboardModelSettings,
    Trial,
    User,
)
from ge_api.services.analyze_stats import zero_readable_boards
from ge_api.services.public_benchmarks import STRANGER
from ge_api.services.run_visibility import EVIDENCE_KEY
from ge_api.services.task_keys import SIGNED_IN_KEY
from ge_core.ports.identity import Principal, Role

#: An operator with no runs of its own: a board it reads, every operator reads.
OPERATOR = Principal(user_id="board-keys", role=Role.ADMIN)
#: A custom benchmark's stored board tables, then a public dataset's.
_BENCHMARK = (AnalyzeGroupStats, AnalyzeJudgeStats, AnalyzeModelStats)
_DATASET = (AnalyzeDatasetStats, AnalyzeDatasetJudgeStats, AnalyzeDatasetModelStats)


def _accounts(ids: list[UUID]) -> sa.Select[tuple[UUID, str, Role]]:
    """Each board of *ids* with the account it can be calculated for and its role: its
    benchmark's owner, or its dataset group's or model setup's creator."""
    board_ids = sa.any_(uuid_array(ids))
    owners = [
        sa.select(table.board_id, CustomBenchmark.owner_id.label("user_id"))
        .join(CustomBenchmark, CustomBenchmark.benchmark_id == table.benchmark_id)
        .where(table.board_id == board_ids)
        for table in _BENCHMARK
    ]
    group = sa.and_(
        LeaderboardGroup.dataset_id == AnalyzeDatasetStats.dataset_id,
        LeaderboardGroup.group_id == AnalyzeDatasetStats.group_id,
    )
    setup = LeaderboardModelSettings.id == AnalyzeDatasetModelStats.settings_id
    paired = sa.union(
        *owners,
        sa.select(AnalyzeDatasetStats.board_id, LeaderboardGroup.created_by)
        .join(LeaderboardGroup, group)
        .where(AnalyzeDatasetStats.board_id == board_ids),
        sa.select(
            AnalyzeDatasetModelStats.board_id, LeaderboardModelSettings.created_by
        )
        .join(LeaderboardModelSettings, setup)
        .where(AnalyzeDatasetModelStats.board_id == board_ids),
    ).subquery("paired")
    return sa.select(paired.c.board_id, User.user_id, User.role).join(
        User, User.user_id == paired.c.user_id
    )


async def board_keys(
    session: AsyncSession, board_ids: Collection[UUID]
) -> set[tuple[UUID, str]]:
    """Each key a board of *board_ids* carries: the audience key of each stand-in the
    rule serves it to, and its own account's key when the rule serves that account."""
    ids = list(board_ids)
    # A stand-in holds no run, so what the rule serves it, it serves every account
    # holding that key; no other account's own runs widen a board here (REST's do).
    readers: list[tuple[Principal, str, list[UUID]]] = [
        (STRANGER, SIGNED_IN_KEY, ids),
        (OPERATOR, EVIDENCE_KEY, ids),
    ]
    own: dict[tuple[str, Role], list[UUID]] = {}
    for board_id, user_id, role in await session.execute(_accounts(ids)):
        own.setdefault((user_id, role), []).append(board_id)
    readers += [
        (Principal(user_id=user_id, role=role), f"user:{user_id}", boards)
        for (user_id, role), boards in own.items()
    ]
    return {
        (board_id, key)
        for principal, key, boards in readers
        for board_id in await zero_readable_boards(session, principal, boards)
    }


async def store_board_keys(
    session: AsyncSession, board_ids: Collection[UUID] | None = None
) -> None:
    """Make the stored keys of *board_ids*, every stored board's when None, the rule's,
    writing only the rows that differ, so Zero sees no write for a key that stays."""
    paired = (AnalyzeBoardKey.board_id, AnalyzeBoardKey.key)
    if board_ids is None:
        every = sa.union(
            sa.select(AnalyzeBoardPart.board_id), sa.select(AnalyzeBoardKey.board_id)
        )
        board_ids = set(await session.scalars(every))
    if not board_ids:
        return
    named = AnalyzeBoardKey.board_id == sa.any_(uuid_array(list(board_ids)))
    # Read before the rule is asked: a key another pass drops meanwhile is then one
    # this pass held and so never writes back.
    held = {
        (board_id, key)
        for board_id, key in await session.execute(sa.select(*paired).where(named))
    }
    want = await board_keys(session, board_ids)
    if gone := sorted(held - want):
        dropped = in_arrays(
            paired,
            uuid_array(board_id for board_id, _ in gone),
            text_array(key for _, key in gone),
        )
        await session.execute(sa.delete(AnalyzeBoardKey).where(dropped))
    if missing := sorted(want - held):
        await session.execute(
            insert(AnalyzeBoardKey).on_conflict_do_nothing(),
            [{"board_id": board_id, "key": key} for board_id, key in missing],
        )


async def store_covering_board_keys(
    session: AsyncSession, trial_ids: Collection[UUID]
) -> None:
    """Ask the rule again for each stored board covering one of *trial_ids*, which a
    pass names when a trial's keys changed and so may its board's readers."""
    if not trial_ids:
        return
    moved = uuid_array(list(trial_ids))
    covering = sa.union(
        *(
            sa.select(table.board_id).where(table.trial_ids.overlap(moved))
            for table in (*_BENCHMARK, *_DATASET)
        )
    )
    await store_board_keys(session, set(await session.scalars(covering)))


async def drop_benchmark_board_keys(session: AsyncSession, benchmark_id: UUID) -> None:
    """Drop the keys of each stored board of a custom benchmark whose deletion starts:
    the rule serves none of them, and the caller's flag may not be flushed yet."""
    boards = sa.union(
        *(
            sa.select(table.board_id).where(table.benchmark_id == benchmark_id)
            for table in _BENCHMARK
        )
    )
    await session.execute(
        sa.delete(AnalyzeBoardKey).where(AnalyzeBoardKey.board_id.in_(boards))
    )


async def store_job_board_keys(
    session: AsyncSession, job_ids: Collection[UUID]
) -> None:
    """Ask the rule again for each stored board covering a trial of *job_ids*."""
    trials = sa.select(Trial.trial_id).where(
        Trial.job_id == sa.any_(uuid_array(list(job_ids)))
    )
    await store_covering_board_keys(session, set(await session.scalars(trials)))
