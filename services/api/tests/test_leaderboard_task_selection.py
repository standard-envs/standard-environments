"""Leaderboard selections project retained exact-version attempts without new runs."""

import pytest
import sqlalchemy as sa
from test_custom_benchmark_leaderboard import _launch, _read
from test_custom_benchmark_rounds_api import OWNER, STRANGER, _benchmark, _trial

from ge_api.db.tables import CustomBenchmarkTask
from ge_api.testing import as_user


async def _settings(client, benchmark, user=OWNER):
    """Read the current selection and membership concurrency token."""
    return await client.get(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/settings",
        headers=as_user(user),
    )


async def _save(client, benchmark, task_ids, version=None, user=OWNER):
    """Save an explicit task set or restore all-current mode."""
    if version is None:
        version = (await _settings(client, benchmark)).json()["version"]
    return await client.put(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/settings",
        headers=as_user(user),
        json={"version": version, "task_ids": task_ids},
    )


async def test_subset_recalculates_existing_rounds_and_preserves_history(
    client, session, users
):
    """Selecting one of three tasks recalculates mean/pass@k from existing evidence."""
    benchmark, tasks = await _benchmark(session, 3)
    for grades in [(1, 0, 0), (0, 0, 0)]:
        group = await _launch(session, benchmark, tasks, tasks)
        for task, grade in zip(tasks, grades, strict=True):
            await _trial(session, group, task, reward=grade)
    full = (await _read(client, benchmark)).json()
    assert full["items"][0]["mean_score"] == pytest.approx(1 / 6)
    assert (await _save(client, benchmark, [str(tasks[0].task_id)])).status_code == 200
    subset = (await _read(client, benchmark)).json()
    row = subset["items"][0]
    assert (row["task_count"], row["completed_rounds"], row["mean_score"]) == (
        1,
        2,
        0.5,
    )
    assert row["pass_at_k"] == {"2": 1.0}
    assert len(row["evidence"]) == 2
    assert (await _save(client, benchmark, None)).status_code == 200
    historical = (await _read(client, benchmark, revision=subset["revision"])).json()
    assert historical["items"][0]["mean_score"] == 0.5
    assert (await _read(client, benchmark)).json()["items"][0][
        "mean_score"
    ] == pytest.approx(1 / 6)


async def test_removal_recalculates_and_empty_subset_never_becomes_all(
    client, session, users
):
    """Removing selected members never broadens the saved selection."""
    benchmark, tasks = await _benchmark(session, 2)
    group = await _launch(session, benchmark, tasks, tasks)
    for task in tasks:
        await _trial(session, group, task)
    await _save(client, benchmark, [str(tasks[0].task_id)])
    await session.execute(
        sa.delete(CustomBenchmarkTask).where(
            CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id,
            CustomBenchmarkTask.task_id == tasks[0].task_id,
        )
    )
    page = (await _read(client, benchmark)).json()
    assert page["items"] == []
    assert next(r for r in page["revisions"] if r["current"])["task_count"] == 0
    await _save(client, benchmark, None)
    assert (await _read(client, benchmark)).json()["items"][0]["task_count"] == 1


async def test_settings_reject_stale_membership_and_selection(client, session, users):
    """Concurrent edits cannot overwrite settings or use stale membership."""
    benchmark, tasks = await _benchmark(session, 2)
    version = (await _settings(client, benchmark)).json()["version"]
    assert (
        await _save(client, benchmark, [str(tasks[0].task_id)], version)
    ).status_code == 200
    assert (await _save(client, benchmark, None, version)).status_code == 409
    version = (await _settings(client, benchmark)).json()["version"]
    await session.execute(
        sa.delete(CustomBenchmarkTask).where(
            CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id,
            CustomBenchmarkTask.task_id == tasks[1].task_id,
        )
    )
    assert (await _save(client, benchmark, None, version)).status_code == 409


