"""The run and trial counts each reader gets for one benchmark's members, by hand."""

from __future__ import annotations

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from test_custom_benchmark_rounds_api import _group
from test_runs_surface import (
    MEMBER,
    NOW,
    RUNNER,
    STRANGER,
    _custom_benchmark,
    _digest,
    _graded,
    _task,
    _trial,
)

from ge_api.db.tables import Job, JobSubmission, RunGroupJob, Task, Trial
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.services.run_visibility import task_graded_counts
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.ports.identity import Principal, Role

#: (runs, trials) per family for the benchmark's owner, a share grantee and a stranger.
EXPECTED = {
    "plain": {RUNNER: (1, 2), MEMBER: (1, 2), STRANGER: (1, 2)},
    "hidden-trial": {RUNNER: (1, 2), MEMBER: (1, 1), STRANGER: (1, 1)},
    "uncounted-trial": {RUNNER: (1, 1), MEMBER: (1, 1), STRANGER: (1, 1)},
    "retried": {RUNNER: (1, 1), MEMBER: (1, 1), STRANGER: (1, 1)},
    "purged": {RUNNER: (1, 1), MEMBER: (1, 1), STRANGER: (1, 1)},
    "only-purged": {RUNNER: (0, 0), MEMBER: (0, 0), STRANGER: (0, 0)},
    "private-group": {RUNNER: (1, 1), MEMBER: (1, 1), STRANGER: (0, 0)},
    "private-solo": {RUNNER: (1, 1), MEMBER: (0, 0), STRANGER: (0, 0)},
}


#: What each of the first three families' second trial carries.
_SECOND: dict[str, dict[str, object]] = {
    "plain": {},
    "hidden-trial": {"owner_only": True},
    "uncounted-trial": {"exception_type": "AgentTimeoutError"},
}


async def _second_trial(
    session: AsyncSession, job: JobSubmission, task: Task, **fields: object
) -> None:
    """Add a finished, host-attested trial to *job*, with *fields* set on it."""
    trial = await _trial(
        session, job=job, task=task, submitted_by=RUNNER, rewards={"reward": 0.4}
    )
    trial.finished_at = NOW
    trial.harbor_payload = {"_ge_evidence_authority": "host_attested"}
    for name, value in fields.items():
        setattr(trial, name, value)
    stats = await session.get(Job, job.job_id)
    assert stats is not None
    stats.n_total_trials = stats.n_completed_trials = 2
    await session.flush()


async def _family(
    session: AsyncSession, name: str, visibility: TaskVisibility
) -> tuple[Task, JobSubmission]:
    """A task of one family and a succeeded run of it with one counted trial."""
    task = await _task(
        session,
        name=name,
        visibility=visibility,
        provenance=TaskProvenance.BENCHMARK_REFERENCE
        if visibility == TaskVisibility.BENCHMARK
        else TaskProvenance.CONTRIBUTED,
    )
    return task, await _graded(session, task, by=RUNNER)


@pytest.fixture
async def members(session: AsyncSession, users) -> list[Task]:
    """One benchmark of the families in `EXPECTED`, each built to split its readers."""
    tasks: dict[str, Task] = {}
    public = TaskVisibility.BENCHMARK
    for name in ("plain", "hidden-trial", "uncounted-trial"):
        tasks[name], job = await _family(session, name, public)
        await _second_trial(session, job, tasks[name], **_SECOND[name])
    tasks["retried"], original = await _family(session, "retried", public)
    first = await session.scalar(
        sa.select(Trial).where(Trial.job_id == original.job_id)
    )
    assert first is not None
    retry = await _graded(session, tasks["retried"], by=RUNNER)
    retry.retry_of_trial_id = first.trial_id
    tasks["purged"], purged = await _family(session, "purged", public)
    purged.purged_at = NOW
    await _graded(session, tasks["purged"], by=RUNNER)
    tasks["only-purged"], only = await _family(session, "only-purged", public)
    only.purged_at = NOW
    tasks["private-group"], grouped = await _family(
        session, "private-group", TaskVisibility.PRIVATE
    )
    tasks["private-solo"], _ = await _family(
        session, "private-solo", TaskVisibility.PRIVATE
    )
    benchmark = await _custom_benchmark(session, RUNNER, *tasks.values())
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id, user_id=MEMBER, granted_by=RUNNER
        )
    )
    tasks["private-group"].archive_digest = _digest("private-group-archive")
    group = await _group(
        session, benchmark, [tasks["private-group"]], submitted_by=RUNNER
    )
    session.add(
        RunGroupJob(
            group_id=group.group_id,
            task_id=tasks["private-group"].task_id,
            job_id=grouped.job_id,
        )
    )
    await session.flush()
    return list(tasks.values())


@pytest.mark.parametrize("reader", [RUNNER, MEMBER, STRANGER])
async def test_each_reader_counts_the_runs_and_trials_they_can_read(
    session: AsyncSession, members: list[Task], reader: str
) -> None:
    """Every family's run and trial counts are the hand-written ones for this reader."""
    counts = await task_graded_counts(
        session, Principal(user_id=reader, role=Role.CONTRIBUTOR), members
    )
    assert {
        task.name: counts.get((task.org, task.name), (0, 0)) for task in members
    } == {name: expected[reader] for name, expected in EXPECTED.items()}
