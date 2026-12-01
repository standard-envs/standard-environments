"""Shared leaderboard choices enforce task visibility and benchmark run access."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
import sqlalchemy as sa
from custom_benchmark_rounds_api_support import (
    ADMIN,
    OWNER,
    STRANGER,
    _benchmark,
    _group,
    _trial,
)
from leaderboard_groups_support import store_groups, stored_groups

from ge_api.db.tables import (
    CustomBenchmarkTask,
    Skill2EnvGeneration,
    Skill2EnvSource,
    Skill2EnvTaskOrigin,
    Task,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.schemas import LeaderboardComparisonGroup
from ge_api.testing import as_user
from ge_core.models.task import TaskVisibility


@pytest.mark.parametrize("can_edit", [False, True])
@pytest.mark.parametrize("visible_sibling", [False, True])
async def test_shared_settings_hide_later_unapproved_members_and_saved_sources(
    session, client, users, can_edit, visible_sibling
):
    """Private generated identities disappear from all shared editor projections."""
    benchmark, tasks = await _benchmark(session, 1)
    task = tasks[0]
    task.visibility = TaskVisibility.PRIVATE
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id,
            user_id=STRANGER,
            granted_by=OWNER,
            can_edit=can_edit,
        )
    )
    await session.flush()
    group = await _group(session, benchmark, tasks)
    job, _ = await _trial(session, group, task)
    benchmark.leaderboard_task_ids = [task.task_id]
    benchmark.leaderboard_source_group_id = group.group_id
    await store_groups(
        session,
        benchmark,
        [
            LeaderboardComparisonGroup(
                group_id=uuid4(),
                name="Saved selection",
                task_ids=[task.task_id],
                run_group_ids=[group.group_id],
                harness_versions={"codex": ["1.0.0"]},
            ).model_dump(mode="json")
        ],
    )
    source = Skill2EnvSource(owner_id=OWNER, manifest_digest=task.digest, snapshot={})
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
    task.generated_origin = "unapproved"
    session.add(
        Skill2EnvTaskOrigin(
            task_id=task.task_id,
            digest=task.digest,
            generation_id=generation.generation_id,
        )
    )
    if visible_sibling:
        sibling = Task(
            org=task.org,
            name=task.name,
            version=2,
            title=task.title,
            digest="sha256:" + "f" * 64,
            archive_digest="sha256:" + "e" * 64,
            contributor_id=OWNER,
            visibility=TaskVisibility.PRIVATE,
        )
        session.add(sibling)
        await session.flush()
        session.add(
            CustomBenchmarkTask(
                benchmark_id=benchmark.benchmark_id,
                task_id=sibling.task_id,
                task_digest=sibling.digest,
                ordinal=1,
            )
        )
        await session.execute(
            sa.update(Skill2EnvTaskOrigin)
            .where(Skill2EnvTaskOrigin.task_id == sibling.task_id)
            .values(security_approved_at=datetime.now(UTC))
        )
        sibling.generated_origin = "approved"
        [saved] = await stored_groups(session, benchmark)
        await store_groups(
            session,
            benchmark,
            [{**saved, "run_group_ids": None, "task_version_to": 2}],
        )
        visible_run = await _group(session, benchmark, [sibling])
        await _trial(session, visible_run, sibling)
    await session.flush()
    await session.commit()
    # Read before the requests: the summary rolls back to free its share lock, and that
    # expires these rows in the session the client shares.
    task_id, digest, name = str(task.task_id), task.digest, task.name
    group_id = str(group.group_id)
    sibling_id = str(sibling.task_id) if visible_sibling else None
    prefix = f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard"
    for endpoint in ["settings", "groups", "groups/summary"]:
        response = await client.get(f"{prefix}/{endpoint}", headers=as_user(STRANGER))
        assert response.status_code == 200, response.text
        for hidden in [task_id, digest, group_id] + ([] if visible_sibling else [name]):
            assert hidden not in response.text, (endpoint, hidden, response.text)
        if sibling_id is not None:
            assert sibling_id in response.text, response.text
            if endpoint != "settings":
                assert response.json()["groups"][0]["unavailable"] is False
        for allowed in [OWNER, ADMIN]:
            visible = await client.get(f"{prefix}/{endpoint}", headers=as_user(allowed))
            assert visible.status_code == 200, visible.text
            assert task_id in visible.text
            if not visible_sibling or endpoint != "groups/summary":
                assert group_id in visible.text

    if sibling_id is not None:
        [saved] = await stored_groups(session, benchmark)
        response = await client.get(
            f"{prefix}?group_id={saved['group_id']}",
            headers=as_user(STRANGER),
        )
        assert response.status_code == 200, response.text
        assert response.json()["total"] == 1, response.text
        assert task_id not in response.text
        assert digest not in response.text
        assert sibling_id in response.text


@pytest.mark.parametrize("reader", [OWNER, STRANGER])
async def test_editor_runs_remain_selectable_in_saved_comparison(
    session, client, users, reader
):
    """An editor's run remains selectable and its saved filter stays usable."""
    benchmark, tasks = await _benchmark(session, 1)
    tasks[0].visibility = TaskVisibility.PRIVATE
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id,
            user_id=STRANGER,
            granted_by=OWNER,
            can_edit=True,
        )
    )
    await session.flush()
    group = await _group(session, benchmark, tasks, submitted_by=STRANGER)
    await _trial(session, group, tasks[0])
    await store_groups(
        session,
        benchmark,
        [
            LeaderboardComparisonGroup(
                group_id=uuid4(),
                name="Editor run",
                task_ids=[tasks[0].task_id],
                run_group_ids=[group.group_id],
                harness_versions={"codex": ["1.0.0"]},
            ).model_dump(mode="json")
        ],
    )
    await session.flush()
    await session.commit()
    prefix = f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard"
    for endpoint in ["groups", "groups/summary"]:
        response = await client.get(f"{prefix}/{endpoint}", headers=as_user(reader))
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["groups"][0]["unavailable"] is False
        assert data["groups"][0]["run_group_ids"] == [str(group.group_id)]
        if endpoint == "groups":
            assert [r["group_id"] for r in data["run_groups"]] == [str(group.group_id)]

    settings = await client.get(
        f"{prefix}/settings?source_group_id={group.group_id}", headers=as_user(reader)
    )
    assert settings.status_code == 200, settings.text
    source = next(
        s for s in settings.json()["run_groups"] if s["group_id"] == str(group.group_id)
    )
    selected = await client.put(
        f"{prefix}/settings",
        headers=as_user(reader),
        json={
            "version": settings.json()["version"],
            "task_ids": [str(tasks[0].task_id)],
            "source_group_id": str(group.group_id),
            "source_version": source["version"],
        },
    )
    assert selected.status_code == 200, selected.text
    assert selected.json()["source_unavailable"] is False
    assert selected.json()["source_group_id"] == str(group.group_id)
