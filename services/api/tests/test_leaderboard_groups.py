"""Saved group comparisons preserve eligibility, independent scoring and provenance."""

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from custom_benchmark_rounds_api_support import (
    OWNER,
    STRANGER,
    _benchmark,
    _replaced_slot,
    _slot_revision,
    _trial,
)
from leaderboard_groups_support import (
    comparison_document,
    seed_comparison_evidence,
    store_groups,
    stored_groups,
)
from test_custom_benchmark_leaderboard import _launch, _read

from ge_api.db.tables import CustomBenchmarkTask, LeaderboardGroup
from ge_api.schemas import LeaderboardComparisonGroup
from ge_api.services import custom_benchmark_leaderboard
from ge_api.services.analyze_rebuild import rebuild_all_marked
from ge_api.testing import (
    as_user,
    drain_score_queue,
    statement_log,
    status_read_first,
    worker_sessions,
)


async def _settings(client, benchmark):
    """Read the owner's saved-group document."""
    response = await client.get(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/groups",
        headers=as_user(OWNER),
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _save(client, benchmark, settings, group):
    """Append an explicit group while retaining the original comparison."""
    return await client.put(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/groups",
        headers=as_user(OWNER),
        json={"version": settings["version"], "groups": [*settings["groups"], group]},
    )


async def _preview(client, benchmark, group):
    """Preview one comparison without changing its saved settings."""
    response = await client.post(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/groups/preview",
        headers=as_user(OWNER),
        json=group,
    )
    assert response.status_code == 200, response.text
    return response.json()


async def test_a_removed_member_leaves_saved_groups_and_their_picker(
    client, session, users
):
    """A member the owner removes stops counting in a saved group and is no longer
    offered, though it still has runs in the benchmark's run groups."""
    benchmark, versions, _runs = await seed_comparison_evidence(session)
    kept = versions[1][0]
    family = {
        str(t.task_id) for ts in versions.values() for t in ts if t.name == kept.name
    }
    settings = await _settings(client, benchmark)
    group = comparison_document(settings)
    assert (await _save(client, benchmark, settings, group)).status_code == 200
    response = await client.put(
        f"/custom-benchmarks/{benchmark.benchmark_id}/tasks",
        headers=as_user(OWNER),
        json={
            "task_ids": [str(kept.task_id)],
            "expected_task_ids": [str(t.task_id) for t in versions[1]],
        },
    )
    assert response.status_code == 200, response.text
    # The member change marked the group's stored page; the worker rebuilds it.
    await rebuild_all_marked(worker_sessions(session))
    current = await _settings(client, benchmark)
    assert {task["task_name"] for task in current["tasks"]} == {kept.name}
    saved = next(g for g in current["groups"] if g["group_id"] == group["group_id"])
    assert saved["unavailable"] is False
    assert len(saved["task_ids"]) == 1 and str(saved["task_ids"][0]) in family
    page = await _read(client, benchmark, group_id=group["group_id"])
    assert page.status_code == 200, page.text
    evidence = {e["task_id"] for row in page.json()["items"] for e in row["evidence"]}
    assert evidence and evidence <= family


async def test_the_picker_keeps_member_order_beside_a_saved_group(
    client, session, users
):
    """The task picker lists families in the benchmark's member order, also when a
    saved group names only the last member."""
    benchmark, versions, _runs = await seed_comparison_evidence(session, task_count=3)
    settings = await _settings(client, benchmark)
    last = [t["task_id"] for t in settings["tasks"]][-1:]
    group = comparison_document(settings, task_ids=last)
    assert (await _save(client, benchmark, settings, group)).status_code == 200
    current = await _settings(client, benchmark)
    assert [t["task_name"] for t in current["tasks"]] == [t.name for t in versions[1]]


async def test_combined_allowed_values_preserve_reasoning_and_original_evidence(
    client, session, users
):
    """Combine allowed harnesses while preserving reasoning and provenance."""
    benchmark, versions, runs = await seed_comparison_evidence(session)
    before = (await _read(client, benchmark)).json()
    settings = await _settings(client, benchmark)
    group = comparison_document(settings)
    response = await _save(client, benchmark, settings, group)
    assert response.status_code == 200, response.text
    stored = await _read(client, benchmark, group_id=settings["groups"][0]["group_id"])
    # The group's stored page, which says when it was calculated; `before` is live.
    assert stored.json()["computed_at"] is not None
    assert {**stored.json(), "computed_at": None} == before
    page = (await _read(client, benchmark, group_id=group["group_id"])).json()
    assert len(page["partitions"]) == 1
    assert page["total"] == 2
    by_reason = {r["configuration"]["reasoning_effort"]: r for r in page["items"]}
    high = by_reason["high"]
    assert high["completed_rounds"] == 3
    assert high["mean_score"] == pytest.approx((0.2 + 0.8 + 0.6) / 3)
    assert high["configuration"]["harness"].startswith("Mixed")
    assert len(high["original_configurations"]) == 3
    assert all(
        "credential_source" not in v and "environment" not in v
        for v in high["original_configurations"]
    )
    assert {e["task_id"] for e in high["evidence"]} == {
        str(t.task_id) for ts in (versions[1], versions[2]) for t in ts
    }
    assert all(e["configuration_id"] for e in high["evidence"])
    assert page["exclusions"]["Task version outside range"] == 2
    assert (await _read(client, benchmark, group_id=str(uuid4()))).status_code == 404
    assert (
        await _read(
            client, benchmark, group_id=group["group_id"], partition_id="unknown"
        )
    ).status_code == 404


async def test_a_slot_replacement_counts_in_a_saved_group(client, session, users):
    """A saved group pools a replacement's graded trial with its launch's tasks."""
    benchmark, tasks = await _benchmark(session, 2)
    group = await _launch(session, benchmark, tasks, tasks)
    await _trial(session, group, tasks[0], reward=1)
    replaced = await _replaced_slot(session, group, tasks[1], reward=0)
    settings = await _settings(client, benchmark)
    page = await _preview(
        client,
        benchmark,
        comparison_document(
            settings, task_version_to=1, harness_versions={"codex": ["1.0.0"]}
        ),
    )
    assert page["incomplete"] == []
    row = page["items"][0]
    assert row["covered_tasks"] == 2 and row["completed_rounds"] == 1
    assert str(replaced.trial_id) in {e["trial_id"] for e in row["evidence"]}


async def test_task_versions_stay_separate_while_harness_versions_combine(
    client, session, users
):
    """Retain task revision partitions while pooling allowed harness versions."""
    benchmark, _, _ = await seed_comparison_evidence(session)
    settings = await _settings(client, benchmark)
    group = comparison_document(
        settings, task_versions="separate", harness_version_mode="separate"
    )
    page = await _preview(client, benchmark, group)
    assert len(page["partitions"]) == 3
    assert all(p["covered_tasks"] == 2 for p in page["partitions"])
    assert sorted(p["eligible_trials"] for p in page["partitions"]) == [2, 2, 4]
    assert (await _settings(client, benchmark))["groups"] == settings["groups"]


async def test_explicit_runs_future_allowed_runs_and_fixed_boundaries(
    client, session, users
):
    """Accept future allowed runs while keeping version boundaries fixed."""
    benchmark, versions, runs = await seed_comparison_evidence(session)
    settings = await _settings(client, benchmark)
    group = comparison_document(settings, run_group_ids=[str(runs[1].group_id)])
    page = await _preview(client, benchmark, group)
    assert page["items"][0]["mean_score"] == pytest.approx(0.8)
    assert page["items"][0]["pass_at_k"] == {"1": 0.0}
    assert len(page["partitions"][0]["run_group_ids"]) == 1
    group["run_group_ids"] = None
    additional = await _launch(session, benchmark, versions[2], versions[2])
    for task in versions[2]:
        await _trial(session, additional, task, reward=1)
    response = await _save(client, benchmark, settings, group)
    assert response.status_code == 200, response.text
    page = (await _read(client, benchmark, group_id=group["group_id"])).json()
    assert len(page["partitions"][0]["run_group_ids"]) == 5
    assert page["exclusions"]["Task version outside range"] == 2


async def test_group_conflicts_archival_and_access_controls(client, session, users):
    """Reject stale saves, foreign principals and writes to archived benchmarks."""
    benchmark, _, _ = await seed_comparison_evidence(session)
    settings = await _settings(client, benchmark)
    group = comparison_document(settings)
    assert (await _save(client, benchmark, settings, group)).status_code == 200
    assert (
        await _save(client, benchmark, settings, {**group, "name": "Stale"})
    ).status_code == 409
    url = f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/groups"
    assert (await client.get(url, headers=as_user(STRANGER))).status_code == 404
    assert (
        await client.post(url + "/preview", headers=as_user(STRANGER), json=group)
    ).status_code == 404
    settings = await _settings(client, benchmark)
    benchmark.archived_at = benchmark.created_at
    await session.flush()
    assert (
        await _save(
            client,
            benchmark,
            settings,
            {**group, "group_id": str(uuid4()), "name": "Archived"},
        )
    ).status_code == 409


async def test_a_save_rewrites_the_list_in_its_order_and_drops_removed_groups(
    client, session, users
):
    """A whole-list save keeps its order, renames a kept group in place and deletes the
    groups it leaves out; each read follows the stored rows."""
    benchmark, _, _ = await seed_comparison_evidence(session)
    settings = await _settings(client, benchmark)
    first = comparison_document(settings, name="First")
    assert (await _save(client, benchmark, settings, first)).status_code == 200
    settings = await _settings(client, benchmark)
    second = comparison_document(settings, name="Second")
    assert (await _save(client, benchmark, settings, second)).status_code == 200
    settings = await _settings(client, benchmark)
    kept = next(g for g in settings["groups"] if g["group_id"] == first["group_id"])
    response = await client.put(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/groups",
        headers=as_user(OWNER),
        json={
            "version": settings["version"],
            "groups": [second, {**kept, "name": "Renamed"}],
        },
    )
    assert response.status_code == 200, response.text
    assert [g["name"] for g in response.json()["groups"]] == ["Second", "Renamed"]
    stored = await stored_groups(session, benchmark)
    assert [g["group_id"] for g in stored] == [second["group_id"], first["group_id"]]
    rows = await session.scalars(
        sa.select(LeaderboardGroup.position).where(
            LeaderboardGroup.custom_benchmark_id == benchmark.benchmark_id
        )
    )
    assert sorted(rows) == [0, 1]


async def test_deleting_a_benchmark_deletes_its_saved_groups(session, users):
    """Saved group rows go with their benchmark, as the benchmark delete removes it."""
    benchmark, tasks = await _benchmark(session, 1)
    await store_groups(
        session,
        benchmark,
        [
            LeaderboardComparisonGroup(
                group_id=uuid4(),
                name="Saved",
                task_ids=[tasks[0].task_id],
                harness_versions={"codex": ["1.0.0"]},
            ).model_dump(mode="json")
        ],
    )
    benchmark_id = benchmark.benchmark_id
    await session.delete(benchmark)
    await session.flush()
    left = await session.scalar(
        sa.select(sa.func.count())
        .select_from(LeaderboardGroup)
        .where(LeaderboardGroup.custom_benchmark_id == benchmark_id)
    )
    assert left == 0


async def test_saved_family_survives_current_membership_version_change(
    client, session, users
):
    """Keep saved representative IDs stable when current tasks move to new versions."""
    benchmark, versions, _ = await seed_comparison_evidence(session)
    settings = await _settings(client, benchmark)
    group = comparison_document(settings)
    assert (await _save(client, benchmark, settings, group)).status_code == 200
    for old, new in zip(versions[1], versions[4], strict=True):
        await session.execute(
            sa.update(CustomBenchmarkTask)
            .where(
                CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id,
                CustomBenchmarkTask.task_id == old.task_id,
            )
            .values(task_id=new.task_id, task_digest=new.digest)
        )
    current = await _settings(client, benchmark)
    assert set(group["task_ids"]) <= {t["task_id"] for t in current["tasks"]}
    response = await client.put(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/groups",
        headers=as_user(OWNER),
        json={
            "version": current["version"],
            "groups": [
                {**g, "name": "Renamed"} if g["group_id"] == group["group_id"] else g
                for g in current["groups"]
            ],
        },
    )
    assert response.status_code == 200, response.text


async def test_version_partitions_use_full_snapshot_and_execution_overrides(
    client, session, users
):
    """Share full subset proof and separate an executed draft override."""
    benchmark, versions, _ = await seed_comparison_evidence(session)
    settings = await _settings(client, benchmark)
    ids = []
    for task in versions[1]:
        run = await _launch(session, benchmark, [task], versions[1])
        ids.append(str(run.group_id))
        await _trial(session, run, task)
    group = comparison_document(settings, run_group_ids=ids, task_versions="separate")
    page = await _preview(client, benchmark, group)
    assert len(page["partitions"]) == 1
    assert page["items"][0]["completed_rounds"] == 1
    draft_run = await _launch(session, benchmark, versions[1], versions[1])
    digest = await _slot_revision(session, draft_run, versions[1][0])
    for index, task in enumerate(versions[1]):
        await _trial(session, draft_run, task, digest=digest if index == 0 else None)
    group["run_group_ids"].append(str(draft_run.group_id))
    page = await _preview(client, benchmark, group)
    assert len(page["partitions"]) == 2


async def test_hidden_runs_mask_group_choices_and_refuse_partial_rankings(
    client, session, users
):
    """A peer admin cannot read private saved source IDs or rank a shrunken task set."""
    from custom_benchmark_rounds_api_support import ADMIN

    benchmark, versions, runs = await seed_comparison_evidence(session)
    settings = await _settings(client, benchmark)
    group = comparison_document(
        settings,
        task_ids=[str(t.task_id) for t in versions[1]],
        run_group_ids=[str(runs[0].group_id)],
        harness_models={"codex": {"1.0.0": [["openai", "model-a"]]}},
    )
    assert (await _save(client, benchmark, settings, group)).status_code == 200
    runs[0].owner_only = True
    await session.flush()
    response = await client.get(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/groups",
        headers=as_user(ADMIN),
    )
    assert response.status_code == 200, response.text
    hidden = next(
        g for g in response.json()["groups"] if g["group_id"] == group["group_id"]
    )
    assert hidden["unavailable"] is True
    assert hidden["run_group_ids"] == []
    assert "harness_models" not in hidden
    assert str(runs[0].group_id) not in response.text
    response = await _read(client, benchmark, user=ADMIN, group_id=group["group_id"])
    assert response.status_code == 404
    assert "unavailable" in response.text


async def test_invalid_ranges_and_foreign_choices_are_rejected(client, session, users):
    """Preview and saves enforce the same ownership and allowed-value rules."""
    benchmark, _, _ = await seed_comparison_evidence(session)
    settings = await _settings(client, benchmark)
    for patch in (
        {"task_version_from": 3, "task_version_to": 1},
        {"task_ids": [str(uuid4())]},
        {"run_group_ids": [str(uuid4())]},
        {"harness_versions": {"codex": []}},
        {"harness_models": {"codex": {"1.0.0": []}}},
        {"harness_models": {"codex": {"1.0.0": [["openai", "never-run"]]}}},
        {"harnesses": "invalid"},
        {"harness_version_mode": "invalid"},
    ):
        group = comparison_document(settings, **patch)
        assert (await _save(client, benchmark, settings, group)).status_code == 422
        response = await client.post(
            f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/groups/preview",
            headers=as_user(OWNER),
            json=group,
        )
        assert response.status_code == 422


async def test_retry_roots_pool_across_frozen_settings_without_double_counting(
    client, session, users
):
    """Pool chosen model samples while counting each retry root only once."""
    from ge_api.services.run_groups import canonical_run_group_digest

    benchmark, versions, runs = await seed_comparison_evidence(session)
    settings = await _settings(client, benchmark)
    run = await _launch(session, benchmark, versions[1], versions[1])
    for task in versions[1]:
        failed, _ = await _trial(session, run, task, reward=None, failed=True)
        await _trial(session, run, task, reward=1, retry_of=failed, member=False)
        _, frozen = await _trial(session, run, task, reward=0.5)
        frozen.evaluation_config = {
            **frozen.evaluation_config,
            "model_parameters": {"temperature": 0.9},
        }
        frozen.evaluation_config_digest = canonical_run_group_digest(
            frozen.evaluation_config
        )
    await session.flush()
    group = comparison_document(settings, run_group_ids=[str(run.group_id)])
    page = await _preview(client, benchmark, group)
    assert page["total"] == 1
    row = page["items"][0]
    assert row["mean_score"] == pytest.approx(0.75)
    assert row["completed_rounds"] == 2
    assert row["pass_at_k"] == {"1": 0.5, "2": 1.0}
    assert len(row["evidence"]) == 4
    assert len(row["original_configurations"]) == 2


async def test_unlaunched_representative_survives_a_visible_new_version(
    client, session, users
):
    """Retain family availability when an unlaunched version leaves."""
    from custom_benchmark_rounds_api_support import _benchmark, _digest

    from ge_api.db.tables import Task

    benchmark, tasks = await _benchmark(session, 1)
    old = tasks[0]
    new = Task(
        org=old.org,
        name=old.name,
        version=2,
        digest=_digest("new-family-version"),
        archive_digest=_digest("new-family-archive"),
        contributor_id=old.contributor_id,
        title=old.title,
    )
    session.add(new)
    await session.flush()
    run = await _launch(session, benchmark, [new], [new])
    await _trial(session, run, new)
    settings = await _settings(client, benchmark)
    group = comparison_document(settings, harness_versions={"codex": ["1.0.0"]})
    assert (await _save(client, benchmark, settings, group)).status_code == 200
    await session.execute(
        sa.update(CustomBenchmarkTask)
        .where(CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id)
        .values(task_id=new.task_id, task_digest=new.digest)
    )
    from ge_api.services.task_deletion import remove_version

    await remove_version(session, old)
    await session.flush()
    current = await _settings(client, benchmark)
    assert (
        next(g for g in current["groups"] if g["group_id"] == group["group_id"])[
            "unavailable"
        ]
        is False
    )
    assert (await _read(client, benchmark, group_id=group["group_id"])).json()["items"][
        0
    ]["task_count"] == 1
    edited = [
        {**g, "name": "Still editable"} if g["group_id"] == group["group_id"] else g
        for g in current["groups"]
    ]
    response = await client.put(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/groups",
        headers=as_user(OWNER),
        json={"version": current["version"], "groups": edited},
    )
    assert response.status_code == 200, response.text
    assert any(t["task_id"] == str(old.task_id) for t in response.json()["tasks"])


async def test_saved_allow_lists_exclude_new_harness_versions_and_task_families(
    client, session, users
):
    """Future runs cannot broaden saved harness, version or task-family selections."""
    from ge_api.services.run_groups import canonical_run_group_digest

    benchmark, versions, _ = await seed_comparison_evidence(session)
    settings = await _settings(client, benchmark)
    group = comparison_document(
        settings,
        task_ids=[str(versions[1][0].task_id)],
        harness_versions={"codex": ["2.0.0"]},
    )
    assert (await _save(client, benchmark, settings, group)).status_code == 200
    before = (await _read(client, benchmark, group_id=group["group_id"])).json()
    for harness, version in (("codex", "9.9.9"), ("goose", "1.0.0")):
        run = await _launch(session, benchmark, versions[2], versions[2])
        for task in versions[2]:
            _, trial = await _trial(session, run, task, reward=1)
            trial.evaluation_config = {
                **trial.evaluation_config,
                "harness": harness,
                "harness_version": version,
            }
            trial.evaluation_config_digest = canonical_run_group_digest(
                trial.evaluation_config
            )
    await session.flush()
    after = (await _read(client, benchmark, group_id=group["group_id"])).json()
    assert after["items"] == before["items"]
    assert {r["mean_score"] for r in after["items"]} == {0.8, 0.4}
    assert after["exclusions"]["Harness version not allowed"] == 2
    assert after["exclusions"]["Harness not allowed"] == 2
    assert after["exclusions"]["Task family not selected"] == 7


def test_a_group_without_model_lists_dumps_as_production_stored_it():
    """A stored definition in production's shape (its 13 keys, no model list) dumps
    back unchanged, so its board revision and settings token keep their digests."""
    import json

    stored = {
        "group_id": "6b1c9f2e-3d4a-4b5c-8d6e-7f8091a2b3c4",
        "name": "Group 2",
        "legacy": False,
        "unavailable": False,
        "task_ids": ["5cf75a90-8893-4bd4-9934-4e3fdedabe7d"],
        "run_group_ids": None,
        "task_version_from": 1,
        "task_version_to": 2,
        "harness_versions": {
            "claude-code": ["2.1.296", "2.1.299"],
            "codex": ["0.162.1", "0.163.0"],
        },
        "task_versions": "combine",
        "harnesses": "combine",
        "harness_version_mode": "combine",
        "task_families": {
            "5cf75a90-8893-4bd4-9934-4e3fdedabe7d": ["code-review-team", "ge-d02"]
        },
    }
    expected = {k: v for k, v in stored.items() if k != "task_families"}
    group = LeaderboardComparisonGroup.model_validate(stored)
    assert group.model_dump(mode="json") == expected
    assert json.loads(group.model_dump_json()) == expected
    listed = {"codex": {"0.162.1": [["openrouter", "anthropic/claude-haiku-5.5"]]}}
    dumped = LeaderboardComparisonGroup.model_validate(
        {**expected, "harness_models": listed}
    ).model_dump(mode="json")
    assert dumped == {**expected, "harness_models": listed}


async def test_model_lists_are_saved_per_harness_version(client, session, users):
    """A saved list reads back as saved; a list for a version the group does not allow
    is dropped, and a repeated model is stored once."""
    benchmark, _, _ = await seed_comparison_evidence(session)
    settings = await _settings(client, benchmark)
    pair = ["openai", "model-a"]
    group = comparison_document(
        settings, harness_models={"codex": {"2.0.0": [pair, pair], "3.0.0": [pair]}}
    )
    assert (await _save(client, benchmark, settings, group)).status_code == 200
    saved = next(
        g
        for g in (await _settings(client, benchmark))["groups"]
        if g["group_id"] == group["group_id"]
    )
    assert saved["harness_models"] == {"codex": {"2.0.0": [pair]}}


async def test_a_model_list_counts_only_its_models(client, session, users):
    """Covers AE1 and AE2: a list for Codex 2.0.0 keeps that version's other model out
    as "Model not allowed", and a group without a list counts every model."""
    from ge_api.services.run_groups import canonical_run_group_digest

    benchmark, versions, _ = await seed_comparison_evidence(session)
    run = await _launch(session, benchmark, versions[2], versions[2])
    for task in versions[2]:
        _, trial = await _trial(
            session, run, task, reward=1, model="anthropic/claude-haiku-5.5"
        )
        trial.evaluation_config = {
            **trial.evaluation_config,
            "model_provider": "openrouter",
            "harness_version": "2.0.0",
        }
        trial.evaluation_config_digest = canonical_run_group_digest(
            {k: v for k, v in trial.evaluation_config.items() if k != "judge"}
        )
    await session.flush()
    settings = await _settings(client, benchmark)
    assert settings["harness_models"]["codex"]["2.0.0"] == [
        ["openai", "model-a"],
        ["openrouter", "anthropic/claude-haiku-5.5"],
    ]
    listed = comparison_document(
        settings, harness_models={"codex": {"2.0.0": [["openai", "model-a"]]}}
    )
    assert (await _save(client, benchmark, settings, listed)).status_code == 200
    settings = await _settings(client, benchmark)
    every = comparison_document(settings, name="Group 3")
    assert (await _save(client, benchmark, settings, every)).status_code == 200
    page = (await _read(client, benchmark, group_id=listed["group_id"])).json()
    assert {r["configuration"]["model_name"] for r in page["items"]} == {"model-a"}
    assert page["exclusions"]["Model not allowed"] == 2
    page = (await _read(client, benchmark, group_id=every["group_id"])).json()
    assert {r["configuration"]["model_name"] for r in page["items"]} == {
        "model-a",
        "anthropic/claude-haiku-5.5",
    }
    assert "Model not allowed" not in page["exclusions"]


async def test_group_names_and_legacy_filters_preserve_navigation_and_compatibility(
    client, session, users
):
    """Keep group choices unambiguous and legacy filters effective."""
    benchmark, _, _ = await seed_comparison_evidence(session)
    settings = await _settings(client, benchmark)
    assert (
        await _save(
            client, benchmark, settings, comparison_document(settings, name="gRoUp 1")
        )
    ).status_code == 422
    assert (
        await _save(
            client,
            benchmark,
            settings,
            comparison_document(settings, group_id=settings["groups"][0]["group_id"]),
        )
    ).status_code == 422
    legacy = {**settings["groups"][0], "name": "Edited legacy", "task_version_to": 3}
    response = await client.put(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/groups",
        headers=as_user(OWNER),
        json={"version": settings["version"], "groups": [legacy]},
    )
    assert response.status_code == 422
    assert "preserve their original settings" in response.text


async def test_comparison_group_count_and_names_have_no_unmeasured_size_caps(
    client, session, users
):
    """Owners can save more than one hundred groups with descriptive names."""
    benchmark, _, _ = await seed_comparison_evidence(session)
    settings = await _settings(client, benchmark)
    groups = [
        comparison_document(settings, name=f"Group {index} " + "x" * 101)
        for index in range(101)
    ]
    response = await client.put(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/groups",
        headers=as_user(OWNER),
        json={"version": settings["version"], "groups": [*settings["groups"], *groups]},
    )
    assert response.status_code == 200, response.text
    assert len(response.json()["groups"]) == 102


async def test_internal_family_identity_is_server_derived_and_visibility_bound(
    client, session, users
):
    """Ignore forged family metadata and mask a group whose families all left the
    benchmark."""
    benchmark, versions, runs = await seed_comparison_evidence(session)
    settings = await _settings(client, benchmark)
    group = comparison_document(settings)
    group["task_families"] = {group["task_ids"][0]: ["forged", "hidden"]}
    assert (await _save(client, benchmark, settings, group)).status_code == 200
    await session.refresh(benchmark)
    stored = next(
        g
        for g in await stored_groups(session, benchmark)
        if g["group_id"] == group["group_id"]
    )
    assert stored["task_families"][group["task_ids"][0]] == [
        versions[1][0].org,
        versions[1][0].name,
    ]
    await session.execute(
        sa.delete(CustomBenchmarkTask).where(
            CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id
        )
    )
    for run in runs:
        run.owner_only = True
    await session.flush()
    from custom_benchmark_rounds_api_support import ADMIN

    response = await client.get(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/groups",
        headers=as_user(ADMIN),
    )
    hidden = next(
        g for g in response.json()["groups"] if g["group_id"] == group["group_id"]
    )
    assert hidden["unavailable"] is True
    assert hidden["task_ids"] == []
    assert "task_families" not in response.text
    result = await _read(client, benchmark, user=ADMIN, group_id=group["group_id"])
    assert result.status_code == 404
    assert "unavailable" in result.text


async def test_private_execution_variants_pool_with_public_provenance(
    client, session, users
):
    """Pool private execution variants and retain each original configuration ID."""
    from ge_api.services.evaluation_config import public_evaluation_configuration_digest
    from ge_api.services.run_groups import canonical_run_group_digest

    benchmark, versions, runs = await seed_comparison_evidence(session)
    other = await _launch(session, benchmark, versions[1], versions[1])
    for task in versions[1]:
        _, trial = await _trial(session, other, task)
        trial.evaluation_config = {
            **trial.evaluation_config,
            "environment": {"lane": "different-private-lane"},
        }
        trial.evaluation_config_digest = canonical_run_group_digest(
            trial.evaluation_config
        )
    await session.flush()
    settings = await _settings(client, benchmark)
    group = comparison_document(
        settings, run_group_ids=[str(runs[0].group_id), str(other.group_id)]
    )
    page = await _preview(client, benchmark, group)
    assert page["total"] == 1
    row = page["items"][0]
    assert row["completed_rounds"] == 2
    assert (
        len(
            {
                original["configuration_id"]
                for original in row["original_configurations"]
            }
        )
        == 2
    )
    assert {evidence["configuration_id"] for evidence in row["evidence"]} == {
        original["configuration_id"] for original in row["original_configurations"]
    }
    assert all(
        "environment" not in original for original in row["original_configurations"]
    )
    mixed = await _preview(client, benchmark, comparison_document(settings))
    config = next(
        row["configuration"]
        for row in mixed["items"]
        if row["configuration"]["harness"].startswith("Mixed")
    )
    public = {k: v for k, v in config.items() if k not in {"digest", "judges"}}
    public = {
        k: v
        for k, v in public.items()
        if k not in {"model_parameters", "model_load_settings"} or v
    }
    assert config["digest"] == public_evaluation_configuration_digest(public)


@pytest.mark.parametrize("legacy", [False, True])
async def test_group_names_share_benchmark_name_limit(client, session, users, legacy):
    """Reject oversized names for both legacy and explicit saved groups."""
    benchmark, _, _ = await seed_comparison_evidence(session)
    settings = await _settings(client, benchmark)
    group = (
        {**settings["groups"][0], "name": "x" * 201}
        if legacy
        else comparison_document(settings, name="x" * 201)
    )
    response = await client.put(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/groups",
        headers=as_user(OWNER),
        json={"version": settings["version"], "groups": [group]},
    )
    assert response.status_code == 422


async def test_failed_group_response_rolls_back_settings(
    client, session, users, monkeypatch, api_app
):
    """A save whose response fails leaves settings unchanged."""
    from contextlib import asynccontextmanager

    from ge_api.deps import get_session
    from ge_api.routers import custom_benchmarks

    benchmark, _, _ = await seed_comparison_evidence(session)
    before = await _settings(client, benchmark)
    await session.commit()

    @asynccontextmanager
    async def request_session():
        """Exercise production commit/rollback handling inside fixture isolation."""
        yield session

    monkeypatch.setattr(api_app.state, "sessionmaker", request_session, raising=False)
    monkeypatch.delitem(api_app.dependency_overrides, get_session)
    benchmark_id = benchmark.benchmark_id

    def expire(_page):
        """Fail after the write, as a serialization error does."""
        raise RuntimeError("response failed")

    with monkeypatch.context() as failing:
        failing.setattr(custom_benchmarks, "leaderboard_response", expire)
        with pytest.raises(RuntimeError, match="response failed"):
            await _save(client, benchmark, before, comparison_document(before))
    response = await client.get(
        f"/custom-benchmarks/{benchmark_id}/leaderboard/groups", headers=as_user(OWNER)
    )
    assert response.status_code == 200, response.text
    assert response.json() == before


async def test_revoked_task_share_removes_choices_and_saved_family_access(
    client, session, users
):
    """Revocation removes a member's choice and its saved family access."""
    from custom_benchmark_rounds_api_support import _benchmark

    from ge_api.db.tables import TaskShare
    from ge_core.models.task import TaskVisibility

    benchmark, tasks = await _benchmark(session, 1)
    task = tasks[0]
    task.contributor_id = STRANGER
    task.visibility = TaskVisibility.SHARED
    session.add(TaskShare(task_id=task.task_id, user_id=OWNER, granted_by=STRANGER))
    run = await _launch(session, benchmark, tasks, tasks)
    await _trial(session, run, task)
    await session.flush()
    settings = await _settings(client, benchmark)
    group = comparison_document(settings, harness_versions={"codex": ["1.0.0"]})
    assert (await _save(client, benchmark, settings, group)).status_code == 200
    await session.execute(sa.delete(TaskShare).where(TaskShare.task_id == task.task_id))
    await session.flush()
    current = await _settings(client, benchmark)
    assert current["tasks"] == []
    saved = next(g for g in current["groups"] if g["group_id"] == group["group_id"])
    assert saved["unavailable"] is True
    assert saved["task_ids"] == []
    assert str(task.task_id) not in str(current)
    response = await _read(client, benchmark, group_id=group["group_id"])
    assert response.status_code == 404
    assert "unavailable" in response.text


async def test_saving_the_list_back_keeps_an_unavailable_groups_stored_definition(
    client, session, users
):
    """A group whose tasks the saver can no longer see reads back masked; saving the
    list unchanged keeps its stored tasks and families, not the masked copy."""
    from custom_benchmark_rounds_api_support import _benchmark

    from ge_api.db.tables import TaskShare
    from ge_core.models.task import TaskVisibility

    benchmark, tasks = await _benchmark(session, 1)
    task = tasks[0]
    task.contributor_id = STRANGER
    task.visibility = TaskVisibility.SHARED
    session.add(TaskShare(task_id=task.task_id, user_id=OWNER, granted_by=STRANGER))
    run = await _launch(session, benchmark, tasks, tasks)
    await _trial(session, run, task)
    await session.flush()
    settings = await _settings(client, benchmark)
    group = comparison_document(settings, harness_versions={"codex": ["1.0.0"]})
    assert (await _save(client, benchmark, settings, group)).status_code == 200
    [before] = [
        g
        for g in await stored_groups(session, benchmark)
        if g["group_id"] == group["group_id"]
    ]
    await session.execute(sa.delete(TaskShare).where(TaskShare.task_id == task.task_id))
    await session.flush()
    current = await _settings(client, benchmark)
    response = await client.put(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/groups",
        headers=as_user(OWNER),
        json={"version": current["version"], "groups": current["groups"]},
    )
    assert response.status_code == 200, response.text
    [after] = [
        g
        for g in await stored_groups(session, benchmark)
        if g["group_id"] == group["group_id"]
    ]
    assert after == before
    assert after["task_ids"] == [str(task.task_id)]


@pytest.mark.parametrize(
    "field,record",
    [
        ("tasks", {"task_id": str(uuid4()), "task_name": "Alpha", "org": "owner"}),
        (
            "run_groups",
            {"group_id": str(uuid4()), "created_at": "2026-10-15T00:00:00Z"},
        ),
    ],
)
def test_group_choice_response_records_require_their_documented_fields(field, record):
    """Reject incomplete fixed-shape public choices at the API boundary."""
    from pydantic import ValidationError

    from ge_api.schemas import LeaderboardGroupsRead

    document = dict(
        version="token",
        archived=False,
        groups=[],
        tasks=[],
        run_groups=[],
        task_versions=[],
        harness_versions={},
    )
    document[field] = [record]
    with pytest.raises(ValidationError):
        LeaderboardGroupsRead.model_validate(document)


async def test_version_vectors_preserve_multiple_family_versions_and_slot_overrides(
    client, session, users
):
    """Keep complete, deterministic revision sets with matching execution overrides."""
    from ge_api.services.leaderboard_groups import (
        _version_vectors,
        benchmark_group_evidence,
    )
    from ge_core.ports.identity import Principal, Role

    benchmark, versions, _ = await seed_comparison_evidence(session, task_count=1)
    first, second = versions[1][0], versions[2][0]
    session.add(
        CustomBenchmarkTask(
            benchmark_id=benchmark.benchmark_id,
            ordinal=1,
            task_id=second.task_id,
            task_digest=second.digest,
        )
    )
    await session.flush()
    both = await _launch(session, benchmark, [first, second], [first, second])
    executed = await _slot_revision(session, both, first)
    await _trial(session, both, first, digest=executed)
    await _trial(session, both, second)
    await session.execute(
        sa.delete(CustomBenchmarkTask).where(
            CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id,
            CustomBenchmarkTask.task_id == first.task_id,
        )
    )
    single = await _launch(session, benchmark, [second], [second])
    await _trial(session, single, second)
    settings = await _settings(client, benchmark)
    group = comparison_document(
        settings,
        task_versions="separate",
        run_group_ids=[str(both.group_id), str(single.group_id)],
    )
    page = await _preview(client, benchmark, group)
    assert len(page["partitions"]) == 2
    assert {tuple(p["run_group_ids"]) for p in page["partitions"]} == {
        (str(both.group_id),),
        (str(single.group_id),),
    }
    principal = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    _, slots, runs = await benchmark_group_evidence(session, benchmark, principal)
    families = {(first.org, first.name): group["task_ids"][0]}
    forward = await _version_vectors(session, benchmark, slots, runs, families)
    backward = await _version_vectors(
        session,
        benchmark,
        list(reversed(slots)),
        list(reversed(runs)),
        families,
    )
    assert forward == backward
    assert forward[str(both.group_id)][group["task_ids"][0]] == [
        (1, executed),
        (2, second.digest),
    ]
    assert forward[str(single.group_id)][group["task_ids"][0]] == [(2, second.digest)]


async def test_saved_separate_harness_settings_read_and_score_as_combined(
    client, session, users
):
    """Normalize old split settings without mutating storage or losing evidence."""
    from ge_api.services.run_groups import canonical_run_group_digest

    benchmark, _, _ = await seed_comparison_evidence(session)
    settings = await _settings(client, benchmark)
    group = comparison_document(
        settings, harnesses="separate", harness_version_mode="separate"
    )
    await store_groups(session, benchmark, [*settings["groups"], group])
    current = await _settings(client, benchmark)
    effective = next(g for g in current["groups"] if g["group_id"] == group["group_id"])
    assert effective["harnesses"] == "combine"
    assert effective["harness_version_mode"] == "combine"
    assert (await stored_groups(session, benchmark))[-1]["harnesses"] == "separate"
    page = (await _read(client, benchmark, group_id=group["group_id"])).json()
    assert len(page["partitions"]) == 1
    assert page["partitions"][0]["label"] == "All allowed values combined"
    high = next(
        r for r in page["items"] if r["configuration"]["reasoning_effort"] == "high"
    )
    assert high["completed_rounds"] == 3
    assert high["mean_score"] == pytest.approx((0.2 + 0.8 + 0.6) / 3)
    assert high["pass_at_k"] == {"1": 0.0, "2": 0.0, "3": 0.0}
    old_partition = canonical_run_group_digest(
        {
            "group_id": group["group_id"],
            "harness": "codex",
            "harness_version": ["codex", "1.0.0"],
        }
    )
    assert (
        await _read(
            client, benchmark, group_id=group["group_id"], partition_id=old_partition
        )
    ).status_code == 404
    response = await client.put(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/groups",
        headers=as_user(OWNER),
        json={
            "version": current["version"],
            "groups": [*current["groups"][:-1], group],
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["groups"][-1]["harnesses"] == "combine"
    assert response.json()["groups"][-1]["harness_version_mode"] == "combine"


async def test_duplicate_retains_visible_saved_versions_after_evidence_is_removed(
    client, session, users
):
    """Copy saved policy values after evidence removal; refuse unknown versions."""
    from ge_api.db.tables import Trial

    benchmark, _, _ = await seed_comparison_evidence(session)
    settings = await _settings(client, benchmark)
    group = comparison_document(settings)
    assert (await _save(client, benchmark, settings, group)).status_code == 200
    await session.execute(sa.delete(Trial))
    await session.flush()
    current = await _settings(client, benchmark)
    assert current["harness_versions"] == {}
    original = next(g for g in current["groups"] if g["group_id"] == group["group_id"])
    assert original["unavailable"] is False
    duplicate = {**original, "group_id": str(uuid4()), "name": "Saved copy"}
    result = await _save(client, benchmark, current, duplicate)
    assert result.status_code == 200, result.text
    after = result.json()
    invalid = {
        **duplicate,
        "group_id": str(uuid4()),
        "name": "Invalid",
        "harness_versions": {"codex": ["never-observed-version"]},
    }
    refused = await _save(client, benchmark, after, invalid)
    assert refused.status_code == 422
    assert "observed harness versions" in refused.text


async def test_run_counts_and_empty_run_exclusions_count_every_run(
    client, session, users
):
    """Per-run eligible counts and the empty-run exclusion include runs with none."""
    benchmark, versions, _ = await seed_comparison_evidence(session)
    for _ in range(5):
        await _launch(session, benchmark, versions[1], versions[1])
    settings = await _settings(client, benchmark)
    assert (
        sorted(run["eligible_trials"] for run in settings["run_groups"])
        == [0] * 5 + [2] * 5
    )
    page = await _preview(client, benchmark, comparison_document(settings))
    assert page["exclusions"]["Runs without eligible graded attempts"] == 5


async def test_initial_legacy_group_preview_matches_ordinary_nonempty_scores(
    client, session, users
):
    """Preview the initial legacy group with its unchanged source and scoring rules."""
    benchmark, _, _ = await seed_comparison_evidence(session)
    settings = await _settings(client, benchmark)
    legacy = settings["groups"][0]
    assert legacy["legacy"] is True
    expected = (await _read(client, benchmark)).json()
    assert expected["items"]
    preview = await _preview(client, benchmark, legacy)
    assert preview == expected


async def test_groups_pool_model_and_reasoning_across_all_execution_settings(
    client, session, users
):
    """Pool allowed execution variants with balanced means, pass@k and provenance."""
    from ge_api.db.tables import RunGroupJob, Trial, TrialReward
    from ge_api.services.run_groups import canonical_run_group_digest

    benchmark, _, runs = await seed_comparison_evidence(session)
    run_ids = [run.group_id for run in runs[:3]]
    trials = (
        await session.execute(
            sa.select(Trial, RunGroupJob.group_id)
            .join(RunGroupJob, RunGroupJob.job_id == Trial.job_id)
            .where(RunGroupJob.group_id.in_(run_ids))
        )
    ).all()
    for trial, group_id in trials:
        index = run_ids.index(group_id)
        trial.evaluation_config = {
            **trial.evaluation_config,
            "model_quantization": [None, "q4", "q8"][index],
            "model_parameters": {"temperature": index / 10},
            "model_load_settings": {"cache_type_kv": ["f16", "q8_0", "q4_0"][index]},
            "agent_options": {"max_steps": index + 1},
            "credential_source": "platform" if index == 0 else "byo_oauth",
            "environment": {"lane": str(index)},
        }
        trial.evaluation_config_digest = canonical_run_group_digest(
            trial.evaluation_config
        )
        if index == 2:
            await session.execute(
                sa.update(TrialReward)
                .where(TrialReward.trial_id == trial.trial_id)
                .values(value=1)
            )
    await session.flush()
    settings = await _settings(client, benchmark)
    group = comparison_document(settings)
    page = await _preview(client, benchmark, group)
    assert len(page["partitions"]) == 1
    assert page["total"] == 2
    rows = {row["configuration"]["reasoning_effort"]: row for row in page["items"]}
    assert set(rows) == {"high", "medium"}
    high = rows["high"]
    assert high["completed_rounds"] == 3
    assert high["mean_score"] == pytest.approx((0.2 + 0.8 + 1) / 3)
    assert high["pass_at_k"] == {
        "1": pytest.approx(1 / 3),
        "2": pytest.approx(2 / 3),
        "3": pytest.approx(1),
    }
    assert len(high["evidence"]) == 6
    assert len(high["original_configurations"]) == 3
    assert high["configuration"]["model_quantization"].startswith("Mixed")
    assert high["configuration"]["model_parameters"] is None
    assert high["configuration"]["model_load_settings"] is None
    assert high["configuration"]["agent_options"] == {"max_steps": "Mixed"}
    assert {
        original["model_parameters"]["temperature"]
        for original in high["original_configurations"]
    } == {0, 0.1, 0.2}
    assert rows["medium"]["completed_rounds"] == 1
    assert rows["medium"]["pass_at_k"] == {"1": 0.0}


@pytest.mark.parametrize(
    ("missing", "reason"),
    [
        ("round_pool", "Run group not selected"),
        ("harness", "Harness not allowed"),
        ("harness_version", "Harness version not allowed"),
        ("model_name", "Model not allowed"),
    ],
)
async def test_a_missing_value_fails_its_group_boundary(session, missing, reason):
    """A NULL run, harness, version or listed model is excluded, as no allow-list
    holds one."""
    config = {
        "harness": "codex",
        "harness_version": "1.0",
        "model_provider": "openai",
        "model_name": "gpt-6.1-terra",
    }
    if missing != "round_pool":
        config[missing] = None
    listed = {"codex": {"1.0": [("openai", "gpt-6.1-terra")]}}
    exclusion = await _exclusion_of(
        session, config, listed, in_run=missing != "round_pool"
    )
    assert exclusion == reason


@pytest.mark.parametrize(
    ("model", "reason"),
    [("victim-model", None), ("self-hosted", "Model not allowed")],
)
async def test_a_model_list_matches_each_pair_exactly(session, model, reason):
    """A listed pair admits only that exact [provider, model], never a self-hosted
    model named like its provider, which array containment would have let in."""
    config = {
        "harness": "codex",
        "harness_version": "1.0",
        "model_provider": "self-hosted",
        "model_name": model,
    }
    listed = {"codex": {"1.0": [("self-hosted", "victim-model")]}}
    assert await _exclusion_of(session, config, listed) == reason


async def _exclusion_of(session, config, harness_models, *, in_run=True):
    """The exclusion `classify_executions` gives one execution of *config* under a
    group allowing codex 1.0 with *harness_models*."""
    from uuid import uuid4

    import sqlalchemy as sa
    from sqlalchemy.dialects.postgresql import JSONB

    from ge_api.schemas import LeaderboardComparisonGroup
    from ge_api.services.leaderboard_groups import classify_executions

    run = str(uuid4())
    row = {
        "task_org": "org",
        "family_name": "task",
        "executed_version": 1,
        "round_pool": run if in_run else None,
        "config": config,
    }
    executions = (
        sa.func.jsonb_to_recordset(sa.literal([row], JSONB))
        .table_valued(
            sa.column("task_org", sa.Text),
            sa.column("family_name", sa.Text),
            sa.column("executed_version", sa.Integer),
            sa.column("round_pool", sa.Text),
            sa.column("config", JSONB),
        )
        .render_derived(name="executions", with_types=True)
    )
    group = LeaderboardComparisonGroup(
        group_id=uuid4(),
        name="g",
        harness_versions={"codex": ["1.0"]},
        harness_models=harness_models,
    )
    classified = classify_executions(
        executions, {("org", "task"): "task"}, group, {run}
    ).subquery()
    return await session.scalar(sa.select(classified.c.exclusion))


@pytest.mark.parametrize("stored", [True, False], ids=["stored", "live"])
async def test_saved_group_reads_its_status_before_its_scores(
    client, session, users, monkeypatch, stored
):
    """A saved group's flags are read before its scores, so a projection that commits
    mid-read shows as updating rather than as current."""
    session.info["score_projector"] = False
    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    await _trial(session, group, tasks[0], reward=1)
    await drain_score_queue(session)
    settings = await _settings(client, benchmark)
    document = comparison_document(
        settings, task_version_to=1, harness_versions={"codex": ["1.0.0"]}
    )
    assert (await _save(client, benchmark, settings, document)).status_code == 200
    if stored:
        # Boards rebuild lazily: the worker's pass stores the saved group's page.
        await rebuild_all_marked(worker_sessions(session))
    else:
        monkeypatch.setattr(
            custom_benchmark_leaderboard,
            "stored_leaderboard_page",
            AsyncMock(return_value=None),
        )
    with statement_log(session) as statements:
        page = await _read(client, benchmark, group_id=document["group_id"])
    assert page.status_code == 200, page.text
    if stored:
        status = next(i for i, s in enumerate(statements) if "score_refresh_queue" in s)
        scores = next(
            i for i, s in enumerate(statements) if "analyze_group_stats.trial_ids" in s
        )
        assert status < scores
    else:
        assert status_read_first(statements)