async def test_settings_validate_membership_and_access(client, session, users):
    """Only visible live benchmarks accept nonempty unique current task selections."""
    benchmark, tasks = await _benchmark(session, 2)
    other, outside = await _benchmark(session, 1)
    for ids in [[], [str(tasks[0].task_id)] * 2, [str(outside[0].task_id)]]:
        assert (await _save(client, benchmark, ids)).status_code == 422
    assert (await _settings(client, benchmark, STRANGER)).status_code == 404
    assert (
        await _save(client, benchmark, None, "sha256:" + "0" * 64, STRANGER)
    ).status_code == 404


async def test_added_tasks_do_not_expand_saved_subset(client, session, users):
    """All-current expands with membership; an explicit selection stays fixed."""
    benchmark, tasks = await _benchmark(session, 1)
    _, added = await _benchmark(session, 2)
    group = await _launch(session, benchmark, tasks, tasks)
    await _trial(session, group, tasks[0], reward=0.4)
    await _save(client, benchmark, [str(tasks[0].task_id)])
    session.add(
        CustomBenchmarkTask(
            benchmark_id=benchmark.benchmark_id,
            ordinal=1,
            task_id=added[0].task_id,
            task_digest=added[0].digest,
        )
    )
    await session.flush()
    row = (await _read(client, benchmark)).json()["items"][0]
    assert row["mean_score"] == 0.4
    assert row["task_count"] == 1
    assert (await _settings(client, benchmark)).json()["task_ids"] == [
        str(tasks[0].task_id)
    ]
    await _save(client, benchmark, None)
    session.add(
        CustomBenchmarkTask(
            benchmark_id=benchmark.benchmark_id,
            ordinal=2,
            task_id=added[1].task_id,
            task_digest=added[1].digest,
        )
    )
    await session.flush()
    page = (await _read(client, benchmark)).json()
    assert page["items"] == []
    assert page["incomplete"][0]["covered_tasks"] == 1
    assert page["incomplete"][0]["task_count"] == 3
    assert next(r for r in page["revisions"] if r["current"])["task_count"] == 3


async def test_archived_settings_are_read_only(client, session, users):
    """History remains readable but archived benchmark settings cannot be edited."""
    from datetime import UTC, datetime

    benchmark, tasks = await _benchmark(session, 1)
    benchmark.archived_at = datetime.now(UTC)
    await session.flush()
    assert (await _settings(client, benchmark)).json()["archived"] is True
    assert (await _save(client, benchmark, None)).status_code == 409


async def test_retention_refusal_rolls_back_settings(
    client, session, users, monkeypatch
):
    """Snapshot quota refusal must leave the prior selection unchanged."""
    from ge_api import custom_benchmark_limits

    benchmark, tasks = await _benchmark(session, 2)
    monkeypatch.setattr(custom_benchmark_limits, "BENCHMARK_SNAPSHOT_COUNT_LIMIT", 0)
    assert (await _save(client, benchmark, [str(tasks[0].task_id)])).status_code == 409
    assert (await _settings(client, benchmark)).json()["task_ids"] is None


async def test_selection_history_reads_only_requested_members(
    client, session, users, monkeypatch
):
    """Unused historical member documents cannot exhaust the interactive byte budget."""
    from ge_api import leaderboard_budget
    from ge_api.services.run_groups import retain_benchmark_snapshot

    benchmark, tasks = await _benchmark(session, 60)
    group = await _launch(session, benchmark, tasks[:1], tasks)
    await _trial(session, group, tasks[0], reward=0.4)
    await _save(client, benchmark, [str(tasks[0].task_id)])
    revisions = []
    for omitted in tasks[1:]:
        revisions.append(
            await retain_benchmark_snapshot(
                session,
                benchmark.benchmark_id,
                {str(t.task_id): t.digest for t in tasks if t != omitted},
            )
        )
    monkeypatch.setattr(leaderboard_budget, "MAX_READ_BYTES", 100_000)
    response = await _read(client, benchmark)
    assert response.status_code == 200
    assert response.json()["items"][0]["mean_score"] == 0.4
    assert len(response.json()["revisions"]) == 61
    historical = await _read(client, benchmark, revision=revisions[0])
    assert historical.status_code == 200
    assert (
        next(r for r in historical.json()["revisions"] if r["digest"] == revisions[0])[
            "task_count"
        ]
        == 59
    )


