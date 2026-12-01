"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from __future__ import annotations

from uuid import uuid4

import custom_benchmark_rounds_api_support as rounds

from ge_api.db.tables import (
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
from ge_core.ports.runner import RunStatus

OWNER, STRANGER, ADMIN = rounds.OWNER, rounds.STRANGER, rounds.ADMIN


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
