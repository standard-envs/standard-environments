"""The shared-job check reads from the job outward and grants exactly what walking
down from every shared run granted."""

import json
import re
from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
import sqlalchemy as sa
from custom_benchmark_rounds_api_support import (
    OWNER,
    STRANGER,
    _benchmark,
    _group,
    _trial,
)
from group_void_rerun_support import _replace_slot, _slots
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import aliased

from ge_api.db.tables import (
    CustomBenchmark,
    CustomBenchmarkTask,
    JobSubmission,
    RunGroup,
    RunGroupAttemptExecution,
    RunGroupJob,
    Task,
    TaskShare,
    Trial,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.services import run_list_rows as stored
from ge_api.services.benchmark_access import shared_group, shared_job
from ge_api.services.run_list_reads import read_runs
from ge_api.services.runs import RunFilters
from ge_api.services.task_access import visible_to
from ge_api.testing import statement_log, worker_sessions
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role

READER = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)


def _walk_down(principal: Principal, job_id):
    """The check as it stood before 2026-11-13: every shared run's jobs, then each
    retry and regrade under them, kept as the answer the new form must give."""
    initial = sa.union(
        sa.select(RunGroupJob.job_id, JobSubmission.task_id)
        .select_from(RunGroupJob)
        .join(JobSubmission, JobSubmission.job_id == RunGroupJob.job_id)
        .join(RunGroup, RunGroup.group_id == RunGroupJob.group_id)
        .where(shared_group(principal)),
        sa.select(RunGroupAttemptExecution.job_id, JobSubmission.task_id)
        .select_from(RunGroupAttemptExecution)
        .join(JobSubmission, JobSubmission.job_id == RunGroupAttemptExecution.job_id)
        .join(RunGroup, RunGroup.group_id == RunGroupAttemptExecution.group_id)
        .where(shared_group(principal)),
    ).subquery()
    lineage = sa.select(initial.c.job_id, initial.c.task_id).cte(recursive=True)
    child, source_trial = aliased(JobSubmission), aliased(Trial)
    readable_task = (
        sa.select(1)
        .where(Task.task_id == child.task_id, visible_to(principal))
        .correlate(child)
        .exists()
    )
    lineage = lineage.union(
        sa.select(child.job_id, child.task_id)
        .select_from(lineage)
        .outerjoin(source_trial, source_trial.job_id == lineage.c.job_id)
        .join(
            child,
            sa.or_(
                child.retry_of_job_id == lineage.c.job_id,
                child.source_agent_job_id == lineage.c.job_id,
                child.retry_of_trial_id == source_trial.trial_id,
            ),
        )
        .where(
            sa.or_(
                child.task_id.is_not_distinct_from(lineage.c.task_id),
                sa.and_(
                    lineage.c.task_id.is_(None),
                    child.retry_of_trial_id == source_trial.trial_id,
                    child.task_id == source_trial.task_id,
                ),
                readable_task,
            )
        )
    )
    return job_id.in_(sa.select(lineage.c.job_id))


