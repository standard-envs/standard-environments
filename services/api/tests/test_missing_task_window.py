"""The missing-task page lists the same tasks in order with a complete round, an
incomplete one or none, and reads the round's trials once, not per dataset task."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
import sqlalchemy as sa
from benchmark_facet_plans_support import _plan_nodes
from dataset_reads_api_support import _member, _publication, _run, _score
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.services.dataset_leaderboard import DatasetLeaderboard, dataset_leaderboard
from ge_api.testing import drain_score_queue
from ge_core.ports.runner import RunStatus


async def _rounds(session: AsyncSession) -> SimpleNamespace:
    """A three-task dataset with a complete round 1 and a round 2 that covers only the
    middle task, and a one-task dataset nobody has run."""
    dataset = await _publication(session, name="gaps", seed="gaps", task_count=3)
    tasks = [
        await _member(session, dataset, ordinal=ordinal, seed="gaps")
        for ordinal in range(3)
    ]
    unrun = await _publication(session, name="unrun", seed="unrun", task_count=1)
    await _member(session, unrun, ordinal=0, seed="unrun")
    started_at = datetime(2026, 11, 18, tzinfo=UTC)
    for round_index, attempted in enumerate((tasks, tasks[1:2])):
        for task in attempted:
            job = await _run(session, task, status=RunStatus.SUCCEEDED)
            await _score(
                session,
                job,
                task,
                seed=f"gaps-{round_index}-{task.name}",
                config_version="1.0.0",
                finished_at=started_at + timedelta(minutes=round_index),
            )
    await drain_score_queue(session)
    return SimpleNamespace(dataset=dataset, tasks=tasks, unrun=unrun)


async def _board(
    session: AsyncSession, dataset: UUID, *, limit: int = 20, offset: int = 0
) -> DatasetLeaderboard:
    """A visitor's leaderboard, with the missing-task page at *limit* and *offset*."""
    return await dataset_leaderboard(
        session,
        None,
        dataset,
        limit=20,
        offset=0,
        incomplete_offset=0,
        missing_limit=limit,
        missing_offset=offset,
    )


@pytest.mark.parametrize(("limit", "offset", "listed"), [(20, 0, [0, 2]), (1, 1, [2])])
async def test_the_missing_page_lists_the_same_tasks_in_order(
    session, users, limit, offset, listed
) -> None:
    """The incomplete round lists the tasks it lacks by ordinal, the complete round
    ranks, and a dataset nobody has run has neither."""
    fixture = await _rounds(session)

    board = await _board(session, fixture.dataset, limit=limit, offset=offset)
    unrun = await _board(session, fixture.unrun)

    assert [row.round_number for row in board.rows] == [1]
    progress = board.nearest_incomplete_round
    assert progress is not None
    assert (
        progress.round_number,
        progress.covered_task_count,
        progress.missing_task_total,
    ) == (2, 1, 2)
    assert [
        (task.task_id, task.name, task.task_version) for task in progress.missing_tasks
    ] == [
        (fixture.tasks[ordinal].task_id, f"harbor/task-gaps-{ordinal}", 1)
        for ordinal in listed
    ]
    assert (unrun.rows, unrun.total, unrun.nearest_incomplete_round) == ([], 0, None)


async def test_the_rounds_trials_are_read_once_for_the_missing_page(
    session, users
) -> None:
    """No scan of the round's trials for the missing-task page runs more than once: a
    rescan per dataset task makes the read grow with tasks times trials."""
    fixture = await _rounds(session)
    connection = await session.connection()
    sent: list[tuple[str, Any]] = []

    def capture(_conn, _cursor, text, parameters, _context, _many) -> None:
        """Keep each statement with its parameters."""
        sent.append((text, parameters))

    sa.event.listen(connection.sync_connection, "before_cursor_execute", capture)
    try:
        await _board(session, fixture.dataset)
    finally:
        sa.event.remove(connection.sync_connection, "before_cursor_execute", capture)
    ((text, parameters),) = [pair for pair in sent if "missing_task_window" in pair[0]]
    explained = await connection.exec_driver_sql(
        "EXPLAIN (ANALYZE, FORMAT JSON) " + text, parameters
    )

    loops = [
        node["Actual Loops"]
        for node in _plan_nodes(explained.scalar_one()[0]["Plan"])
        if node.get("CTE Name") == "eligible_community_trials"
        and node.get("Alias") == "missing_eligible_trial"
    ]
    assert loops, text
    assert max(loops) <= 1, loops
