"""Independent model pages follow the existing coalesced owner rebuild workflow."""

from uuid import uuid4

import pytest
import sqlalchemy as sa
from test_analyze_board import _scored
from test_custom_benchmark_rounds_api import OWNER, STRANGER, _benchmark

from ge_api.db.tables import (
    Trial,
    TrialReward,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.leaderboard_model_schemas import (
    LeaderboardModelGroupDefinition,
    LeaderboardModelSettingsWrite,
)
from ge_api.services import (
    analyze_rebuild,
    analyze_stats,
    leaderboard_model_groups,
    leaderboard_model_refresh,
)
from ge_api.services.analyze_rebuild import REBUILD_KEY
from ge_api.testing import drain_score_queue, worker_sessions
from ge_core.ports.identity import Principal, Role


async def _settings(session, benchmark, tasks):
    """Save the owner setup through the production definition writer."""
    owner = leaderboard_model_groups.ModelGroupOwner(
        benchmark.benchmark_id,
        Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
        benchmark,
    )
    context = await leaderboard_model_groups.model_group_context(session, owner)
    settings = await leaderboard_model_groups.read_model_settings(session, context)
    context = await leaderboard_model_groups.write_model_settings(
        session,
        context,
        LeaderboardModelSettingsWrite(
            version=settings.version,
            task_ids=[task.task_id for task in tasks],
            groups=[
                LeaderboardModelGroupDefinition(
                    group_id=uuid4(),
                    name="Model A",
                    model_provider="openai",
                    model_name="model-a",
                    reasoning_effort="high",
                    task_version_from=1,
                    task_version_to=1,
                    harness_versions={"codex": ["1.0.0"]},
                )
            ],
        ),
    )
    return context.row, context


async def _current(session, settings):
    """Read the worker's writes past the caller's identity map."""
    await session.refresh(settings)
    return settings


async def test_model_settings_participate_without_any_standard_board(session, users):
    """A settings row alone gives its benchmark a durable, discoverable rebuild mark."""
    benchmark, tasks = await _benchmark(session, 1)
    settings, _ = await _settings(session, benchmark, tasks)
    assert ("benchmark", benchmark.benchmark_id) in await analyze_stats.marked_owners(
        session
    )
    await analyze_rebuild.rebuild_all_marked(worker_sessions(session))
    assert not (await _current(session, settings)).dirty
    assert settings.aggregate_page["items"][0]["model_group_name"] == "Model A"
    assert settings.aggregate_page["items"][0]["completed_rounds"] == 0


async def test_regrade_marks_model_page_and_refreshes_prepared_result(session, users):
    """Correcting a stored reward rebuilds the independent page as well as Analyze."""
    benchmark, tasks, _ = await _scored(session)
    await drain_score_queue(session)
    settings, _ = await _settings(session, benchmark, tasks)
    await drain_score_queue(session)
    original = (await _current(session, settings)).aggregate_page
    assert original["items"][0]["mean_score"] == pytest.approx(0.6)
    session.sync_session.info.pop(REBUILD_KEY, None)
    trial_id = await session.scalar(
        sa.select(Trial.trial_id).where(
            Trial.task_id == tasks[0].task_id,
            Trial.evaluation_config["model_name"].astext == "model-a",
        )
    )
    await session.execute(
        sa.update(TrialReward).where(TrialReward.trial_id == trial_id).values(value=0.1)
    )
    await drain_score_queue(session, rebuild=False)
    assert (await _current(session, settings)).dirty
    assert session.sync_session.info[REBUILD_KEY] == {
        ("benchmark", benchmark.benchmark_id)
    }
    await analyze_rebuild.rebuild_all_marked(worker_sessions(session))
    assert not (await _current(session, settings)).dirty
    assert settings.aggregate_page["items"][0]["mean_score"] == pytest.approx(0.3)


async def test_model_definition_edit_replaces_only_its_prepared_page(session, users):
    """A definition edit drops old output and the owner worker prepares the edit."""
    benchmark, tasks, _ = await _scored(session)
    await drain_score_queue(session)
    settings, context = await _settings(session, benchmark, tasks)
    await drain_score_queue(session)
    await _current(session, settings)
    context = await leaderboard_model_groups.model_group_context(session, context.owner)
    current = await leaderboard_model_groups.read_model_settings(session, context)
    renamed = current.groups[0].model_copy(update={"name": "Renamed model"})
    await leaderboard_model_groups.write_model_settings(
        session,
        context,
        LeaderboardModelSettingsWrite(
            version=current.version, task_ids=current.task_ids, groups=[renamed]
        ),
    )
    assert settings.dirty and settings.aggregate_page is None
    await analyze_rebuild.rebuild_all_marked(worker_sessions(session))
    assert (await _current(session, settings)).aggregate_page["items"][0][
        "model_group_name"
    ] == "Renamed model"


async def test_revoked_benchmark_grant_clears_only_affected_prepared_page(
    session, users
):
    """A grant revoke clears creator-scoped output before a reader can reuse it."""
    benchmark, tasks = await _benchmark(session, 1)
    unrelated, unrelated_tasks = await _benchmark(session, 1)
    settings, _ = await _settings(session, benchmark, tasks)
    untouched, _ = await _settings(session, unrelated, unrelated_tasks)
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id,
            user_id=STRANGER,
            granted_by=OWNER,
            can_edit=True,
        )
    )
    await session.flush()
    settings.created_by = STRANGER
    await session.flush()
    await drain_score_queue(session)
    await _current(session, settings)
    await _current(session, untouched)
    assert settings.aggregate_page is not None
    untouched_page = untouched.aggregate_page
    await session.execute(
        sa.delete(CustomBenchmarkShare).where(
            CustomBenchmarkShare.benchmark_id == benchmark.benchmark_id,
            CustomBenchmarkShare.user_id == STRANGER,
        )
    )
    assert (await _current(session, settings)).dirty
    assert settings.aggregate_page is None
    assert not (await _current(session, untouched)).dirty
    assert untouched.aggregate_page == untouched_page
    await drain_score_queue(session)
    assert (await _current(session, settings)).aggregate_page is None


