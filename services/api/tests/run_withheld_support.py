"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from uuid import UUID

import sqlalchemy as sa
from custom_benchmark_rounds_api_support import _benchmark, _group
from custom_benchmark_rounds_api_support import _trial as _graded_trial
from run_withheld_test_support import (
    _answer_asks,
    _asked,
)

from ge_api.db.tables import (
    JobSubmission,
    RunListRow,
    Task,
    Trial,
)
from ge_api.services.run_visibility import (
    job_visible_to,
)
from ge_core.models.task import TaskVisibility


async def _public_run(
    session, *, owner_only: bool = False
) -> tuple[JobSubmission, Trial, Task]:
    """A graded run of a benchmark task with its row stored and its asks answered; with
    *owner_only* its trial is its submitter's alone, so the row holds no reward."""
    benchmark, tasks = await _benchmark(session, 1)
    task = tasks[0]
    task.visibility = TaskVisibility.BENCHMARK
    group = await _group(session, benchmark, tasks)
    job, trial = await _graded_trial(session, group, task)
    trial.owner_only = owner_only
    await session.flush()
    await _answer_asks(session)
    assert await _asked(session) == set()
    return job, trial, task


async def _rewards(session, job_id: UUID) -> dict:
    """The trial rewards *job_id*'s stored row shows every reader."""
    row = await session.scalar(
        sa.select(RunListRow.row).where(RunListRow.job_id == job_id)
    )
    return row["trial_rewards"]


async def _live(session, principal, job_id: UUID) -> bool:
    """Whether the live rule lets *principal* read *job_id*."""
    found = await session.scalar(
        sa.select(JobSubmission.job_id).where(
            JobSubmission.job_id == job_id, job_visible_to(principal)
        )
    )
    return found is not None


async def _owner_only_after_store(session) -> tuple[JobSubmission, Trial]:
    """A stored public run whose trial then turns owner-only, its ask unanswered."""
    job, trial, _task = await _public_run(session)
    assert str(trial.trial_id) in await _rewards(session, job.job_id)
    trial.owner_only = True
    await session.flush()
    assert job.job_id in await _asked(session)
    return job, trial
