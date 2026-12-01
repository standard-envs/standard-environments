"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import sqlalchemy as sa
from dataset_reads_api_support import (
    CURATOR,
    _digest,
    _member,
    _publication,
    _run,
    _score,
)
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Task, Trial
from ge_api.testing import drain_score_queue
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.runner import RunStatus


async def _graded(
    session: AsyncSession, task: Task, *, seed: str, regrades: Trial | None = None
) -> Trial:
    """One graded harbor run of *task*; with *regrades*, a regrade of that trial, set up
    as `retry_grading_job` does, on *task* even if the trial ran another version."""
    job = await _run(session, task, status=RunStatus.SUCCEEDED)
    if regrades is not None:
        job.retry_of_trial_id = regrades.trial_id
        job.source_agent_job_id = regrades.job_id
    return await _score(session, job, task, seed=seed, config_version="1.0.0")


async def _lineages(session: AsyncSession) -> SimpleNamespace:
    """A three-task dataset pinning version 1: a plain run, a regrade whose root ran the
    pinned version, and a regrade whose root ran a newer, unpinned version."""
    dataset = await _publication(session, name="lineage", seed="lineage", task_count=3)
    plain_task, regraded_task, moved_task = [
        await _member(session, dataset, ordinal=ordinal, seed="lineage")
        for ordinal in range(3)
    ]
    # Built as `_fork` builds a Task; version 2 keeps (org, name, version) unique.
    newer = Task(
        org=moved_task.org,
        name=moved_task.name,
        version=2,
        digest=_digest("lineage-newer"),
        archive_digest=_digest("lineage-newer-archive"),
        contributor_id=CURATOR,
        title=moved_task.title,
        domain=moved_task.domain,
        state=ReviewState.DRAFT,
        provenance=moved_task.provenance,
    )
    newer.visibility = TaskVisibility.BENCHMARK
    session.add(newer)
    await session.flush()
    plain = await _graded(session, plain_task, seed="plain")
    root = await _graded(session, regraded_task, seed="root")
    regrade = await _graded(session, regraded_task, seed="regrade", regrades=root)
    unpinned_root = await _graded(session, newer, seed="unpinned-root")
    await _graded(session, moved_task, seed="stray", regrades=unpinned_root)
    await drain_score_queue(session)
    return SimpleNamespace(dataset=dataset, plain=plain, root=root, regrade=regrade)


async def _analyzed(session: AsyncSession, statement: sa.Select[Any]) -> dict[str, Any]:
    """The executed plan of *statement* as the app's driver sends it."""
    connection = await session.connection()
    sent: list[tuple[str, Any]] = []

    def capture(_conn, _cursor, text, parameters, _context, _many) -> None:
        """Keep each statement with its parameters."""
        sent.append((text, parameters))

    sa.event.listen(connection.sync_connection, "before_cursor_execute", capture)
    try:
        await session.execute(statement)
    finally:
        sa.event.remove(connection.sync_connection, "before_cursor_execute", capture)
    ((text, parameters),) = [pair for pair in sent if "scoped_trials" in pair[0]]
    explained = await connection.exec_driver_sql(
        "EXPLAIN (ANALYZE, FORMAT JSON) " + text, parameters
    )
    return explained.scalar_one()[0]["Plan"]
