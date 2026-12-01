"""Independent model pages follow the existing coalesced owner rebuild workflow."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
import sqlalchemy as sa
from analyze_board_support import _scored
from custom_benchmark_rounds_api_support import OWNER, STRANGER, _benchmark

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
from ge_api.services.analyze_parts import DEFINITION, marks_of
from ge_api.services.analyze_rebuild import REBUILD_KEY, RebuildPass
from ge_api.testing import (
    build_setup,
    drain_score_queue,
    setup_page,
    stored_setup,
    worker_sessions,
)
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
    # The seed's own commit projects its scores, as production's does; otherwise the
    # pass's first commit, the setup's build, would project them and re-mark the setup.
    await drain_score_queue(session, rebuild=False)
    assert ("benchmark", benchmark.benchmark_id) in await analyze_stats.marked_owners(
        session
    )
    await analyze_rebuild.rebuild_all_marked(worker_sessions(session))
    assert not (await _current(session, settings)).dirty
    assert (await setup_page(session, settings))["items"][0][
        "model_group_name"
    ] == "Model A"
    assert (await setup_page(session, settings))["items"][0]["completed_rounds"] == 0


async def test_model_definition_edit_replaces_only_its_prepared_page(session, users):
    """A definition edit marks the old page so reads go live, and the owner's worker
    stores the edit."""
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
    assert settings.dirty
    row = await stored_setup(session, settings)
    assert (await marks_of(session, [row.board_id]))[row.board_id][1] == DEFINITION
    await analyze_rebuild.rebuild_all_marked(worker_sessions(session))
    assert (await setup_page(session, settings))["items"][0][
        "model_group_name"
    ] == "Renamed model"


async def test_failed_model_refresh_keeps_mark_without_workflow_spin(
    session, users, monkeypatch
):
    """A failed refresh asks for no immediate pass and reports the failure, so the
    workflow's wait runs the setup again."""
    benchmark, tasks = await _benchmark(session, 1)
    settings, _ = await _settings(session, benchmark, tasks)

    async def fail(*_args):
        """Represent a transient aggregate read failure."""
        raise RuntimeError("read failed")

    monkeypatch.setattr(leaderboard_model_refresh, "build_model_group_settings", fail)
    assert await leaderboard_model_refresh.rebuild_model_group_settings(
        worker_sessions(session), "benchmark", benchmark.benchmark_id
    ) == RebuildPass(failed=True)
    assert (await _current(session, settings)).dirty


async def test_a_failed_stamp_is_logged_and_leaves_the_setup_for_the_next_pass(
    session, users, monkeypatch
):
    """A build whose stamp fails counts as a failed build: the pass ends without
    raising, reports the failure, and the setup stays dirty."""
    benchmark, tasks = await _benchmark(session, 1)
    settings, _ = await _settings(session, benchmark, tasks)

    async def fail(*_args):
        """Represent a connection lost between the build's commit and its stamp."""
        raise RuntimeError("stamp failed")

    monkeypatch.setattr(leaderboard_model_refresh, "_stamp_built", fail)
    rebuilt = await leaderboard_model_refresh.rebuild_model_group_settings(
        worker_sessions(session), "benchmark", benchmark.benchmark_id
    )
    assert rebuilt.failed
    assert (await _current(session, settings)).dirty


async def test_replica_model_page_follows_benchmark_grant_revocation(session, users):
    """The page grant follows the same live benchmark policy as the model page read."""
    from ge_api.services.sync_reads import ModelPageSelection, readable_pages

    benchmark, tasks = await _benchmark(session, 1)
    settings, _ = await _settings(session, benchmark, tasks)
    await build_setup(session, settings)
    share = CustomBenchmarkShare(
        benchmark_id=benchmark.benchmark_id,
        user_id=STRANGER,
        granted_by=OWNER,
        can_edit=False,
    )
    session.add(share)
    await session.flush()
    principal = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    selection = ModelPageSelection(settings_id=settings.id, owner="benchmark")
    stored = await stored_setup(session, settings)
    page = [{**selection.key(), "page_id": str(stored.page_id)}]
    assert await readable_pages(session, principal, [selection]) == page
    board_selection = selection.model_copy(update={"include_board": True})
    assert await readable_pages(session, principal, [board_selection]) == [
        {**page[0], "board_id": str(stored.board_id)}
    ]
    await session.delete(share)
    await session.flush()
    assert await readable_pages(session, principal, [selection]) == []
    assert await readable_pages(session, principal, [board_selection]) == []


