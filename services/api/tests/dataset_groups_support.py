"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

import hashlib
from decimal import Decimal
from uuid import uuid4

from dataset_reads_api_support import _run, _score

from ge_api.db.tables import (
    RunGroup,
    RunGroupJob,
    RunGroupSampleOrdinal,
    RunGroupTarget,
    RunGroupTask,
)
from ge_core.ports.runner import RunStatus

LAB = "dev-lab"


async def _own_round(session, dataset, members, user, *, start=50):
    """A round `user` launched on the dataset as an owner-only run group: its trials,
    which no other viewer may count."""
    digest = "sha256:" + hashlib.sha256(uuid4().bytes).hexdigest()
    group = RunGroup(
        dataset_id=dataset,
        dataset_manifest_digest=digest,
        submitted_by=user,
        idempotency_key=uuid4().hex,
        request_digest=digest,
        task_set_digest=digest,
        n_attempts=1,
        selected_task_count=len(members),
        target_count=1,
        retry_max_retries=0,
        retry_spend_ceiling_usd=Decimal(0),
        planned_trial_count=len(members),
        environment="docker",
        owner_only=True,
    )
    session.add(group)
    await session.flush()
    session.add(RunGroupTarget(group_id=group.group_id, ordinal=0, harness="codex"))
    session.add(
        RunGroupSampleOrdinal(group_id=group.group_id, sample_ordinal=0, n_attempts=1)
    )
    trials = []
    for index, task in enumerate(members):
        session.add(
            RunGroupTask(
                group_id=group.group_id,
                ordinal=index,
                task_id=task.task_id,
                task_digest=task.digest,
                archive_digest=task.archive_digest,
            )
        )
        job = await _run(session, task, status=RunStatus.SUCCEEDED, submitted_by=user)
        job.harbor_job_config = {"owner_only": True}
        session.add(
            RunGroupJob(
                group_id=group.group_id, task_id=task.task_id, job_id=job.job_id
            )
        )
        trial = await _score(
            session,
            job,
            task,
            seed=f"own-{user}-{start}-{index}",
            config_version="1.0.0",
        )
        trial.owner_only = True
        trials.append(trial)
    await session.flush()
    return trials