async def test_settings_return_only_remaining_selected_ids(client, session, users):
    """A surviving selection can round-trip through the API after membership removal."""
    benchmark, tasks = await _benchmark(session, 3)
    await _save(client, benchmark, [str(t.task_id) for t in tasks[:2]])
    await session.execute(
        sa.delete(CustomBenchmarkTask).where(
            CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id,
            CustomBenchmarkTask.task_id == tasks[0].task_id,
        )
    )
    settings = (await _settings(client, benchmark)).json()
    assert settings["task_ids"] == [str(tasks[1].task_id)]
    assert (
        await _save(client, benchmark, settings["task_ids"], settings["version"])
    ).status_code == 200


@pytest.mark.parametrize("method", ["get", "put"])
async def test_settings_deadlines_and_openapi(
    client, session, users, monkeypatch, method
):
    """Both settings operations advertise their retryable deadline response."""
    import asyncio

    from ge_api import leaderboard_admission
    from ge_api.main import create_app

    benchmark, _ = await _benchmark(session, 1)
    monkeypatch.setattr(leaderboard_admission, "DEADLINE_SECONDS", 0.01)
    monkeypatch.setattr(
        leaderboard_admission, "PRINCIPAL_SLOTS", {OWNER: asyncio.Semaphore(0)}
    )
    response = (
        await _settings(client, benchmark)
        if method == "get"
        else await _save(client, benchmark, None, "token")
    )
    assert response.status_code == 503
    assert response.headers["retry-after"] == "1"
    assert (
        "503"
        in create_app().openapi()["paths"][
            "/custom-benchmarks/{benchmark_id}/leaderboard/settings"
        ][method]["responses"]
    )


async def test_save_materializes_membership_once(client, session, users, monkeypatch):
    """A near-capacity save remains inside the cumulative settings read allowance."""
    from ge_api import leaderboard_budget

    benchmark, tasks = await _benchmark(session, 2)
    version = (await _settings(client, benchmark)).json()["version"]
    original = leaderboard_budget.ReadBudget.read
    materialized = 0

    async def counted_read(self, *args, **kwargs):
        """Count decoded rows across every budget instance in this request."""
        nonlocal materialized
        rows = await original(self, *args, **kwargs)
        materialized += len(rows)
        return rows

    monkeypatch.setattr(leaderboard_budget, "MAX_READ_ROWS", 2)
    monkeypatch.setattr(leaderboard_budget.ReadBudget, "read", counted_read)
    result = await _save(client, benchmark, [str(tasks[0].task_id)], version)
    assert result.status_code == 200
    assert materialized <= leaderboard_budget.MAX_READ_ROWS
    monkeypatch.setattr(leaderboard_budget.ReadBudget, "read", original)
    assert result.json() == (await _settings(client, benchmark)).json()


async def test_settings_save_marks_benchmark_recently_updated(client, session, users):
    """A leaderboard edit updates the benchmark's visible modification timestamp."""
    from datetime import UTC, datetime

    benchmark, tasks = await _benchmark(session, 2)
    previous = datetime(2000, 1, 1, tzinfo=UTC)
    benchmark.updated_at = previous
    await session.flush()
    assert (await _save(client, benchmark, [str(tasks[0].task_id)])).status_code == 200
    await session.refresh(benchmark)
    assert benchmark.updated_at > previous


async def test_admin_can_read_and_update_another_owners_selection(
    client, session, users
):
    """Admins can manage settings while the benchmark retains its original owner."""
    benchmark, tasks = await _benchmark(session, 2)
    response = await _settings(client, benchmark, users["admin"])
    assert response.status_code == 200
    selected = [str(tasks[0].task_id)]
    result = await _save(
        client, benchmark, selected, response.json()["version"], users["admin"]
    )
    assert result.status_code == 200
    assert result.json()["task_ids"] == selected
    assert (await _settings(client, benchmark)).json()["task_ids"] == selected
    await session.refresh(benchmark)
    assert benchmark.owner_id == OWNER