async def test_replica_model_page_is_scoped_to_dataset_audience(session, users):
    """A public setup's page is shared, while a personal dataset setup's stays its
    creator's."""
    from test_analyze_board_public import _dataset
    from test_model_group_sync_budget import _selection, _stored

    from ge_api.db.tables import LeaderboardModelSettings
    from ge_api.services.sync_reads import readable_pages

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
    stored_pages = [await _stored(session, row) for row in settings]
    pages = [
        {**_selection(row).key(), "page_id": str(stored.page_id)}
        for row, stored in zip(settings, stored_pages, strict=True)
    ]
    selections = [_selection(row) for row in settings]
    owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    stranger = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    assert await readable_pages(session, owner, selections) == pages
    assert await readable_pages(session, stranger, selections) == pages[:1]
    board_selections = [
        selection.model_copy(update={"include_board": True}) for selection in selections
    ]
    boards = [
        {**page, "board_id": str(stored.board_id)}
        for page, stored in zip(pages, stored_pages, strict=True)
    ]
    assert await readable_pages(session, owner, board_selections) == boards
    assert await readable_pages(session, stranger, board_selections) == boards[:1]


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
    from custom_benchmark_rounds_api_support import ADMIN
    from test_analyze_board_public import _dataset, _round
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
            from dataset_groups_support import _own_round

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

    def record(owners, _run_finished=()):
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
    assert settings.dirty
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
    assert ((await setup_page(session, settings)) is None) == (selection == "selected")


async def test_regrade_marks_model_page_and_refreshes_prepared_result(session, users):
    """A score event only marks; the owner stays discoverable and rebuild is correct."""
    benchmark, tasks, _ = await _scored(session)
    await drain_score_queue(session)
    settings, _ = await _settings(session, benchmark, tasks)
    await drain_score_queue(session)
    original = await setup_page(session, settings)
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
    assert (await setup_page(session, settings))["items"][0][
        "mean_score"
    ] == pytest.approx(0.3)


async def test_a_pass_over_an_unchanged_model_page_moves_no_stamp(session, users):
    """A model page keeps its stamp when its numbers did not move, as a group does."""
    benchmark, tasks, _ = await _scored(session)
    await drain_score_queue(session)
    settings, _ = await _settings(session, benchmark, tasks)
    await drain_score_queue(session)
    before = (await stored_setup(session, settings)).computed_at
    assert await leaderboard_model_refresh.mark_model_group_settings(
        session, "benchmark", benchmark.benchmark_id
    )
    await session.flush()
    await analyze_rebuild.rebuild_all_marked(worker_sessions(session))
    assert not (await _current(session, settings)).dirty
    assert (await stored_setup(session, settings)).computed_at == before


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


async def test_personal_setup_is_marked_for_its_owners_rebuild(session, users):
    """A personal setup is marked and rebuilt as a shared one is; with no group saved
    it keeps no stored row."""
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
    assert await leaderboard_model_refresh.mark_model_group_settings(
        session, "dataset", dataset
    )
    assert (await _current(session, settings)).dirty
    assert settings.updated_at > stamp
    assert await leaderboard_model_refresh.marked_model_group_owners(session) == {
        ("dataset", dataset)
    }
    await analyze_rebuild.rebuild_all_marked(worker_sessions(session))
    assert not (await _current(session, settings)).dirty
    assert await stored_setup(session, settings) is None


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
    assert (await setup_page(session, settings))["items"][0][
        "mean_score"
    ] == pytest.approx(0.6)


async def test_mark_setups_updates_a_held_settings_object_without_refresh(
    session, users
):
    """The bulk mark updates the same ORM object a caller already holds."""
    benchmark, tasks = await _benchmark(session, 1)
    settings, _ = await _settings(session, benchmark, tasks)
    settings.dirty = False
    settings.updated_at = datetime(2000, 1, 1, tzinfo=UTC)
    await session.flush()

    await leaderboard_model_refresh.mark_setups(
        session, "benchmark", [settings.id], DEFINITION
    )

    assert settings.dirty is True
    assert settings.updated_at > datetime(2000, 1, 1, tzinfo=UTC)


async def test_dataset_event_marks_the_public_page_and_asks_for_its_rebuild(
    session, users
):
    """The dataset board event prepares the public page again through the workflow."""
    from custom_benchmark_rounds_api_support import ADMIN
    from test_analyze_board_public import _dataset, _round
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
    assert (await setup_page(session, settings)) is not None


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
    assert (await setup_page(session, settings))["items"][0][
        "mean_score"
    ] == pytest.approx(0.6)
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
    assert (await setup_page(session, settings))["items"][0][
        "mean_score"
    ] == pytest.approx(0.6)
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
    assert (await setup_page(session, settings))["items"][0][
        "mean_score"
    ] == pytest.approx(0.6)

    async def forbidden(*_args, **_kwargs):
        """Require the owner's read to reuse the prepared page."""
        raise AssertionError("prepared page was not reusable")

    monkeypatch.setattr(leaderboard_model_groups, "score_samples", forbidden)
    current = await leaderboard_model_groups.model_group_context(session, context.owner)
    page = await leaderboard_model_groups.model_group_page(session, current)
    assert page.computed_at == (await stored_setup(session, settings)).computed_at
