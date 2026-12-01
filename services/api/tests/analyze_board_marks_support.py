"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from collections.abc import Iterator
from contextlib import contextmanager
from uuid import uuid4

import sqlalchemy as sa
from analyze_board_support import _boards, _scored
from custom_benchmark_rounds_api_support import OWNER
from sqlalchemy import event

from ge_api.db.tables import (
    AnalyzeBoardPart,
    AnalyzeGroupStats,
    JobSubmission,
)
from ge_api.services import analyze_parts, analyze_stats
from ge_api.testing import drain_score_queue


@contextmanager
def _statements(session) -> Iterator[list[str]]:
    """Every statement sent on *session*'s connection while the block runs."""
    seen: list[str] = []

    def record(_conn, _cursor, statement, *_rest) -> None:  # noqa: ANN001
        """Keep the statement's text."""
        seen.append(statement)

    target = session.bind.sync_connection
    event.listen(target, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        event.remove(target, "before_cursor_execute", record)


async def _stamp(session, board_id):
    """A board row's stored `computed_at`, read past the identity map."""
    return await session.scalar(
        sa.select(AnalyzeGroupStats.computed_at)
        .where(AnalyzeGroupStats.board_id == board_id)
        .execution_options(populate_existing=True)
    )


async def _row_versions(session, board_id) -> set:
    """Each stored row of a board by its row version, which a write replaces; a guarded
    upsert that finds nothing changed is sent and leaves it."""
    versions: set = set()
    for table in (
        "analyze_board_parts",
        "analyze_board_configs",
        "analyze_board_trials",
        "analyze_board_cells",
    ):
        rows = await session.execute(
            sa.text(f"SELECT xmin::text, ctid::text FROM {table} WHERE board_id = :id"),
            {"id": board_id},
        )
        versions |= {(table, *row) for row in rows}
    return versions


async def _board(session):
    """A scored benchmark's one stored board row and its assembled document."""
    benchmark, _, _ = await _scored(session)
    await drain_score_queue(session)
    [stored] = await _boards(session, benchmark)
    return benchmark, stored


async def _mark(session, board) -> tuple[str, str]:
    """A board's mark as (digest, why)."""
    return (await analyze_parts.marks_of(session, [board]))[board]


async def _stored_mark(session, board):
    """A board's mark row as (published value, unpublished changes)."""
    return (
        await session.execute(
            sa.select(AnalyzeBoardPart.content, AnalyzeBoardPart.changes).where(
                AnalyzeBoardPart.board_id == board,
                AnalyzeBoardPart.part == analyze_parts.MARK,
            )
        )
    ).one()


def _count_group_builds(monkeypatch) -> list[int]:
    """A counter of `_refresh_group` calls, which only a rebuild makes."""
    calls: list[int] = []
    real = analyze_stats._refresh_group

    async def counted(*args, **kwargs):
        """Count, then build."""
        calls.append(1)
        return await real(*args, **kwargs)

    monkeypatch.setattr(analyze_stats, "_refresh_group", counted)
    return calls


async def _held_analyze_locks(session) -> set[int]:
    """The advisory lock keys this test's transaction holds, as `hashtext` made them."""
    rows = await session.execute(
        sa.text(
            "SELECT classid::bigint, objid::bigint FROM pg_locks"
            " WHERE locktype = 'advisory' AND pid = pg_backend_pid()"
        )
    )
    return {
        int.from_bytes(
            ((high << 32) | low).to_bytes(8, "big", signed=False), "big", signed=True
        )
        for high, low in rows
    }


async def _trialless_job(session, task, status):
    """A harbor job of the task's family with no trial, as a cancelled launch leaves."""
    job = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        submitted_by=OWNER,
        task_id=task.task_id,
        status=status,
        harbor_job_config={},
        estimated_usd=None,
    )
    session.add(job)
    await session.flush()
    return job


async def _marked(session, benchmark) -> dict:
    """The marks on the benchmark's stored boards, by board id."""
    boards = await _boards(session, benchmark)
    return await analyze_parts.marks_of(session, [b.board_id for b in boards])


def _starter_down_for(tried: list[tuple], failures: int):
    """A starter that records each call and fails the first *failures* of them, as an
    unreachable Temporal does."""

    async def start(kind, owner, run_finished):
        """Record the start; fail while Temporal is still down."""
        tried.append((kind, owner, run_finished))
        if len(tried) <= failures:
            raise RuntimeError("temporal is down")

    return start


async def _flag(session, board_id):
    """The stored `scores_updating` of a board row, read past the identity map."""
    return await session.scalar(
        sa.select(AnalyzeGroupStats.scores_updating)
        .where(AnalyzeGroupStats.board_id == board_id)
        .execution_options(populate_existing=True)
    )