async def test_large_historical_selection_uses_bounded_query_parameters(
    client, session, users
):
    """Large historical membership does not overflow SQL bind limits."""
    from uuid import UUID

    from ge_api.services.run_groups import retain_benchmark_snapshot

    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    await _trial(session, group, tasks[0], reward=0.4)
    members = {str(UUID(int=i + 1)): tasks[0].digest for i in range(32_767)}
    members[str(tasks[0].task_id)] = tasks[0].digest
    revision = await retain_benchmark_snapshot(session, benchmark.benchmark_id, members)
    response = await _read(client, benchmark, revision=revision)
    assert response.status_code == 200
    page = response.json()
    assert page["items"] == []
    assert page["incomplete"][0]["task_count"] == 32_768
    assert page["incomplete"][0]["covered_tasks"] == 1


@pytest.mark.parametrize("method", ["get", "put"])
@pytest.mark.parametrize(
    "bound", ["MAX_READ_ROWS", "MAX_READ_BYTES", "MAX_RESPONSE_BYTES"]
)
async def test_settings_capacity_refusals(
    client, session, users, monkeypatch, method, bound
):
    """Both settings endpoints refuse oversized reads and responses."""
    from ge_api import leaderboard_budget

    benchmark, tasks = await _benchmark(session, 2)
    version = (await _settings(client, benchmark)).json()["version"]
    monkeypatch.setattr(leaderboard_budget, bound, 0)
    response = (
        await _settings(client, benchmark)
        if method == "get"
        else await _save(client, benchmark, [str(tasks[0].task_id)], version)
    )
    assert response.status_code == 503
    assert "interactive leaderboard capacity" in response.json()["detail"]
    assert "retry-after" not in response.headers


async def test_run_group_tasks_complete_subset_rounds(client, session, users):
    """A nine-task launch can define its own leaderboard within a larger benchmark."""
    benchmark, tasks = await _benchmark(session, 20)
    group = await _launch(session, benchmark, tasks[:9], tasks)
    for task in tasks[:9]:
        await _trial(session, group, task, reward=0.4)
    assert not (await _read(client, benchmark)).json()["items"]
    response = await _save_source(client, benchmark, group)
    assert response.status_code == 200
    page = (await _read(client, benchmark)).json()
    assert len(page["items"]) == 1
    assert page["items"][0]["task_count"] == 9
    assert page["items"][0]["mean_score"] == pytest.approx(0.4)


async def _save_source(
    client, benchmark, group, *, ignore_versions=False, task_ids=None, user=OWNER
):
    """Choose a source and matching mode using the current concurrency token."""
    settings = (
        await client.get(
            f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/settings",
            headers=as_user(user),
            params={"source_group_id": str(group.group_id)},
        )
    ).json()
    source = next(
        (g for g in settings["run_groups"] if g["group_id"] == str(group.group_id)), {}
    )
    return await client.put(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/settings",
        headers=as_user(user),
        json={
            "version": settings["version"],
            "task_ids": task_ids,
            "source_group_id": str(group.group_id),
            "source_version": source.get("version"),
            "ignore_task_versions": ignore_versions,
        },
    )


async def test_any_version_pools_draft_revisions_and_preserves_history(
    client, session, users
):
    """Exact versions isolate attempts; Any version combines them."""
    from test_custom_benchmark_rounds_api import _slot_revision

    benchmark, tasks = await _benchmark(session, 1)
    original = await _launch(session, benchmark, tasks, tasks)
    await _trial(session, original, tasks[0], reward=0.2)
    revised = await _launch(session, benchmark, tasks, tasks)
    digest = await _slot_revision(session, revised, tasks[0])
    await _trial(session, revised, tasks[0], reward=1, digest=digest)
    response = await _save_source(client, benchmark, revised)
    assert response.status_code == 200
    assert (
        next(
            g
            for g in response.json()["run_groups"]
            if g["group_id"] == str(revised.group_id)
        )["tasks"][0]["task_digest"]
        == digest
    )
    exact = (await _read(client, benchmark)).json()
    assert exact["items"][0]["mean_score"] == 1
    assert exact["items"][0]["completed_rounds"] == 1
    assert not exact["ignore_task_versions"]
    assert (
        await _save_source(client, benchmark, revised, ignore_versions=True)
    ).status_code == 200
    combined = (await _read(client, benchmark)).json()
    assert combined["ignore_task_versions"]
    row = combined["items"][0]
    assert row["mean_score"] == pytest.approx(0.6)
    assert row["completed_rounds"] == 2
    assert row["pass_at_k"] == {"2": 1}
    assert {e["task_digest"] for e in row["evidence"]} == {digest, tasks[0].digest}
    assert (await _save_source(client, benchmark, revised)).status_code == 200
    historical = (await _read(client, benchmark, revision=combined["revision"])).json()
    assert historical["ignore_task_versions"]
    assert historical["items"][0]["mean_score"] == pytest.approx(0.6)


