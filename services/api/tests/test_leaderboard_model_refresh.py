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
    assert not settings.dirty
    previous_updated = settings.updated_at
    previous_page = await client.get(url, params=params, headers=as_user(OWNER))
    previous_row = previous_page.json()["items"][0]
    assert previous_row["evidence"]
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
    assert settings.updated_at > previous_updated
    assert settings.dirty == (audience != "custom")
    assert requested == (
        []
        if audience == "custom"
        else [("benchmark" if audience == "benchmark" else "dataset", owner_id)]
    )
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
    assert (settings.aggregate_page is None) == (
        selection == "selected" or audience == "custom"
    )


async def test_regrade_marks_model_page_and_refreshes_prepared_result(session, users):
    """A score event only marks; the owner stays discoverable and rebuild is correct."""
    benchmark, tasks, _ = await _scored(session)
    await drain_score_queue(session)
    settings, _ = await _settings(session, benchmark, tasks)
    await drain_score_queue(session)
    original = (await _current(session, settings)).aggregate_page
    assert original["items"][0]["mean_score"] == pytest.approx(0.6)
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
    assert ("benchmark", benchmark.benchmark_id) in await analyze_stats.marked_owners(
        session
    )
    await analyze_rebuild.rebuild_all_marked(worker_sessions(session))
    assert not (await _current(session, settings)).dirty
    assert settings.aggregate_page["items"][0]["mean_score"] == pytest.approx(0.3)


async def test_repeated_marks_leave_one_discoverable_owner(session, users):
    """Score marks ask for no workflow; a reconcile or a read finds the owner once."""
    benchmark, tasks = await _benchmark(session, 1)
    settings, _ = await _settings(session, benchmark, tasks)
    await drain_score_queue(session)
    session.sync_session.info.pop(REBUILD_KEY, None)
    for _ in range(3):
        assert await leaderboard_model_refresh.mark_model_group_settings(
            session, "benchmark", benchmark.benchmark_id
        )
    assert REBUILD_KEY not in session.sync_session.info
    assert (await _current(session, settings)).dirty
    assert await leaderboard_model_refresh.marked_model_group_owners(session) == {
        ("benchmark", benchmark.benchmark_id)
    }


async def test_personal_setup_moves_its_stamp_and_asks_for_no_work(session, users):
    """A mark tells an open personal page to refetch and leaves nothing to prepare."""
    from test_analyze_board_public import _dataset

    from ge_api.db.tables import LeaderboardModelSettings

    dataset, _, _ = await _dataset(session, tasks=1)
    settings = LeaderboardModelSettings(
        dataset_id=dataset,
        kind="custom",
        created_by=OWNER,
        definition={"task_ids": [], "task_families": {}},
        dirty=False,
    )
    session.add(settings)
    await session.flush()
    await session.refresh(settings)
    stamp = settings.updated_at
    assert not await leaderboard_model_refresh.mark_model_group_settings(
        session, "dataset", dataset
    )
    assert not (await _current(session, settings)).dirty
    assert settings.updated_at > stamp
    assert not await leaderboard_model_refresh.marked_model_group_owners(session)


async def test_member_change_marks_the_model_page_and_asks_for_its_rebuild(
    session, users
):
    """The benchmark membership event prepares the page again through the workflow."""
    benchmark, tasks, _ = await _scored(session)
    await drain_score_queue(session)
    settings, _ = await _settings(session, benchmark, tasks)
    await drain_score_queue(session)
    assert not (await _current(session, settings)).dirty
    session.sync_session.info.pop(REBUILD_KEY, None)
    await analyze_stats.mark_member_boards(session, benchmark)
    assert (await _current(session, settings)).dirty
    assert session.sync_session.info[REBUILD_KEY] == {
        ("benchmark", benchmark.benchmark_id)
    }
    await analyze_rebuild.rebuild_all_marked(worker_sessions(session))
    assert not (await _current(session, settings)).dirty
    assert settings.aggregate_page["items"][0]["mean_score"] == pytest.approx(0.6)


async def test_dataset_event_marks_the_public_page_and_asks_for_its_rebuild(
    session, users
):
    """The dataset board event prepares the public page again through the workflow."""
    from test_analyze_board_public import _dataset, _round
    from test_custom_benchmark_rounds_api import ADMIN
    from test_leaderboard_model_consistency import _save

    dataset, tasks, _ = await _dataset(session, tasks=1)
    await _round(session, tasks, rewards=(0.7,))
    owner = leaderboard_model_groups.ModelGroupOwner(
        dataset, Principal(user_id=ADMIN, role=Role.ADMIN), kind="public"
    )
    context = await _save(session, owner, tasks)
    await drain_score_queue(session)
    settings = await _current(session, context.row)
    assert not settings.dirty
    session.sync_session.info.pop(REBUILD_KEY, None)
    await analyze_stats.mark_dataset_boards(session, dataset)
    assert (await _current(session, settings)).dirty
    assert session.sync_session.info[REBUILD_KEY] == {("dataset", dataset)}
    await analyze_rebuild.rebuild_all_marked(worker_sessions(session))
    assert not (await _current(session, settings)).dirty
    assert settings.aggregate_page is not None