async def test_many_model_invalidations_request_one_owner_workflow(session, users):
    """Repeated events replace dirty versions while their workflow asks coalesce."""
    benchmark, tasks = await _benchmark(session, 1)
    settings, _ = await _settings(session, benchmark, tasks)
    await drain_score_queue(session)
    session.sync_session.info.pop(REBUILD_KEY, None)
    for _ in range(3):
        await leaderboard_model_refresh.mark_model_group_settings(
            session, "benchmark", benchmark.benchmark_id
        )
    assert session.sync_session.info[REBUILD_KEY] == {
        ("benchmark", benchmark.benchmark_id)
    }
    assert (await _current(session, settings)).dirty


async def test_failed_model_refresh_keeps_mark_without_workflow_spin(
    session, users, monkeypatch
):
    """A failed refresh remains recoverable without endless immediate passes."""
    benchmark, tasks = await _benchmark(session, 1)
    settings, _ = await _settings(session, benchmark, tasks)

    async def fail(*_args):
        """Represent a transient aggregate read failure."""
        raise RuntimeError("read failed")

    monkeypatch.setattr(leaderboard_model_refresh, "refresh_model_group_settings", fail)
    assert not await leaderboard_model_refresh.rebuild_model_group_settings(
        worker_sessions(session), "benchmark", benchmark.benchmark_id
    )
    assert (await _current(session, settings)).dirty


async def test_replica_model_metadata_follows_benchmark_grant_revocation(
    session, users
):
    """Metadata access follows the same live benchmark policy as the model page."""
    from ge_api.services.sync_reads import SyncResource, readable_resources

    benchmark, tasks = await _benchmark(session, 1)
    settings, _ = await _settings(session, benchmark, tasks)
    share = CustomBenchmarkShare(
        benchmark_id=benchmark.benchmark_id,
        user_id=STRANGER,
        granted_by=OWNER,
        can_edit=False,
    )
    session.add(share)
    await session.flush()
    principal = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    resource = SyncResource(kind="model_group_settings", id=settings.id)
    assert await readable_resources(session, principal, [resource]) == [resource]
    await session.delete(share)
    await session.flush()
    assert await readable_resources(session, principal, [resource]) == []


async def test_replica_model_metadata_is_scoped_to_dataset_audience(session, users):
    """Public setup metadata is shared, while a custom dataset setup stays personal."""
    from test_analyze_board_public import _dataset

    from ge_api.db.tables import LeaderboardModelSettings
    from ge_api.services.sync_reads import SyncResource, readable_resources

    dataset, _, _ = await _dataset(session, tasks=1)
    settings = [
        LeaderboardModelSettings(
            dataset_id=dataset,
            kind=kind,
            created_by=OWNER,
            definition={"task_ids": [], "task_families": {}},
            dirty=False,
        )
        for kind in ("public", "custom")
    ]
    session.add_all(settings)
    await session.flush()
    resources = [
        SyncResource(kind="model_group_settings", id=row.id) for row in settings
    ]
    owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    stranger = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    assert set(
        row.id for row in await readable_resources(session, owner, resources)
    ) == {row.id for row in settings}
    assert await readable_resources(session, stranger, resources) == [resources[0]]