async def test_any_version_matches_published_versions_in_same_namespace(
    client, session, users
):
    """Published task IDs can change; equal names in other namespaces stay excluded."""
    from uuid import uuid4

    from test_custom_benchmark_rounds_api import _digest

    from ge_api.db.tables import Task

    benchmark, tasks = await _benchmark(session, 1)
    old = tasks[0]
    original = await _launch(session, benchmark, tasks, tasks)
    await _trial(session, original, old, reward=0.2)
    new = Task(
        task_id=uuid4(),
        org=old.org,
        name=old.name,
        version=2,
        digest=_digest("new-published"),
        archive_digest=_digest("new-archive"),
        contributor_id=OWNER,
        title=old.title,
    )
    session.add(new)
    await session.flush()
    old.superseded_by_task_id = new.task_id
    await session.flush()
    revised = await _launch(session, benchmark, [new], [new])
    await _trial(session, revised, new, reward=1)
    foreign = Task(
        org="other",
        name=old.name,
        version=1,
        digest=_digest("foreign-published"),
        archive_digest=_digest("foreign-archive"),
        contributor_id=OWNER,
        title=old.title,
    )
    session.add(foreign)
    await session.flush()
    other = await _launch(session, benchmark, [foreign], [foreign])
    await _trial(session, other, foreign, reward=0)
    assert (
        await _save_source(client, benchmark, revised, ignore_versions=True)
    ).status_code == 200
    row = (await _read(client, benchmark)).json()["items"][0]
    assert row["task_count"] == 1
    assert row["completed_rounds"] == 2
    assert row["mean_score"] == pytest.approx(0.6)
    assert {e["task_id"] for e in row["evidence"]} == {
        str(old.task_id),
        str(new.task_id),
    }
    combined = await _launch(session, benchmark, [old, new], [old, new])
    assert (
        await _save_source(client, benchmark, combined, ignore_versions=True)
    ).status_code == 200
    collapsed = (await _read(client, benchmark)).json()["items"][0]
    assert collapsed["task_count"] == 1
    assert collapsed["completed_rounds"] == 2
    assert collapsed["mean_score"] == pytest.approx(0.6)


async def test_group_sources_enforce_benchmark_and_private_evidence_access(
    client, session, users
):
    """A benchmark admin cannot select another owner's private run group."""
    from test_custom_benchmark_rounds_api import ADMIN

    benchmark, tasks = await _benchmark(session, 1)
    private = await _launch(session, benchmark, tasks, tasks)
    private.owner_only = True
    await session.flush()
    assert (await _settings(client, benchmark, ADMIN)).json()["run_groups"] == []
    assert (
        await _save_source(client, benchmark, private, user=ADMIN)
    ).status_code == 422
    outside, other_tasks = await _benchmark(session, 1)
    other = await _launch(session, outside, other_tasks, other_tasks)
    assert (await _save_source(client, benchmark, other)).status_code == 422
    assert (await _save_source(client, benchmark, private)).status_code == 200
    assert (await _read(client, benchmark, user=ADMIN)).json()["source_unavailable"]


