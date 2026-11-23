"""Custom launch identity includes members hidden from a benchmark recipient."""

from uuid import UUID

import pytest
import sqlalchemy as sa
from skill2env_support import stamp_historical_unapproved_tasks
from test_benchmark_sharing_custom_run_access import _custom
from test_custom_benchmark_rounds_api import OWNER, STRANGER, _group, _trial

from ge_api.db.tables import (
    BenchmarkMembershipSnapshot,
    CustomBenchmarkTask,
    JobSubmission,
    RunGroup,
    Skill2EnvGeneration,
    Skill2EnvSource,
    Skill2EnvTaskOrigin,
)
from ge_api.services.run_groups import custom_benchmark_digest
from ge_api.testing import as_user


@pytest.mark.parametrize("subset", [False, True])
async def test_launch_retains_later_hidden_member_identity(
    client, session, users, subset
):
    """All refuses an unapproved member; a visible subset retains the full snapshot."""
    benchmark, tasks, body = await _custom(session, STRANGER, count=2)
    await session.execute(
        sa.delete(CustomBenchmarkTask).where(
            CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id,
            CustomBenchmarkTask.task_id == tasks[1].task_id,
        )
    )
    group = await _group(session, benchmark, tasks[:1])
    job, _ = await _trial(session, group, tasks[0])
    source = Skill2EnvSource(
        owner_id=OWNER, manifest_digest=tasks[1].digest, snapshot={}
    )
    session.add(source)
    await session.flush()
    generation = Skill2EnvGeneration(
        job_id=job.job_id,
        source_id=source.source_id,
        owner_id=OWNER,
        idempotency_key=str(group.group_id),
        options={},
    )
    session.add(generation)
    await session.flush()
    session.add(
        Skill2EnvTaskOrigin(
            task_id=tasks[1].task_id,
            digest=tasks[1].digest,
            generation_id=generation.generation_id,
        )
    )
    await stamp_historical_unapproved_tasks(session, tasks[1])
    session.add(
        CustomBenchmarkTask(
            benchmark_id=benchmark.benchmark_id,
            ordinal=1,
            task_id=tasks[1].task_id,
            task_digest=tasks[1].digest,
        )
    )
    await session.flush()
    jobs_before = await session.scalar(
        sa.select(sa.func.count()).select_from(JobSubmission)
    )
    body["selection"] = (
        {"mode": "subset", "task_ids": [str(tasks[0].task_id)]}
        if subset
        else {"mode": "all"}
    )
    response = await client.post("/run-groups", json=body, headers=as_user(STRANGER))
    assert str(tasks[1].task_id) not in response.text
    assert tasks[1].digest not in response.text
    assert tasks[1].name not in response.text
    if not subset:
        assert response.status_code == 409, response.text
        assert (
            await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))
            == jobs_before
        )
        return
    assert response.status_code == 202, response.text
    data = response.json()
    assert data["total_task_count"] == 2
    assert len(data["children"]) == 1
    launched = await session.get(RunGroup, UUID(data["group_id"]))
    assert launched.dataset_manifest_digest == custom_benchmark_digest(
        benchmark.benchmark_id, list(enumerate(tasks))
    )
    snapshot = await session.get(
        BenchmarkMembershipSnapshot,
        (benchmark.benchmark_id, launched.benchmark_snapshot_digest),
    )
    assert {row["task_id"] for row in snapshot.members} == {
        str(task.task_id) for task in tasks
    }