async def test_removing_a_run_task_invalidates_its_dataset_model_settings(
    session, users
):
    """The deleted edge still names the affected dataset after no run member remains."""
    from test_analyze_board_public import _dataset
    from test_custom_benchmark_rounds_api import _group

    from ge_api.db.tables import LeaderboardModelSettings, RunGroupTask

    dataset, tasks, _ = await _dataset(session, tasks=1)
    benchmark, _ = await _benchmark(session, 1)
    run = await _group(session, benchmark, tasks)
    settings = LeaderboardModelSettings(
        dataset_id=dataset,
        kind="public",
        created_by=OWNER,
        definition={
            "task_ids": [str(tasks[0].task_id)],
            "task_families": {str(tasks[0].task_id): [tasks[0].org, tasks[0].name]},
        },
        dirty=False,
        aggregate_page={"old": True},
    )
    session.add(settings)
    await session.flush()
    await session.execute(
        sa.delete(RunGroupTask).where(RunGroupTask.group_id == run.group_id)
    )
    assert (await _current(session, settings)).dirty
    assert settings.aggregate_page is None


@pytest.mark.parametrize("change", ["insert", "update", "delete"])
async def test_task_share_changes_invalidate_model_settings_and_request_owner(
    session, users, change
):
    """Every task-share transition clears prepared output and wakes its one owner."""
    from ge_api.db.tables import TaskShare
    from ge_api.services.score_projection import project_pending

    benchmark, tasks = await _benchmark(session, 1)
    unrelated, unrelated_tasks = await _benchmark(session, 1)
    settings, _ = await _settings(session, benchmark, tasks)
    untouched, _ = await _settings(session, unrelated, unrelated_tasks)
    share = TaskShare(
        task_id=tasks[0].task_id,
        user_id=STRANGER,
        can_edit=False,
        granted_by=OWNER,
    )
    if change != "insert":
        session.add(share)
        await session.flush()
    await drain_score_queue(session)
    assert not (await _current(session, settings)).dirty
    assert not (await _current(session, untouched)).dirty
    untouched_page = untouched.aggregate_page
    session.sync_session.info.pop(REBUILD_KEY, None)
    if change == "insert":
        session.add(share)
    elif change == "update":
        share.can_edit = True
    else:
        await session.delete(share)
    await session.flush()
    assert (await _current(session, settings)).dirty
    assert settings.aggregate_page is None
    assert not (await _current(session, untouched)).dirty
    assert untouched.aggregate_page == untouched_page
    # The production commit hook also collects authorization-only owner requests.
    await project_pending(session)
    await drain_score_queue(session, rebuild=False)
    assert session.sync_session.info[REBUILD_KEY] == {
        ("benchmark", benchmark.benchmark_id)
    }
    await analyze_rebuild.rebuild_all_marked(worker_sessions(session))
    assert not (await _current(session, settings)).dirty
    assert settings.aggregate_page is not None


async def test_trial_owner_only_change_invalidates_and_rebuilds_creator_scope(
    session, users
):
    """Trial privacy wakes the owner and removes newly private retained evidence."""
    benchmark, tasks, _ = await _scored(session)
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id,
            user_id=STRANGER,
            granted_by=OWNER,
            can_edit=False,
        )
    )
    await session.flush()
    settings, _ = await _settings(session, benchmark, tasks)
    settings.created_by = STRANGER
    await session.flush()
    await drain_score_queue(session)
    await _current(session, settings)
    assert settings.aggregate_page["items"][0]["mean_score"] == pytest.approx(0.6)
    trial = await session.scalar(
        sa.select(Trial).where(
            Trial.task_id == tasks[0].task_id,
            Trial.evaluation_config["model_name"].astext == "model-a",
        )
    )
    session.sync_session.info.pop(REBUILD_KEY, None)
    trial.owner_only = True
    await session.flush()
    assert (await _current(session, settings)).dirty
    assert settings.aggregate_page is None
    await drain_score_queue(session, rebuild=False)
    assert session.sync_session.info[REBUILD_KEY] == {
        ("benchmark", benchmark.benchmark_id)
    }
    await analyze_rebuild.rebuild_all_marked(worker_sessions(session))
    assert not (await _current(session, settings)).dirty
    assert settings.aggregate_page["items"][0]["completed_rounds"] == 0
    assert str(trial.trial_id) not in {
        evidence["trial_id"]
        for evidence in settings.aggregate_page["items"][0]["evidence"]
    }