async def test_private_group_selection_does_not_publish_snapshot_metadata(
    client, session, users
):
    """Saving a subset or wildcard comparison cannot expose hidden group task sets."""
    from test_custom_benchmark_rounds_api import ADMIN

    benchmark, tasks = await _benchmark(session, 3)
    private = await _launch(session, benchmark, tasks[:2], tasks)
    private.owner_only = True
    await session.flush()
    await _save_source(
        client,
        benchmark,
        private,
        ignore_versions=True,
        task_ids=[str(tasks[0].task_id)],
    )
    owner_page = (await _read(client, benchmark)).json()
    revision = owner_page["revision"]
    admin_settings = (await _settings(client, benchmark, ADMIN)).json()
    assert admin_settings["source_group_id"] is None
    assert (await _read(client, benchmark, user=ADMIN)).json()["source_unavailable"]
    await _save(client, benchmark, None)
    peer = (await _read(client, benchmark, user=ADMIN)).json()
    assert revision not in {r["digest"] for r in peer["revisions"]}
    assert (
        await _read(client, benchmark, user=ADMIN, revision=revision)
    ).status_code == 404


async def test_settings_load_only_requested_group_tasks(
    client, session, users, monkeypatch
):
    """Repeated launches cannot exhaust settings by duplicating every task list."""
    from ge_api import leaderboard_budget

    benchmark, tasks = await _benchmark(session, 3)
    groups = [await _launch(session, benchmark, tasks, tasks) for _ in range(6)]
    monkeypatch.setattr(leaderboard_budget, "MAX_READ_ROWS", 18)
    response = await _settings(client, benchmark)
    assert response.status_code == 200
    assert len(response.json()["run_groups"]) == 6
    assert sum(len(g["tasks"]) for g in response.json()["run_groups"]) == 0
    assert (await _save_source(client, benchmark, groups[0])).status_code == 200
    settings = (await _settings(client, benchmark)).json()
    assert sum(len(g["tasks"]) for g in settings["run_groups"]) == 3


async def test_deleted_source_requires_replacement_instead_of_empty_scores(
    client, session, users
):
    """Deleting a source refuses the current comparison without broadening its tasks."""
    from ge_api.db.tables import RunGroup, RunGroupTask

    benchmark, tasks = await _benchmark(session, 2)
    group = await _launch(session, benchmark, tasks[:1], tasks)
    await _save_source(client, benchmark, group)
    await session.execute(
        sa.delete(RunGroupTask).where(RunGroupTask.group_id == group.group_id)
    )
    await session.execute(
        sa.delete(RunGroup).where(RunGroup.group_id == group.group_id)
    )
    response = await _read(client, benchmark)
    assert response.status_code == 200
    assert response.json()["source_unavailable"]
    assert response.json()["items"] == []
    assert (await _settings(client, benchmark)).json()["source_unavailable"]
    assert (await _save(client, benchmark, None)).status_code == 200
    assert (await _read(client, benchmark)).status_code == 200


@pytest.mark.parametrize("mode", ["subset", "group", "any"])
async def test_explicit_task_sets_pool_proven_slots_without_full_snapshot(
    client, session, users, mode
):
    """Legacy slots fill selected tasks without inventing full membership."""
    from test_custom_benchmark_rounds_api import _group

    benchmark, tasks = await _benchmark(session, 3)
    group = await _group(session, benchmark, tasks[:2])
    for task in tasks[:2]:
        await _trial(session, group, task, reward=0.4)
    initial = (await _read(client, benchmark)).json()
    assert not initial["items"]
    assert initial["unresolved_group_ids"] == [str(group.group_id)]
    if mode == "subset":
        await _save(client, benchmark, [str(tasks[0].task_id)])
    else:
        await _save_source(
            client,
            benchmark,
            group,
            ignore_versions=mode == "any",
            task_ids=[str(tasks[0].task_id)],
        )
    selected = (await _read(client, benchmark)).json()
    assert selected["unresolved_group_ids"] == []
    assert selected["items"][0]["task_count"] == 1
    assert selected["items"][0]["mean_score"] == 0.4
    assert {e["task_id"] for e in selected["items"][0]["evidence"]} == {
        str(tasks[0].task_id)
    }
    await _save(client, benchmark, None)
    history = (await _read(client, benchmark, revision=selected["revision"])).json()
    assert history["items"][0]["mean_score"] == 0.4


