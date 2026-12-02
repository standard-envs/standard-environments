"""Helpers for tests of round lineage-root checks."""

from __future__ import annotations

from dataset_reads_api_support import (
    _run,
    _score,
)
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Task, Trial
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
