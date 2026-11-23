"""Shared task counts and execution capabilities match authorized task reads."""

from datetime import UTC, datetime
from uuid import UUID

import pytest
import sqlalchemy as sa
from test_custom_benchmark_rounds_api import OWNER, STRANGER, _benchmark, _group, _trial
from test_private_versions import _fork

from ge_api.db.tables import (
    CustomBenchmark,
    Skill2EnvGeneration,
    Skill2EnvSource,
    Skill2EnvTaskOrigin,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.testing import as_user
from ge_core.models.task import TaskVisibility


@pytest.mark.parametrize("can_edit", [False, True])
async def test_shared_counts_exclude_hidden_members(session, client, users, can_edit):
    """List and detail counts equal visible members while owners keep full counts."""
    benchmark, tasks = await _benchmark(session, 2)
    for task in tasks:
        task.visibility = TaskVisibility.PRIVATE
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id,
            user_id=STRANGER,
            granted_by=OWNER,
            can_edit=can_edit,
        )
    )
    group = await _group(session, benchmark, tasks)
    job, _ = await _trial(session, group, tasks[1])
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
    tasks[1].generated_origin = "unapproved"
    session.add(
        Skill2EnvTaskOrigin(
            task_id=tasks[1].task_id,
            digest=tasks[1].digest,
            generation_id=generation.generation_id,
        )
    )
    await session.flush()
    path = f"/custom-benchmarks/{benchmark.benchmark_id}"
    for user, expected in [(STRANGER, 1), (OWNER, 2), ("dev-admin", 2)]:
        detail = await client.get(path, headers=as_user(user))
        assert detail.status_code == 200, detail.text
        assert detail.json()["task_count"] == expected
        members = await client.get(f"{path}/tasks", headers=as_user(user))
        assert len(members.json()["items"]) == expected
    shared = await client.get(
        "/custom-benchmarks?shared=true", headers=as_user(STRANGER)
    )
    row = next(
        r
        for r in shared.json()["items"]
        if r["benchmark_id"] == str(benchmark.benchmark_id)
    )
    assert row["task_count"] == 1


@pytest.mark.parametrize(
    "can_edit,closed",
    [(False, None), (True, None), (True, "archived_at"), (True, "deletion_started_at")],
)
async def test_task_read_projects_execution_permission(
    session, client, users, bundle_storage, tmp_path, can_edit, closed
):
    """Readable task and workspace expose the same execution authorization."""
    fork = await _fork(session, client, bundle_storage, tmp_path, into=1)
    benchmark_id = UUID(fork["benchmarks"][0])
    task_id = fork["task"]["task_id"]
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark_id,
            user_id=STRANGER,
            granted_by=OWNER,
            can_edit=can_edit,
        )
    )
    if closed:
        await session.execute(
            sa.update(CustomBenchmark)
            .where(CustomBenchmark.benchmark_id == benchmark_id)
            .values({closed: datetime.now(UTC)})
        )
    await session.flush()
    for user, expected in [
        (STRANGER, can_edit and closed is None),
        (OWNER, True),
        ("dev-admin", True),
    ]:
        for suffix in ["", "/workspace"]:
            response = await client.get(
                f"/tasks/{task_id}{suffix}", headers=as_user(user)
            )
            assert response.status_code == 200, response.text
            assert response.json()["can_run"] is expected