@pytest.mark.parametrize(
    ("audience", "source"),
    [
        ("benchmark", "listed"),
        ("benchmark", "shared"),
        ("custom", "listed"),
        ("custom", "shared"),
        ("public", "listed"),
    ],
)
@pytest.mark.parametrize("selection", ["selected", "unselected"])
async def test_task_policy_commit_invalidates_model_metadata_and_live_scope(
    client, session, users, monkeypatch, audience, source, selection
):
    """Task policy commits signal model views through the existing score queue."""
    from test_analyze_board_public import _dataset, _round
    from test_custom_benchmark_rounds_api import ADMIN
    from test_leaderboard_model_groups import _body, _group, _url
    from test_leaderboard_model_groups import _settings as api_settings

    from ge_api.db.tables import LeaderboardModelSettings, Task, TaskShare
    from ge_api.services.visibility import set_visibility
    from ge_api.testing import as_user
    from ge_core.models.review import ReviewState
    from ge_core.models.task import TaskVisibility

    if audience == "benchmark":
        benchmark, tasks, _ = await _scored(session)
        owner_id, url, params, creator = (
            benchmark.benchmark_id,
            _url(benchmark),
            {},
            OWNER,
        )
        model = "model-a"
    else:
        owner_id, tasks, _ = await _dataset(
            session, tasks=2 if selection == "unselected" else 1
        )
        await _round(session, tasks, rewards=(0.75,) * len(tasks))
        if audience == "custom" and source == "shared":
            from test_dataset_groups import _own_round

            await _own_round(session, owner_id, tasks, OWNER)
        url = f"/datasets/{owner_id}/leaderboard/model-groups"
        params, creator, model = (
            {"kind": audience},
            ADMIN if audience == "public" else OWNER,
            "gpt-test",
        )
    for task in tasks:
        task.contributor_id = ADMIN
        task.visibility = TaskVisibility(source)
        task.state = ReviewState.ACCEPTED if source == "listed" else ReviewState.DRAFT
        if source == "shared":
            session.add(
                TaskShare(
                    task_id=task.task_id,
                    user_id=OWNER,
                    can_edit=False,
                    granted_by=ADMIN,
                )
            )
    await session.flush()
    current = await api_settings(client, url, creator, **params)
    body = _body(current, [_group(model_name=model)])
    if selection == "unselected":
        body["task_ids"] = [str(tasks[0].task_id)]
    saved = await client.put(
        f"{url}/settings",
        params=params,
        headers=as_user(creator),
        json=body,
    )
    assert saved.status_code == 200, saved.text
    settings = await session.get(LeaderboardModelSettings, saved.json()["settings_id"])
    await drain_score_queue(session)
    await _current(session, settings)
    assert not settings.dirty and settings.aggregate_page["items"][0]["evidence"]
    previous_updated = settings.updated_at
    previous_row = settings.aggregate_page["items"][0]
    requested = []

    def record(owners):
        """Record the production commit's owner workflow request."""
        requested.extend(owners)

    monkeypatch.setattr(analyze_rebuild, "start_rebuilds", record)
    async with worker_sessions(session)() as writer, writer.begin():
        changed_task = tasks[0] if selection == "selected" else tasks[1]
        task = await writer.get(Task, changed_task.task_id)
        await set_visibility(
            writer,
            task,
            Principal(user_id=ADMIN, role=Role.ADMIN),
            TaskVisibility.PRIVATE,
        )
    await _current(session, settings)
    assert settings.dirty and settings.updated_at > previous_updated
    assert requested == [
        ("benchmark" if audience == "benchmark" else "dataset", owner_id)
    ]
    fresh = await client.get(url, params=params, headers=as_user(OWNER))
    if selection == "selected":
        assert fresh.status_code == 409, fresh.text
        assert "unavailable" in fresh.json()["detail"]
    else:
        assert fresh.status_code == 200, fresh.text
        current_row = fresh.json()["items"][0]
        assert current_row["mean_score"] == previous_row["mean_score"]
        assert current_row["evidence"] == previous_row["evidence"]
    await analyze_rebuild.rebuild_all_marked(worker_sessions(session))
    await _current(session, settings)
    assert not settings.dirty
    assert (settings.aggregate_page is None) == (selection == "selected")
