"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

import json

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

from ge_api.db.tables import (
    CustomBenchmark,
    CustomBenchmarkTask,
    JobSubmission,
    Task,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role

READER = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)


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


GRANTS = ["view", "withdrawn", "successor readable", "published", "owner"]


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