async def test_new_source_versions_cannot_change_between_preview_and_save(
    client, session, users
):
    """A selected group's draft override cannot change unnoticed before saving."""
    from test_custom_benchmark_rounds_api import _slot_revision

    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    preview = (
        await client.get(
            f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/settings",
            headers=as_user(OWNER),
            params={"source_group_id": str(group.group_id)},
        )
    ).json()
    source = next(
        g for g in preview["run_groups"] if g["group_id"] == str(group.group_id)
    )
    await _slot_revision(session, group, tasks[0])
    response = await client.put(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/settings",
        headers=as_user(OWNER),
        json={
            "version": preview["version"],
            "task_ids": None,
            "source_group_id": str(group.group_id),
            "source_version": source.get("version"),
        },
    )
    assert response.status_code == 409


async def test_any_version_history_survives_representative_deletion(
    client, session, users
):
    """Retained families find surviving trials after the selected version is deleted."""
    from test_custom_benchmark_rounds_api import _digest

    from ge_api.db.tables import Task
    from ge_api.services.task_deletion import remove_version

    benchmark, tasks = await _benchmark(session, 1)
    old = tasks[0]
    new = Task(
        org=old.org,
        name=old.name,
        version=2,
        digest=_digest("survivor"),
        archive_digest=_digest("survivor-archive"),
        contributor_id=OWNER,
        title=old.title,
    )
    session.add(new)
    await session.flush()
    old.superseded_by_task_id = new.task_id
    await session.flush()
    source = await _launch(session, benchmark, [old], [old])
    survivor = await _launch(session, benchmark, [new], [new])
    await _trial(session, survivor, new, reward=0.7)
    await _save_source(client, benchmark, source, ignore_versions=True)
    revision = (await _read(client, benchmark)).json()["revision"]
    await _save(client, benchmark, None)
    await remove_version(session, old)
    await session.flush()
    page = await _read(client, benchmark, revision=revision)
    assert page.status_code == 200
    assert page.json()["items"][0]["mean_score"] == 0.7
    assert page.json()["ignore_task_versions"]


@pytest.mark.parametrize("archived", [False, True])
async def test_deleted_private_source_preserves_owner_history(
    client, session, users, archived
):
    """Owners retain deleted-source history without exposing it to peer admins."""
    from datetime import UTC, datetime

    from test_custom_benchmark_rounds_api import ADMIN

    from ge_api.db.tables import RunGroup, RunGroupTask

    benchmark, tasks = await _benchmark(session, 2)
    source = await _launch(session, benchmark, tasks[:1], tasks)
    source.owner_only = True
    await session.flush()
    await _save_source(client, benchmark, source, ignore_versions=True)
    revision = (await _read(client, benchmark)).json()["revision"]
    if archived:
        benchmark.archived_at = datetime.now(UTC)
    await session.execute(
        sa.delete(RunGroupTask).where(RunGroupTask.group_id == source.group_id)
    )
    await session.execute(
        sa.delete(RunGroup).where(RunGroup.group_id == source.group_id)
    )
    page = await _read(client, benchmark)
    assert page.status_code == 200
    assert page.json()["source_unavailable"]
    assert revision in {r["digest"] for r in page.json()["revisions"]}
    assert (await _read(client, benchmark, revision=revision)).status_code == 200
    assert (
        await _read(client, benchmark, user=ADMIN, revision=revision)
    ).status_code == 404


async def test_legacy_wildcard_snapshot_remains_readable(client, session, users):
    """Earlier wildcard documents still resolve through their retained task row."""
    from ge_api.services.run_groups import retain_benchmark_snapshot

    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    await _trial(session, group, tasks[0], reward=0.6)
    revision = await retain_benchmark_snapshot(
        session,
        benchmark.benchmark_id,
        {str(tasks[0].task_id): "*"},
        source_group_id=group.group_id,
    )
    page = await _read(client, benchmark, revision=revision)
    assert page.status_code == 200
    assert page.json()["ignore_task_versions"]
    assert page.json()["items"][0]["mean_score"] == 0.6


