"""Helpers for tests of void-trial reruns in run groups."""

from __future__ import annotations

from datetime import timedelta
from uuid import UUID, uuid4

from custom_benchmark_rounds_api_support import (
    FINISHED,
    _trial,
)
from run_groups_api_support import USER

from ge_api.db.tables import (
    JobSubmission,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptInitialJob,
    RunGroupAttemptSlot,
    RunGroupSampleOrdinal,
    RunGroupTarget,
    Trial,
)
from ge_api.testing import as_user

VOID_EXCEPTION = "TaskImageBuildError"


async def _slots(session, group, task, job: JobSubmission, count: int) -> list:
    """`count` slots of one target all covered by `job`, as submission seeds them."""
    if await session.get(RunGroupTarget, (group.group_id, 0)) is None:
        session.add(
            RunGroupTarget(
                group_id=group.group_id, ordinal=0, harness="codex", model_name="m"
            )
        )
    slots = []
    for ordinal in range(count):
        if await session.get(RunGroupSampleOrdinal, (group.group_id, ordinal)) is None:
            session.add(
                RunGroupSampleOrdinal(
                    group_id=group.group_id,
                    sample_ordinal=ordinal,
                    n_attempts=group.n_attempts,
                )
            )
        await session.flush()
        slot = RunGroupAttemptSlot(
            slot_id=uuid4(),
            group_id=group.group_id,
            task_id=task.task_id,
            target_ordinal=0,
            sample_ordinal=ordinal,
        )
        session.add(slot)
        await session.flush()
        ids = dict(slot_id=slot.slot_id, group_id=group.group_id, task_id=task.task_id)
        session.add(RunGroupAttemptInitialJob(**ids, job_id=job.job_id))
        session.add(
            RunGroupAttemptExecution(**ids, attempt_number=0, job_id=job.job_id)
        )
        await session.flush()
        session.add(
            RunGroupAttemptCurrentExecution(
                slot_id=slot.slot_id, attempt_number=0, job_id=job.job_id
            )
        )
        await session.flush()
        slots.append(slot)
    return slots


async def _replace_slot(
    session, group, task, slot, *, reward, void=False, minutes=10
) -> tuple[JobSubmission, Trial]:
    """Replace a slot's current execution with one single-trial job, as the retry
    service writes it: no `retry_of_job_id`, no `run_group_jobs` row."""
    job, trial = await _trial(
        session,
        group,
        task,
        reward=None if void else reward,
        member=False,
        finished_at=FINISHED + timedelta(minutes=minutes),
    )
    if void:
        trial.exception_type = VOID_EXCEPTION
    current = await session.get(RunGroupAttemptCurrentExecution, slot.slot_id)
    session.add(
        RunGroupAttemptExecution(
            slot_id=slot.slot_id,
            group_id=group.group_id,
            task_id=task.task_id,
            attempt_number=current.attempt_number + 1,
            job_id=job.job_id,
            predecessor_attempt_number=current.attempt_number,
            predecessor_job_id=current.job_id,
        )
    )
    await session.flush()
    current.attempt_number += 1
    current.job_id = job.job_id
    await session.flush()
    return job, trial


# --- run-group API: retry state, operator retry, per-job retry, card counts ---


async def _rerun(client, group_id: UUID, key: str, **body):
    """POST the operator retry for void trials only."""
    return await client.post(
        f"/run-groups/{group_id}/retry",
        json={
            "idempotency_key": key,
            "reason_codes": ["void_trial"],
            "max_replacements": 8,
            **body,
        },
        headers=as_user(USER),
    )
