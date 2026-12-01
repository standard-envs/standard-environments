"""Unapproved generated members prevent a new benchmark share from being stored."""

import pytest
import sqlalchemy as sa
from custom_benchmark_rounds_api_support import (
    OWNER,
    STRANGER,
    _benchmark,
    _group,
    _trial,
)
from skill2env_support import stamp_historical_unapproved_tasks

from ge_api.db.tables import (
    Skill2EnvGeneration,
    Skill2EnvSource,
    Skill2EnvTaskOrigin,
    User,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.testing import as_user


@pytest.mark.parametrize("can_edit", [False, True])
async def test_unapproved_generated_member_refuses_new_share(
    client, session, users, can_edit
):
    """Both grant modes refuse unapproved members without storing access."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _group(session, benchmark, tasks)
    job, _ = await _trial(session, group, tasks[0])
    source = Skill2EnvSource(
        owner_id=OWNER, manifest_digest=tasks[0].digest, snapshot={}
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
            task_id=tasks[0].task_id,
            digest=tasks[0].digest,
            generation_id=generation.generation_id,
        )
    )
    await stamp_historical_unapproved_tasks(session, tasks[0])
    await session.execute(
        sa.update(User)
        .where(User.user_id == STRANGER)
        .values(email="friend@example.com")
    )
    await session.commit()
    response = await client.put(
        f"/custom-benchmarks/{benchmark.benchmark_id}/shares",
        headers=as_user(OWNER),
        json={"email": "friend@example.com", "can_edit": can_edit},
    )
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == (
        "Generated tasks require security approval before sharing this benchmark."
    )
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(CustomBenchmarkShare)
            .where(
                CustomBenchmarkShare.benchmark_id == benchmark.benchmark_id,
                CustomBenchmarkShare.user_id == STRANGER,
            )
        )
        == 0
    )
    candidates = await client.get(
        f"/custom-benchmarks/{benchmark.benchmark_id}/share-candidates",
        headers=as_user(OWNER),
    )
    assert candidates.status_code == 422, candidates.text
    assert candidates.json()["detail"] == response.json()["detail"]
