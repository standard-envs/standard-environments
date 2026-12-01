"""Deleting a custom benchmark with its runs (D1-D9 of the 2026-10-12 delete plan).

Run groups, members and jobs are seeded with the rounds tests' helpers, which build
them as production writes them (services/run_groups.py)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import custom_benchmark_rounds_api_support as rounds
import pytest
import sqlalchemy as sa

from ge_api.db.tables import (
    CustomBenchmark,
    Job,
    JobSubmission,
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptInitialJob,
    RunGroupAttemptSlot,
    RunGroupJob,
    RunGroupSampleOrdinal,
    RunGroupTarget,
)
from ge_api.services import owned_run_deletion
from ge_api.testing import as_user
from ge_core.ports.runner import RunStatus

OWNER, STRANGER, ADMIN = rounds.OWNER, rounds.STRANGER, rounds.ADMIN


@pytest.fixture(autouse=True)
def no_workflow_wakes(api_app):
    """Keep deletion tests off Temporal unless they assert the wake contract."""

    async def ignore(**_: str) -> None:
        """Discard cascaded workflow wakes in tests without a Temporal server."""

    api_app.state.workflow_waker = ignore


@pytest.fixture(autouse=True)
def no_files(monkeypatch):
    """Bucket and local cleanup stay hermetic; the database lifecycle is real."""

    async def nothing(*args):
        """Report no objects removed."""
        return 0

    monkeypatch.setattr(owned_run_deletion, "_purge_bucket", nothing)
    monkeypatch.setattr(owned_run_deletion, "_purge_local", nothing)


async def _launched(session, group: RunGroup, task, *, submitted_by: str = OWNER):
    """An unstarted run in its attempt slot, written as `run_groups.py` launches one."""
    job = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        submitted_by=submitted_by,
        task_id=task.task_id,
        status=RunStatus.PENDING,
        harbor_job_config={},
    )
    session.add(job)
    await session.flush()
    session.add(Job(job_id=job.job_id, n_total_trials=1, harbor_payload={}))
    session.add(
        RunGroupJob(group_id=group.group_id, task_id=task.task_id, job_id=job.job_id)
    )
    session.add(
        RunGroupTarget(
            group_id=group.group_id, ordinal=0, harness="codex", model_name="model-a"
        )
    )
    session.add(
        RunGroupSampleOrdinal(
            group_id=group.group_id, sample_ordinal=0, n_attempts=group.n_attempts
        )
    )
    await session.flush()
    slot = RunGroupAttemptSlot(
        slot_id=uuid4(),
        group_id=group.group_id,
        task_id=task.task_id,
        target_ordinal=0,
        sample_ordinal=0,
    )
    session.add(slot)
    await session.flush()
    ids = dict(slot_id=slot.slot_id, group_id=group.group_id, task_id=task.task_id)
    session.add(RunGroupAttemptInitialJob(**ids, job_id=job.job_id))
    await session.flush()
    session.add(RunGroupAttemptExecution(**ids, attempt_number=0, job_id=job.job_id))
    await session.flush()
    session.add(
        RunGroupAttemptCurrentExecution(
            slot_id=slot.slot_id, attempt_number=0, job_id=job.job_id
        )
    )
    await session.flush()
    return job


async def _seeded(session, *, running: bool = False, submitted_by: str = OWNER):
    """A benchmark with one group: graded and failed runs, maybe an unstarted one."""
    benchmark, tasks = await rounds._benchmark(session, count=2)
    group = await rounds._group(session, benchmark, tasks, submitted_by=submitted_by)
    graded, _ = await rounds._trial(
        session, group, tasks[0], reward=1.0, submitted_by=submitted_by
    )
    failed, _ = await rounds._trial(
        session, group, tasks[1], failed=True, submitted_by=submitted_by
    )
    jobs = [graded, failed]
    if running:
        jobs.append(
            await _launched(session, group, tasks[0], submitted_by=submitted_by)
        )
    return benchmark, group, jobs


async def _column(session, column, where):
    """One column read straight from the database, past this session's cached rows."""
    return await session.scalar(
        sa.select(column).where(where).execution_options(populate_existing=True)
    )


async def _preview(client, benchmark: CustomBenchmark, user: str = OWNER):
    """POST the delete preview as `user`."""
    return await client.post(
        f"/custom-benchmarks/{benchmark.benchmark_id}/delete/preview",
        headers=as_user(user),
    )


async def _confirm(client, benchmark: CustomBenchmark, token: str, user: str = OWNER):
    """POST the delete confirmation as `user`."""
    return await client.post(
        f"/custom-benchmarks/{benchmark.benchmark_id}/delete",
        json={"preview_token": token},
        headers=as_user(user),
    )


async def _age(session, benchmark: CustomBenchmark, days: int) -> None:
    """Moves the benchmark's last edit and its groups `days` into the past."""
    then = datetime.now(UTC) - timedelta(days=days)
    await session.execute(
        sa.update(CustomBenchmark)
        .where(CustomBenchmark.benchmark_id == benchmark.benchmark_id)
        .values(updated_at=then)
    )
    await session.execute(
        sa.update(RunGroup)
        .where(RunGroup.custom_benchmark_id == benchmark.benchmark_id)
        .values(created_at=then)
    )
    await session.flush()


def _chat(benchmark, status: str, generation: int, **context: str):
    """A Task QA chat on `benchmark`, as its admission and dispatch leave the row."""
    from ge_api.db.tables.task_qa import TaskQaSession

    execution = f"projects/p/locations/l/jobs/ge-task-qa/executions/e{generation}"
    return TaskQaSession(
        owner_id=OWNER,
        benchmark_id=benchmark.benchmark_id,
        plugin_version="1",
        model="fixture",
        status=status,
        generation=generation,
        execution=execution if status == "running" else None,
        context=context,
    )
