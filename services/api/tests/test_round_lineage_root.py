"""A round's lineage-root check: a regrade counts only while its root is in scope, and
the check reads the scope's trials once, not once per trial."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import sqlalchemy as sa
from benchmark_facet_plans_support import _plan_nodes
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
from ge_api.services.dataset_leaderboard import community_scope, eligible_round_trials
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


async def test_a_regrade_counts_only_while_its_lineage_root_is_in_scope(
    session, users
) -> None:
    """A plain run counts as its own root, and a regrade counts under a pinned root. A
    regrade of a run on an unpinned version stays out, though it ran the pinned one."""
    lineages = await _lineages(session)
    eligible = eligible_round_trials(community_scope(lineages.dataset))

    rows = await session.execute(
        sa.select(eligible.c.trial_id, eligible.c.root_trial_id)
    )

    assert set(rows.tuples()) == {
        (lineages.plain.trial_id, lineages.plain.trial_id),
        (lineages.regrade.trial_id, lineages.root.trial_id),
    }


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


async def test_the_scoped_trials_are_read_once_not_once_per_trial(
    session, users
) -> None:
    """No scan of `scoped_trials` runs more than once: a rescan per trial makes the
    rounds read grow with the square of the scope's trials."""
    lineages = await _lineages(session)
    task = await session.get(Task, lineages.plain.task_id)
    assert task is not None
    # Seed enough eligible runs and collect statistics so the planner weighs the
    # populated tables instead of nested-looping on zero-row/5-row stats.
    for index in range(40):
        job = await _run(session, task, status=RunStatus.SUCCEEDED)
        await _score(
            session,
            job,
            task,
            seed=f"scale-{index}",
            config_version=f"2.{index}.0",
        )
    await drain_score_queue(session)
    await session.execute(
        sa.text(
            "ANALYZE job_submissions, trials, trial_outcomes, "
            "tasks, canonical_dataset_tasks, canonical_dataset_publications"
        )
    )
    eligible = eligible_round_trials(community_scope(lineages.dataset))

    plan = await _analyzed(session, sa.select(eligible))

    loops = [
        node["Actual Loops"]
        for node in _plan_nodes(plan)
        if node.get("CTE Name") == "scoped_trials"
    ]
    # Review (2026-11-18, brittle on a small fixture): the CTE is estimated at 1 row at
    # any size, so this fixture plans as production does: a rescan shows as loops > 1.
    assert loops, plan
    assert max(loops) <= 1, (loops, plan)