async def _lineage(session) -> tuple[dict[str, JobSubmission], CustomBenchmark, Task]:
    """One shared run with each kind of descendant beside runs it must not lend, then
    the shared benchmark and the changed version's task."""
    benchmark, tasks = await _benchmark(session, 2)
    _, successors = await _benchmark(session, 1)
    foreign_benchmark, foreign_tasks = await _benchmark(session, 1)
    old, other, successor = tasks[0], tasks[1], successors[0]
    for task in (old, other, successor, foreign_tasks[0]):
        task.visibility = TaskVisibility.PRIVATE
    successor.org, successor.name, successor.version = old.org, old.name, 2
    old.superseded_by_task_id = successor.task_id
    group = await _group(session, benchmark, tasks)
    jobs: dict[str, JobSubmission] = {}
    jobs["launched"], graded = await _trial(session, group, old)
    slot = (await _slots(session, group, old, jobs["launched"], 1))[0]
    jobs["replacement"], _ = await _replace_slot(session, group, old, slot, reward=0.5)
    jobs["retry"], _ = await _trial(
        session, group, old, retry_of=jobs["launched"], member=False
    )
    jobs["retry of retry"], _ = await _trial(
        session, group, old, retry_of=jobs["retry"], member=False
    )
    jobs["regrade"], _ = await _trial(session, group, old, member=False)
    jobs["regrade"].retry_of_trial_id = graded.trial_id
    jobs["regrade"].source_agent_job_id = jobs["launched"].job_id
    jobs["changed version"], _ = await _trial(
        session, group, successor, retry_of=jobs["retry of retry"], member=False
    )
    jobs["under changed version"], _ = await _trial(
        session, group, successor, retry_of=jobs["changed version"], member=False
    )
    jobs["legacy parent"], legacy_trial = await _trial(session, group, other)
    jobs["legacy parent"].task_id = None
    jobs["legacy exact trial"], _ = await _trial(session, group, other, member=False)
    jobs["legacy exact trial"].retry_of_trial_id = legacy_trial.trial_id
    jobs["legacy other task"], _ = await _trial(session, group, old, member=False)
    jobs["legacy other task"].retry_of_trial_id = legacy_trial.trial_id
    private = await _group(session, benchmark, tasks)
    private.owner_only = True
    jobs["owner-only run"], _ = await _trial(session, private, old)
    foreign = await _group(session, foreign_benchmark, foreign_tasks)
    jobs["unshared run"], _ = await _trial(session, foreign, foreign_tasks[0])
    jobs["retry in unshared run"], _ = await _trial(
        session, foreign, foreign_tasks[0], retry_of=jobs["unshared run"], member=False
    )
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id,
            user_id=STRANGER,
            granted_by=OWNER,
            can_edit=False,
        )
    )
    # Without member rows a task is readable only through its own grant, as when the
    # benchmark has moved on to a newer version.
    await session.execute(
        sa.delete(CustomBenchmarkTask).where(
            CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id
        )
    )
    await session.flush()
    return jobs, benchmark, successor


LENT = {
    "launched",
    "replacement",
    "retry",
    "retry of retry",
    "regrade",
    "legacy parent",
    "legacy exact trial",
}


async def _granted(
    session, jobs, form, reader: Principal = READER
) -> tuple[set[str], set[str]]:
    """The fixture's jobs *form* grants *reader*, asked by job row and by trial row."""
    names = {job.job_id: name for name, job in jobs.items()}
    by_job = await session.scalars(
        sa.select(JobSubmission.job_id).where(form(reader, JobSubmission.job_id))
    )
    by_trial = await session.scalars(
        sa.select(Trial.job_id).where(form(reader, Trial.job_id))
    )
    return (
        {names[job_id] for job_id in by_job if job_id in names},
        {names[job_id] for job_id in by_trial if job_id in names},
    )


GRANTS = ["view", "withdrawn", "successor readable", "published", "owner"]


@pytest.mark.parametrize("grant", GRANTS)
async def test_reading_from_the_job_grants_what_walking_down_granted(
    session, users, grant
):
    """Both forms name the same jobs, by job and by trial, in each grant state."""
    jobs, benchmark, successor = await _lineage(session)
    expected, reader = set(LENT), READER
    share = sa.delete(CustomBenchmarkShare).where(
        CustomBenchmarkShare.benchmark_id == benchmark.benchmark_id
    )
    if grant == "withdrawn":
        await session.execute(share)
        expected = set()
    if grant == "published":
        await session.execute(share)
        benchmark.visibility = "public"
        benchmark.published_at = datetime.now(UTC)
    if grant == "owner":
        # The owner reads every task, so each parent link holds, and owns both
        # benchmarks.
        reader = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
        expected = set(jobs) - {"owner-only run"}
    if grant == "successor readable":
        successor.visibility = TaskVisibility.SHARED
        session.add(
            TaskShare(
                task_id=successor.task_id,
                user_id=STRANGER,
                granted_by=OWNER,
                can_edit=False,
            )
        )
        expected |= {"changed version", "under changed version"}
    await session.flush()
    assert await _granted(session, jobs, _walk_down, reader) == (expected, expected)
    assert await _granted(session, jobs, shared_job, reader) == (expected, expected)