async def test_trial_owner_only_reaches_readers_through_the_native_score_queue(
    session, users
):
    """Trial privacy marks the page, the owner keeps it and a reader loses the trial."""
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
    await drain_score_queue(session)
    await _current(session, settings)
    assert settings.aggregate_page["items"][0]["mean_score"] == pytest.approx(0.6)
    trial = await session.scalar(
        sa.select(Trial).where(
            Trial.task_id == tasks[0].task_id,
            Trial.evaluation_config["model_name"].astext == "model-a",
        )
    )
    trial.owner_only = True
    await session.flush()
    await drain_score_queue(session, rebuild=False)
    assert (await _current(session, settings)).dirty
    await analyze_rebuild.rebuild_all_marked(worker_sessions(session))
    assert not (await _current(session, settings)).dirty
    assert settings.aggregate_page["items"][0]["mean_score"] == pytest.approx(0.6)
    reader = leaderboard_model_groups.ModelGroupOwner(
        benchmark.benchmark_id,
        Principal(user_id=STRANGER, role=Role.CONTRIBUTOR),
        benchmark,
        can_edit=False,
    )
    context = await leaderboard_model_groups.model_group_context(session, reader)
    row = (await leaderboard_model_groups.model_group_page(session, context)).items[0]
    assert row.completed_rounds == 0
    assert str(trial.trial_id) not in {
        evidence["trial_id"] for evidence in row.model_dump(mode="json")["evidence"]
    }


async def test_benchmark_page_stays_prepared_after_its_saver_loses_access(
    session, users, monkeypatch
):
    """Preparation uses the current owner, so revoking the saver changes nothing."""
    benchmark, tasks, _ = await _scored(session)
    await drain_score_queue(session)
    share = CustomBenchmarkShare(
        benchmark_id=benchmark.benchmark_id,
        user_id=STRANGER,
        granted_by=OWNER,
        can_edit=True,
    )
    session.add(share)
    await session.flush()
    settings, context = await _settings(session, benchmark, tasks)
    settings.created_by = STRANGER
    await session.flush()
    await session.delete(share)
    await session.flush()
    await analyze_rebuild.rebuild_all_marked(worker_sessions(session))
    assert not (await _current(session, settings)).dirty
    assert settings.aggregate_page["items"][0]["mean_score"] == pytest.approx(0.6)

    async def forbidden(*_args, **_kwargs):
        """Require the owner's read to reuse the prepared page."""
        raise AssertionError("prepared page was not reusable")

    monkeypatch.setattr(leaderboard_model_groups, "score_samples", forbidden)
    current = await leaderboard_model_groups.model_group_context(session, context.owner)
    page = await leaderboard_model_groups.model_group_page(session, current)
    assert page.computed_at == settings.computed_at


async def test_stale_page_marks_itself_only_in_the_scope_it_is_built_in(session, users):
    """A change no event named heals on the owner's read, never a narrower reader's."""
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
    await drain_score_queue(session)
    settings, context = await _settings(session, benchmark, tasks)
    await drain_score_queue(session)
    await _current(session, settings)
    good = settings.aggregate_fingerprint
    settings.aggregate_fingerprint = "out-of-date"
    await session.flush()
    session.sync_session.info.pop(REBUILD_KEY, None)
    reader = leaderboard_model_groups.ModelGroupOwner(
        benchmark.benchmark_id,
        Principal(user_id=STRANGER, role=Role.CONTRIBUTOR),
        benchmark,
        can_edit=False,
    )
    current = await leaderboard_model_groups.model_group_context(session, reader)
    await leaderboard_model_groups.model_group_page(session, current)
    await session.flush()
    assert not settings.dirty and REBUILD_KEY not in session.sync_session.info
    current = await leaderboard_model_groups.model_group_context(session, context.owner)
    await leaderboard_model_groups.model_group_page(session, current)
    await session.flush()
    assert settings.dirty
    assert session.sync_session.info[REBUILD_KEY] == {
        ("benchmark", benchmark.benchmark_id)
    }
    await analyze_rebuild.rebuild_all_marked(worker_sessions(session))
    assert not (await _current(session, settings)).dirty
    assert settings.aggregate_fingerprint == good
