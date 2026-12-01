"""Groups on a public dataset: an admin's public groups every signed-in user reads, and
each user's custom groups only their creator reads, scored from the matching scope."""

import hashlib
from decimal import Decimal
from uuid import uuid4

from dataset_reads_api_support import _run, _score
from test_analyze_board_public import _dataset, _round

from ge_api.db.tables import (
    RunGroup,
    RunGroupJob,
    RunGroupSampleOrdinal,
    RunGroupTarget,
    RunGroupTask,
)
from ge_api.testing import as_user, drain_score_queue
from ge_core.ports.runner import RunStatus

LAB = "dev-lab"


def _definition(members, name="Codex 1.0", **changes):
    """A group comparing every member under the setup `_round` runs by default."""
    return {
        "group_id": str(uuid4()),
        "name": name,
        "task_ids": [str(task.task_id) for task in members],
        "task_version_from": 1,
        "task_version_to": 1,
        "harness_versions": {"codex": ["1.0.0"]},
        **changes,
    }


async def _pool(session):
    """A public dataset with one public round, so its harness version is observed."""
    dataset, members, families = await _dataset(session)
    await _round(session, members)
    await drain_score_queue(session)
    return dataset, members, families


def _groups(dataset):
    """The dataset's group collection route."""
    return f"/datasets/{dataset}/leaderboard/groups"


async def _create(client, dataset, user, definition, kind="custom"):
    """Create one group as `user`."""
    return await client.post(
        _groups(dataset),
        headers=as_user(user),
        json={"kind": kind, "group": definition},
    )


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


async def _page(client, dataset, group_id, user):
    """A group's ranked page as `user` reads it."""
    return await client.get(
        f"{_groups(dataset)}/{group_id}/leaderboard", headers=as_user(user)
    )


def _counted(page):
    """Every trial id the page's rows count, once per row that counts it."""
    return [
        item["trial_id"]
        for row in page.json()["items"]
        for item in row["evidence"]
        if item["included"]
    ]


def _analyze(dataset, group_id):
    """A group's stored Analyze board route."""
    return f"/datasets/{dataset}/analyze?group_id={group_id}"