def _recursed(node: dict) -> float:
    """Rows every recursive walk in an executed plan produced."""
    # Postgres reports rows as a per-loop average, so the product is rounded.
    own = (
        round(node["Actual Rows"] * node["Actual Loops"])
        if node["Node Type"] == "Recursive Union"
        else 0
    )
    return own + sum(_recursed(child) for child in node.get("Plans", ()))


async def _walked(session, statement) -> float:
    """Rows the recursive walks produced while *statement* ran."""
    compiled = statement.compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )
    plan = await session.scalar(sa.text(f"EXPLAIN (ANALYZE, FORMAT JSON) {compiled}"))
    plan = json.loads(plan) if isinstance(plan, str) else plan
    return _recursed(plan[0]["Plan"])


async def test_one_job_is_checked_without_walking_every_shared_run(session, users):
    """A check of one job walks its own three-job lineage, and a check of every job
    walks only from the eight that name a parent, however many jobs the runs hold."""
    jobs, _, _ = await _lineage(session)
    group = await session.scalar(
        sa.select(RunGroup)
        .join(RunGroupJob, RunGroupJob.group_id == RunGroup.group_id)
        .where(RunGroupJob.job_id == jobs["launched"].job_id)
    )
    task = await session.get(Task, jobs["retry"].task_id)
    for _ in range(40):
        await _trial(session, group, task)
    await session.flush()
    # Match production's populated-table planner statistics even when prior
    # suite activity leaves tables empty-analyzed.
    await session.execute(
        sa.text(
            "ANALYZE job_submissions, trials, run_groups, run_group_jobs, "
            "run_group_attempt_executions, tasks, task_shares, "
            "custom_benchmarks, custom_benchmark_shares"
        )
    )
    readable = shared_job(READER, JobSubmission.job_id)
    count = sa.select(sa.func.count()).select_from(JobSubmission)
    one = count.where(JobSubmission.job_id == jobs["retry of retry"].job_id, readable)
    assert await session.scalar(one) == 1
    assert 0 < await _walked(session, one) <= 3
    assert await session.scalar(count.where(readable)) == len(LENT) + 40
    # Each walk's rows: retry 2, its retry 3, regrade 2, the changed version 1, the
    # job under it 2, the legacy pair 2 and 1, the unshared run's retry 2.
    assert 0 < await _walked(session, count.where(readable)) <= 15


def _execution_lookups(statement: str) -> Iterator[str]:
    """Each subquery of *statement* that looks a job up among slot executions."""
    opening = r"\(SELECT 1\s+FROM run_group_attempt_executions\b"
    for match in re.finditer(opening, statement):
        depth = 0
        for end in range(match.start(), len(statement)):
            depth += {"(": 1, ")": -1}.get(statement[end], 0)
            if not depth:
                yield statement[match.start() : end + 1]
                break


async def test_a_list_read_looks_up_slot_executions_without_reading_tasks(
    session, users
):
    """The walk carries the version rule, so no execution lookup in a reader's run
    list repeats the task visibility rule."""
    await _lineage(session)
    await stored.record_built_shape(session)
    await session.commit()
    await stored.drain_run_asks(worker_sessions(session))
    with statement_log(session) as statements:
        await read_runs(session, READER, RunFilters(), limit=50, offset=0)
    assert any("FROM run_list_rows" in text for text in statements)
    lookups = [found for text in statements for found in _execution_lookups(text)]
    assert lookups
    assert not [found for found in lookups if re.search(r"\bFROM tasks\b", found)]
