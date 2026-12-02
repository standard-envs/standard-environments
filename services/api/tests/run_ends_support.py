"""Run ends: a run's last job, or a retry decision that leaves nothing going, asks the
boards that count it for a rebuild, once per run."""

from __future__ import annotations

from uuid import uuid4

import sqlalchemy as sa
from leaderboard_groups_kept_support import _save, _settings
from leaderboard_groups_support import comparison_document

from ge_api.db.tables import (
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptInitialJob,
    RunGroupAttemptSlot,
    RunGroupSampleOrdinal,
    RunGroupTarget,
    ScoreRefreshQueue,
)
from ge_api.services.analyze_rebuild import REBUILD_KEY, RUN_FINISHED_KEY
from ge_api.services.score_projection import QUEUE_COLUMNS
from ge_api.testing import drain_queued, drain_score_queue
from ge_core.ports.runner import RunStatus


async def _saved_group(client, session, benchmark, name: str = "Group 2") -> str:  # noqa: ANN001
    """Save a comparison group over every member, as the editor does: its id."""
    settings = await _settings(client, benchmark)
    group = comparison_document(
        settings, name=name, task_version_to=1, harness_versions={"codex": ["1.0.0"]}
    )
    assert (await _save(client, benchmark, settings, group)).status_code == 200
    await drain_score_queue(session)
    return group["group_id"]


async def _slot(session, group, task, job, target=0) -> None:  # noqa: ANN001
    """Give *job* its logical slot in the run, as `finalize_run_group` records it; a
    second model of the run sits on its own *target*."""
    if await session.get(RunGroupTarget, (group.group_id, target)) is None:
        session.add(
            RunGroupTarget(
                group_id=group.group_id,
                ordinal=target,
                harness="codex",
                model_name=f"m{target}" if target else "m",
            )
        )
    if await session.get(RunGroupSampleOrdinal, (group.group_id, 0)) is None:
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
        target_ordinal=target,
        sample_ordinal=0,
    )
    session.add(slot)
    await session.flush()
    ids = dict(slot_id=slot.slot_id, group_id=group.group_id, task_id=task.task_id)
    session.add(RunGroupAttemptInitialJob(**ids, job_id=job.job_id))
    session.add(RunGroupAttemptExecution(**ids, attempt_number=0, job_id=job.job_id))
    await session.flush()
    session.add(
        RunGroupAttemptCurrentExecution(
            slot_id=slot.slot_id, attempt_number=0, job_id=job.job_id
        )
    )
    await session.flush()


def _fail_retryably(job) -> None:  # noqa: ANN001
    """Fail *job* as a rate limit does: a reason the automatic scheduler decides on."""
    job.status = RunStatus.FAILED
    job.failure_stage, job.failure_reason = "agent", "rate_limit"
    job.failure_retryable = True


async def _asked(session, job) -> set:  # noqa: ANN001
    """The owners a drain of *job*'s queued change asks for as its run's end, past the
    gap, as a commit does."""
    info = session.sync_session.info
    info.pop(REBUILD_KEY, None)
    info.pop(RUN_FINISHED_KEY, None)
    await session.flush()
    queued = (
        await session.execute(
            sa.select(*QUEUE_COLUMNS).where(ScoreRefreshQueue.job_id == job.job_id)
        )
    ).all()
    assert queued, "the job's change queued nothing"
    await drain_queued(session, queued)
    return set(info.pop(RUN_FINISHED_KEY, set()))