@pytest.mark.parametrize("private_first", [False, True])
async def test_public_selection_reuse_does_not_disclose_private_evidence(
    client, session, users, private_first
):
    """Publicly selected task rules stay readable without disclosing private runs."""
    from test_custom_benchmark_rounds_api import ADMIN

    benchmark, tasks = await _benchmark(session, 2)
    group = await _launch(session, benchmark, tasks[:1], tasks)
    group.owner_only = True
    await session.flush()
    await _trial(session, group, tasks[0], reward=1)
    chosen = [str(tasks[0].task_id)]
    if private_first:
        await _save_source(client, benchmark, group, task_ids=chosen)
        revision = (await _read(client, benchmark)).json()["revision"]
        assert (
            await _read(client, benchmark, user=ADMIN, revision=revision)
        ).status_code == 404
        await _save(client, benchmark, chosen)
    else:
        await _save(client, benchmark, chosen)
        revision = (await _read(client, benchmark)).json()["revision"]
        assert (
            await _read(client, benchmark, user=ADMIN, revision=revision)
        ).status_code == 200
        await _save_source(client, benchmark, group, task_ids=chosen)
    page = await _read(client, benchmark, user=ADMIN, revision=revision)
    assert page.status_code == 200
    assert page.json()["items"] == []
    assert page.json()["incomplete"] == []
    assert str(group.group_id) not in page.text
    assert (
        next(r for r in page.json()["revisions"] if r["digest"] == revision)[
            "task_count"
        ]
        == 1
    )


@pytest.mark.parametrize("launch_first", [False, True])
async def test_source_less_comparison_reuses_private_launch_history(
    client, session, users, launch_first
):
    """Independent current selections stay readable regardless of launch reuse order."""
    from test_custom_benchmark_rounds_api import ADMIN

    benchmark, tasks = await _benchmark(session, 2)
    if not launch_first:
        await _save(client, benchmark, None)
    private = await _launch(session, benchmark, tasks, tasks)
    private.owner_only = True
    await session.flush()
    await _save(client, benchmark, None)
    revision = (await _read(client, benchmark)).json()["revision"]
    await session.execute(
        sa.delete(CustomBenchmarkTask).where(
            CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id,
            CustomBenchmarkTask.task_id == tasks[1].task_id,
        )
    )
    page = await _read(client, benchmark, user=ADMIN, revision=revision)
    assert page.status_code == 200
    assert page.json()["items"] == []
    assert str(private.group_id) not in page.text
    assert (
        next(r for r in page.json()["revisions"] if r["digest"] == revision)[
            "task_count"
        ]
        == 2
    )


@pytest.mark.parametrize("ignore_versions", [False, True])
async def test_membership_matching_uses_keyed_joins(
    client, session, users, monkeypatch, ignore_versions
):
    """Trial matching never pairs every selected task with every eligible trial."""
    from ge_api.leaderboard_budget import ReadBudget

    benchmark, tasks = await _benchmark(session, 2)
    group = await _launch(session, benchmark, tasks, tasks)
    expected = set()
    for task, score in zip(tasks, [0.2, 0.8], strict=True):
        _, trial = await _trial(session, group, task, reward=score)
        expected.add((str(task.task_id), str(trial.trial_id), score, 1, True))
    await _save_source(client, benchmark, group, ignore_versions=ignore_versions)
    original = ReadBudget.read
    matching = []

    async def inspect_matching(self, db, statement):
        """Inspect only the aggregation query before its budget wrapper adds a join."""
        if "leaderboard_task_id" in statement.selected_columns:
            matching.append(str(statement))
        return await original(self, db, statement)

    monkeypatch.setattr(ReadBudget, "read", inspect_matching)
    page = await _read(client, benchmark)
    assert page.status_code == 200
    row = page.json()["items"][0]
    assert row["mean_score"] == 0.5
    assert row["completed_rounds"] == 1
    assert row["covered_tasks"] == row["task_count"] == 2
    assert len(row["evidence"]) == 2
    assert {
        (e["task_id"], e["trial_id"], e["score"], e["round_number"], e["included"])
        for e in row["evidence"]
    } == expected
    assert matching
    assert all(" ON true" not in sql for sql in matching)
    assert all(" OR " not in sql.rsplit("JOIN jsonb_each", 1)[-1] for sql in matching)
