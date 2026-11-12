"""A stored board's configurations, counted trials and cells: written by every build,
and recalculated after a scored trial only for what it touched."""

from datetime import timedelta

import pytest
import sqlalchemy as sa
from test_analyze_board import REWARDS, SAMPLED, _boards, _rebuilt, _scored
from test_custom_benchmark_rounds_api import FINISHED, _trial

from ge_api.db.tables import (
    AnalyzeBoardCell,
    AnalyzeBoardConfig,
    AnalyzeBoardTrial,
    AnalyzeGroupStats,
    TrialOutcome,
)
from ge_api.services import analyze_rebuild
from ge_api.services.analyze_stats import follow_owner
from ge_api.testing import drain_score_queue, worker_sessions

SENTINEL = 999.0


async def _stored(session, board_id):
    """Configurations, trial ids and cells of one board, by config key."""
    configs = {
        c.config_key: c
        for c in await session.scalars(
            sa.select(AnalyzeBoardConfig)
            .where(AnalyzeBoardConfig.board_id == board_id)
            .execution_options(populate_existing=True)
        )
    }
    members: dict[str, set] = {}
    for m in await session.scalars(
        sa.select(AnalyzeBoardTrial)
        .where(AnalyzeBoardTrial.board_id == board_id)
        .execution_options(populate_existing=True)
    ):
        members.setdefault(m.config_key, set()).add(m.trial_id)
    cells = {
        (c.config_key, c.task, c.key): c
        for c in await session.scalars(
            sa.select(AnalyzeBoardCell)
            .where(AnalyzeBoardCell.board_id == board_id)
            .execution_options(populate_existing=True)
        )
    }
    return configs, members, cells


async def _board_id(session, benchmark):
    """The one stored group board of the benchmark."""
    [board] = await session.scalars(
        sa.select(AnalyzeGroupStats.board_id).where(
            AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id
        )
    )
    return board


async def _digest(session, trial):
    """The evaluation-config digest the projector stored for this trial."""
    return await session.scalar(
        sa.select(TrialOutcome.evaluation_config_digest).where(
            TrialOutcome.trial_id == trial.trial_id
        )
    )


async def _follow(session, benchmark, trial):
    """Project the queued change and follow it as the signal's pass does."""
    outcome = await session.scalar(
        sa.select(TrialOutcome).where(TrialOutcome.trial_id == trial.trial_id)
    )
    await follow_owner(
        worker_sessions(session),
        "benchmark",
        benchmark.benchmark_id,
        [(outcome.task_org, outcome.task_name, [outcome.evaluation_config_digest])],
    )


async def _follow_kind(session, kind, owner, trial):
    """Follow one trial's change through an owner of this kind."""
    outcome = await session.scalar(
        sa.select(TrialOutcome).where(TrialOutcome.trial_id == trial.trial_id)
    )
    await follow_owner(
        worker_sessions(session),
        kind,
        owner,
        [(outcome.task_org, outcome.task_name, [outcome.evaluation_config_digest])],
    )


async def _first(session, tasks, group, model, task, reward, minute):
    """One more scored attempt of *model* on *task*, projected but not followed."""
    job, trial = await _trial(
        session,
        group,
        task,
        model=model,
        reward=reward,
        cost=0.25,
        tokens=(1000, 400, 200),
        finished_at=FINISHED + timedelta(minutes=minute),
    )
    await drain_score_queue(session, rebuild=False)
    return trial


async def test_a_built_board_stores_what_its_document_counts(session, users):
    """A build stores each configuration, its counted trials and its cells; the cells
    equal the document's, the trials the document's `trial_ids`."""
    benchmark, _, _ = await _scored(session)
    await drain_score_queue(session)
    [stored] = await _boards(session, benchmark)
    configs, members, cells = await _stored(session, stored.board_id)
    document = stored.document
    assert len(configs) == len(document["configurations"]) == len(REWARDS)
    assert all(c.complete and c.compared for c in configs.values())
    expected = {
        c["key"]: {t for t in c["trial_ids"]} for c in document["configurations"]
    }
    assert sorted(len(v) for v in members.values()) == sorted(
        len(v) for v in expected.values()
    )
    assert {str(t) for v in members.values() for t in v} == set().union(
        *expected.values()
    )
    stored_cells = {
        (config, task, key): (c.mean, c.n) for (config, task, key), c in cells.items()
    }
    shown = {
        (c["config"], c["task"], c["key"]): (c["mean"], c["n"])
        for c in document["cells"]
    }
    assert len(stored_cells) == len(shown)
    assert sorted(v[1] for v in stored_cells.values()) == sorted(
        v[1] for v in shown.values()
    )
    assert sorted(round(v[0], 9) for v in stored_cells.values()) == pytest.approx(
        sorted(round(v[0], 9) for v in shown.values())
    )


async def _places(session, table, board):
    """Each stored row's physical address, which any update or rewrite moves."""
    return set(
        await session.execute(
            sa.text(f"SELECT ctid::text FROM {table} WHERE board_id = :b"), {"b": board}
        )
    )


async def test_a_rebuild_that_changes_nothing_rewrites_no_stored_row(session, users):
    """A whole build of an unchanged board leaves every counted trial and cell row where
    it was: the shared database takes no write for rows whose values did not move."""
    benchmark, _, _ = await _scored(session)
    await drain_score_queue(session)
    board = await _board_id(session, benchmark)
    tables = ("analyze_board_trials", "analyze_board_cells")
    before = {t: await _places(session, t, board) for t in tables}
    assert all(before.values())
    await _rebuilt(session, benchmark)
    assert {t: await _places(session, t, board) for t in tables} == before


async def test_a_followed_trial_writes_only_its_configurations_new_cell(session, users):
    """A first attempt on a task a configuration had not run joins its trials and
    writes its cells there; every other configuration's rows stay as they were."""
    benchmark, tasks, group = await _scored(session, SAMPLED)
    await drain_score_queue(session)
    board = await _board_id(session, benchmark)
    _, members, before = await _stored(session, board)
    await session.execute(
        sa.update(AnalyzeBoardCell)
        .values(mean=SENTINEL)
        .where(AnalyzeBoardCell.board_id == board)
    )
    # model-a never ran the last task: its first attempt there completes its row.
    trial = await _first(session, tasks, group, "model-a", tasks[3], 0.5, 90)
    await _follow(session, benchmark, trial)
    configs, after_members, after = await _stored(session, board)
    digest = await _digest(session, trial)
    [mine] = [k for k, c in configs.items() if digest in c.digests]
    assert trial.trial_id in after_members[mine]
    assert configs[mine].complete
    new = f"{tasks[3].org}/{tasks[3].name}"
    assert after[(mine, new, "reward")].mean == pytest.approx(0.5)
    untouched = {k: c for k, c in after.items() if k[0] != mine}
    assert untouched and all(c.mean == SENTINEL for c in untouched.values())
    own = {k: c for k, c in after.items() if k[0] == mine and k[1] != new}
    assert own and all(c.mean == SENTINEL for c in own.values())
    assert set(after_members) == set(members)
    assert len(after) > len(before) - 1


async def test_a_follow_writes_nothing_over_a_rebuild_that_landed_after_its_read(
    session, users, monkeypatch
):
    """A rebuild that stores the board between a follow's read and its write wins: the
    follow's older inputs do not bring back a counted trial the rebuild left out."""
    from ge_api.services import analyze_stats

    benchmark, tasks, group = await _scored(session, SAMPLED)
    await drain_score_queue(session)
    board = await _board_id(session, benchmark)
    trial = await _first(session, tasks, group, "model-a", tasks[3], 0.5, 90)
    write = analyze_stats._store_followed

    async def rebuilt_meanwhile(sessions, follow):
        """A rebuild stamps the board and stores members without the new trial."""
        await session.execute(
            sa.update(AnalyzeGroupStats)
            .where(AnalyzeGroupStats.board_id == board)
            .values(computed_at=sa.func.clock_timestamp())
        )
        await write(sessions, follow)

    monkeypatch.setattr(analyze_stats, "_store_followed", rebuilt_meanwhile)
    await _follow(session, benchmark, trial)
    _, members, _ = await _stored(session, board)
    assert all(trial.trial_id not in held for held in members.values())


async def test_an_attempt_that_completes_no_round_changes_nothing(session, users):
    """A second attempt on one task is not yet in any complete round: membership and
    cells stay, as the leaderboard counts them."""
    benchmark, tasks, group = await _scored(session, REWARDS)
    await drain_score_queue(session)
    board = await _board_id(session, benchmark)
    _, members, before = await _stored(session, board)
    trial = await _first(session, tasks, group, "model-a", tasks[0], 0.0, 90)
    await _follow(session, benchmark, trial)
    _, after_members, after = await _stored(session, board)
    assert after_members == members
    assert {k: (c.mean, c.n) for k, c in after.items()} == {
        k: (c.mean, c.n) for k, c in before.items()
    }


async def test_a_completed_round_rewrites_that_configurations_cells_only(
    session, users
):
    """The last task's second attempt completes model-a's second round: every one of
    its cells now holds two trials, and model-b's rows are untouched."""
    benchmark, tasks, group = await _scored(session, REWARDS)
    await drain_score_queue(session)
    board = await _board_id(session, benchmark)
    await session.execute(
        sa.update(AnalyzeBoardCell)
        .values(mean=SENTINEL)
        .where(AnalyzeBoardCell.board_id == board)
    )
    second = (0.0, 0.2, 0.4)
    last = None
    for index, (task, reward) in enumerate(zip(tasks, second, strict=True)):
        last = await _first(session, tasks, group, "model-a", task, reward, 90 + index)
        await _follow(session, benchmark, last)
    configs, members, cells = await _stored(session, board)
    digest = await _digest(session, last)
    [mine] = [k for k, c in configs.items() if digest in c.digests]
    assert len(members[mine]) == 6
    rewards = {k[1]: c for k, c in cells.items() if k[0] == mine and k[2] == "reward"}
    assert {c.n for c in rewards.values()} == {2}
    first = REWARDS["model-a"]
    for index, task in enumerate(tasks):
        got = rewards[f"{task.org}/{task.name}"].mean
        assert got == pytest.approx((first[index] + second[index]) / 2)
    others = [c for k, c in cells.items() if k[0] != mine]
    assert others and all(c.mean == SENTINEL for c in others)


async def test_deleting_a_board_deletes_its_stored_rows(session, users):
    """A board row's delete takes its configurations, trials and cells with it."""
    benchmark, _, _ = await _scored(session)
    await drain_score_queue(session)
    board = await _board_id(session, benchmark)
    await session.execute(
        sa.delete(AnalyzeGroupStats).where(AnalyzeGroupStats.board_id == board)
    )
    configs, members, cells = await _stored(session, board)
    assert not configs and not members and not cells


async def test_a_scoring_commit_signals_the_owners_follow_with_its_digests(
    session, users
):
    """The projection only signals: it asks the owner's follow, naming the family and
    the digests it rewrote, once its outermost commit succeeds."""
    benchmark, tasks, group = await _scored(session)
    await drain_score_queue(session)
    session.sync_session.info.pop(analyze_rebuild.FOLLOW_KEY, None)
    trial = await _first(session, tasks, group, "model-a", tasks[0], 0.5, 90)
    asked = session.sync_session.info[analyze_rebuild.FOLLOW_KEY]
    changes = asked[("benchmark", benchmark.benchmark_id)]
    digest = await _digest(session, trial)
    assert any(digest in digests for _, _, digests in changes)


async def test_a_trial_moved_to_another_digest_signals_both_digests(session, users):
    """A re-keyed trial (the round sweep's `_rekey_recent_trials`) leaves its old
    configuration: the follow is asked for the digest it left as well as its new one."""
    from test_custom_benchmark_rounds_api import _digest as rekeyed

    from ge_api.db.tables import Trial

    benchmark, tasks, group = await _scored(session)
    await drain_score_queue(session)
    trial = await _first(session, tasks, group, "model-a", tasks[0], 0.5, 90)
    old = await _digest(session, trial)
    session.sync_session.info.pop(analyze_rebuild.FOLLOW_KEY, None)
    new = rekeyed("config-model-a-rekeyed")
    await session.execute(
        sa.update(Trial)
        .where(Trial.trial_id == trial.trial_id)
        .values(evaluation_config_digest=new)
    )
    await drain_score_queue(session, rebuild=False)
    asked = session.sync_session.info[analyze_rebuild.FOLLOW_KEY]
    digests = set().union(
        *(d for _, _, d in asked[("benchmark", benchmark.benchmark_id)])
    )
    assert {old, new} <= digests


async def test_a_dataset_board_stores_and_follows_its_rows(session, users):
    """A public dataset's group board stores its configuration's trials and cells, and a
    later round followed from one trial's digest adds its cells, as a custom's does."""
    from test_analyze_board_public import _dataset, _group, _round

    from ge_api.db.tables import AnalyzeDatasetStats

    dataset, members, families = await _dataset(session)
    group = await _group(session, dataset, members)
    await _round(session, members)
    await drain_score_queue(session)
    board = await session.scalar(
        sa.select(AnalyzeDatasetStats.board_id).where(
            AnalyzeDatasetStats.dataset_id == dataset,
            AnalyzeDatasetStats.group_id == group,
        )
    )
    configs, members_before, cells = await _stored(session, board)
    assert len(configs) == 1 and len(next(iter(members_before.values()))) == 2
    assert {k[2] for k in cells} >= {"reward", "agent_failure"}
    await session.execute(
        sa.update(AnalyzeBoardCell)
        .values(mean=SENTINEL)
        .where(AnalyzeBoardCell.board_id == board)
    )
    # A second round completes round 2 only once every task has a second attempt.
    ids = await _round(session, members, start=10, rewards=(0.5, 0.5))
    await drain_score_queue(session, rebuild=False)
    outcomes = list(
        await session.scalars(
            sa.select(TrialOutcome).where(
                TrialOutcome.trial_id.in_([trial for trial, _ in ids])
            )
        )
    )
    await follow_owner(
        worker_sessions(session),
        "dataset",
        dataset,
        [(o.task_org, o.task_name, [o.evaluation_config_digest]) for o in outcomes],
    )
    _, members_after, after = await _stored(session, board)
    assert len(next(iter(members_after.values()))) == 4
    reward = [c for k, c in after.items() if k[2] == "reward"]
    assert {c.n for c in reward} == {2} and all(c.mean != SENTINEL for c in reward)
    assert families


async def test_a_model_board_stores_one_row_per_group_and_follows_a_trial(
    session, users
):
    """A model setup's board keys its rows by model group, and a trial followed from its
    digest changes only its group's rows."""
    from uuid import uuid4

    from test_analyze_board import THREE
    from test_custom_benchmark_rounds_api import OWNER

    from ge_api.leaderboard_model_schemas import (
        LeaderboardModelGroupDefinition,
        LeaderboardModelSettingsWrite,
    )
    from ge_api.services import leaderboard_model_groups as groups
    from ge_api.testing import stored_setup
    from ge_core.ports.identity import Principal, Role

    benchmark, tasks, run = await _scored(session, THREE)
    await drain_score_queue(session)
    owner = groups.ModelGroupOwner(
        benchmark.benchmark_id,
        Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
        benchmark,
    )
    context = await groups.model_group_context(session, owner)
    current = await groups.read_model_settings(session, context)
    names = ("model-a", "model-b", "model-c")
    ids = {name: uuid4() for name in names}
    context = await groups.write_model_settings(
        session,
        context,
        LeaderboardModelSettingsWrite(
            version=current.version,
            task_ids=[t.task_id for t in tasks],
            groups=[
                LeaderboardModelGroupDefinition(
                    group_id=ids[name],
                    name=name,
                    model_name=name,
                    model_provider="openai",
                    reasoning_effort="high",
                    task_version_from=1,
                    task_version_to=1,
                    harness_versions={"codex": ["1.0.0"]},
                )
                for name in names
            ],
        ),
    )
    await drain_score_queue(session)
    board = (await stored_setup(session, context.row)).board_id
    configs, members, cells = await _stored(session, board)
    assert set(configs) == {f"group:{ids[n].hex}" for n in names}
    assert all(len(v) == 3 for v in members.values())
    await session.execute(
        sa.update(AnalyzeBoardCell)
        .values(mean=SENTINEL)
        .where(AnalyzeBoardCell.board_id == board)
    )
    held = {key: (c.covered_tasks, c.complete) for key, c in configs.items()}
    trial = await _first(session, tasks, run, "model-a", tasks[0], 0.5, 90)
    await _follow_kind(session, "benchmark", benchmark.benchmark_id, trial)
    configs, followed, after = await _stored(session, board)
    # A follow keeps the stored rows of every group it did not rebuild.
    assert set(followed) == set(members) and set(after) >= set(cells)
    assert all(followed[key] >= members[key] for key in members)
    assert {key: (c.covered_tasks, c.complete) for key, c in configs.items()} == held
    mine = f"group:{ids['model-a'].hex}"
    own_task = f"{tasks[0].org}/{tasks[0].name}"
    # Its own group's cells on the followed task are recalculated; none else is.
    rewritten = {k for k, c in after.items() if c.mean != SENTINEL}
    assert rewritten and all(k[0] == mine and k[1] == own_task for k in rewritten)


async def test_a_follow_builds_only_the_setups_holding_a_changed_task(
    session, users, monkeypatch
):
    """A model setup whose saved tasks hold no changed family is not rebuilt for it, as
    a group board comparing none of them is not; one holding it is."""
    from test_analyze_board import THREE
    from test_custom_benchmark_rounds_api import OWNER

    from ge_api.leaderboard_model_schemas import LeaderboardModelSettingsWrite
    from ge_api.services import leaderboard_model_groups as groups
    from ge_core.ports.identity import Principal, Role

    benchmark, tasks, run = await _scored(session, THREE)
    await drain_score_queue(session)
    owner = groups.ModelGroupOwner(
        benchmark.benchmark_id,
        Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
        benchmark,
    )
    context = await groups.model_group_context(session, owner)
    current = await groups.read_model_settings(session, context)
    await groups.write_model_settings(
        session,
        context,
        LeaderboardModelSettingsWrite(
            version=current.version, task_ids=[t.task_id for t in tasks[1:]], groups=[]
        ),
    )
    await drain_score_queue(session)
    built: list = []
    real = groups.refresh_model_group_settings

    async def counted(session, settings, *args, **kwargs):
        """Count each setup a follow rebuilds."""
        built.append(settings.id)
        return await real(session, settings, *args, **kwargs)

    monkeypatch.setattr(groups, "refresh_model_group_settings", counted)
    outside = await _first(session, tasks, run, "model-a", tasks[0], 0.5, 90)
    await _follow_kind(session, "benchmark", benchmark.benchmark_id, outside)
    assert built == []
    inside = await _first(session, tasks, run, "model-a", tasks[1], 0.5, 91)
    await _follow_kind(session, "benchmark", benchmark.benchmark_id, inside)
    assert len(built) == 1


async def _one_group_board(session):
    """A model board with one saved group, model-a across two harness versions."""
    from uuid import uuid4

    from test_analyze_board import THREE
    from test_custom_benchmark_rounds_api import OWNER

    from ge_api.leaderboard_model_schemas import (
        LeaderboardModelGroupDefinition,
        LeaderboardModelSettingsWrite,
    )
    from ge_api.services import leaderboard_model_groups as groups
    from ge_core.ports.identity import Principal, Role

    benchmark, tasks, run = await _scored(session, THREE)
    await drain_score_queue(session)
    owner = groups.ModelGroupOwner(
        benchmark.benchmark_id,
        Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
        benchmark,
    )
    context = await groups.model_group_context(session, owner)
    current = await groups.read_model_settings(session, context)
    group_id = uuid4()
    context = await groups.write_model_settings(
        session,
        context,
        LeaderboardModelSettingsWrite(
            version=current.version,
            task_ids=[t.task_id for t in tasks],
            groups=[
                LeaderboardModelGroupDefinition(
                    group_id=group_id,
                    name="model-a",
                    model_name="model-a",
                    model_provider="openai",
                    reasoning_effort="high",
                    task_version_from=1,
                    task_version_to=1,
                    harness_versions={"codex": ["1.0.0", "1.1.0"]},
                )
            ],
        ),
    )
    return benchmark, tasks, context, group_id


async def test_a_group_losing_its_only_sample_at_one_digest_keeps_its_others(
    session, users
):
    """A model group holds several digests; when the one sample at a changed digest
    stops counting, the follow rebuilds the group from its samples at the others."""
    from test_custom_benchmark_rounds_api import _digest

    from ge_api.db.tables import ScoreRefreshQueue, Trial, TrialReward
    from ge_api.testing import stored_setup

    benchmark, tasks, context, group_id = await _one_group_board(session)
    # model-a's run on the first task moves to the newer harness version, so that
    # digest's one sample is the group's only run on that task.
    [newer] = await session.scalars(
        sa.select(Trial).where(
            Trial.model_name == "model-a", Trial.task_id == tasks[0].task_id
        )
    )
    newer.evaluation_config = {**newer.evaluation_config, "harness_version": "1.1.0"}
    newer.evaluation_config_digest = _digest("config-model-a-1.1.0")
    session.add(ScoreRefreshQueue(task_org=tasks[0].org, task_name=tasks[0].name))
    await session.flush()
    await drain_score_queue(session)
    board = (await stored_setup(session, context.row)).board_id
    key = f"group:{group_id.hex}"
    configs, members, _ = await _stored(session, board)
    assert newer.evaluation_config_digest in configs[key].digests
    assert len(configs[key].digests) == 2 and newer.trial_id in members[key]
    await session.execute(
        sa.delete(TrialReward).where(TrialReward.trial_id == newer.trial_id)
    )
    session.add(ScoreRefreshQueue(task_org=tasks[0].org, task_name=tasks[0].name))
    await drain_score_queue(session, rebuild=False)
    await _follow_kind(session, "benchmark", benchmark.benchmark_id, newer)
    configs, members, _ = await _stored(session, board)
    assert key in configs
    assert newer.trial_id not in members[key] and len(members[key]) == 2


async def test_a_followed_group_losing_every_sample_is_stored_empty(session, users):
    """A group whose last counted samples went still holds the followed digest in its
    stored row, so the follow clears its trials and cells instead of skipping it."""
    from ge_api.db.tables import ScoreRefreshQueue, Trial, TrialReward
    from ge_api.testing import stored_setup

    benchmark, tasks, context, group_id = await _one_group_board(session)
    await drain_score_queue(session)
    board = (await stored_setup(session, context.row)).board_id
    key = f"group:{group_id.hex}"
    configs, members, cells = await _stored(session, board)
    [digest] = configs[key].digests
    assert members[key] and any(k[0] == key for k in cells)
    trials = sa.select(Trial.trial_id).where(Trial.model_name == "model-a")
    await session.execute(
        sa.delete(TrialReward).where(TrialReward.trial_id.in_(trials))
    )
    for task in tasks:
        session.add(ScoreRefreshQueue(task_org=task.org, task_name=task.name))
    await drain_score_queue(session, rebuild=False)
    await follow_owner(
        worker_sessions(session),
        "benchmark",
        benchmark.benchmark_id,
        [(task.org, task.name, [digest]) for task in tasks],
    )
    configs, members, cells = await _stored(session, board)
    assert key in configs and not members.get(key)
    assert not any(k[0] == key for k in cells)


async def test_a_board_with_no_stored_inputs_is_left_for_its_rebuild(session, users):
    """A follow stores nothing for a board built before these rows existed, so it is
    never left half stored; its start-up rebuild writes every configuration."""
    benchmark, tasks, group = await _scored(session, SAMPLED)
    await drain_score_queue(session)
    board = await _board_id(session, benchmark)
    for model in (AnalyzeBoardCell, AnalyzeBoardTrial, AnalyzeBoardConfig):
        await session.execute(sa.delete(model).where(model.board_id == board))
    trial = await _first(session, tasks, group, "model-a", tasks[3], 0.5, 90)
    await _follow(session, benchmark, trial)
    configs, members, cells = await _stored(session, board)
    assert not configs and not members and not cells


async def test_a_board_built_with_no_configurations_is_not_marked_at_every_start(
    session, users
):
    """A board whose document names no configuration stores no configuration rows, as
    4 group boards on the 2026-11-04 production copy do; start-up leaves it alone."""
    from ge_api.db.tables import AnalyzeBoardPart
    from ge_api.services.analyze_parts import BOARD_PART
    from ge_api.services.analyze_stats import backfill_board_sections

    benchmark, _, _ = await _scored(session)
    await drain_score_queue(session)
    board = await _board_id(session, benchmark)
    for model in (AnalyzeBoardCell, AnalyzeBoardTrial, AnalyzeBoardConfig):
        await session.execute(sa.delete(model).where(model.board_id == board))
    await session.execute(
        sa.update(AnalyzeBoardPart)
        .where(AnalyzeBoardPart.board_id == board, AnalyzeBoardPart.part == BOARD_PART)
        .values(
            content=AnalyzeBoardPart.content.op("||")(
                sa.func.jsonb_build_object("configurations", sa.text("'[]'::jsonb"))
            )
        )
    )
    assert await backfill_board_sections(worker_sessions(session)) == 0


async def _cell_deletes(session, run):
    """The deletes on the stored cells that awaiting *run* sends to the database."""
    seen = []

    def capture(_conn, _cursor, statement, _parameters, _context, _many):
        """Keep a delete on the stored cells."""
        if statement.lstrip().startswith("DELETE FROM analyze_board_cells"):
            seen.append(statement)

    connection = await session.connection()
    sa.event.listen(connection.sync_connection, "before_cursor_execute", capture)
    try:
        await run()
    finally:
        sa.event.remove(connection.sync_connection, "before_cursor_execute", capture)
    return seen


async def test_a_rebuild_with_no_cell_gone_sends_no_cell_delete(session, users):
    """A whole build that keeps every stored cell sends no delete on them: the kept
    cells are never passed back to the database to be compared with what it holds."""
    benchmark, _, _ = await _scored(session)
    await drain_score_queue(session)
    assert await _cell_deletes(session, lambda: _rebuilt(session, benchmark)) == []


async def test_a_rebuild_deletes_only_the_cell_it_no_longer_calculates(session, users):
    """A stored cell of a measure the build does not calculate is deleted by its key,
    in the one configuration holding it, and every other cell stays where it was."""
    benchmark, _, _ = await _scored(session)
    await drain_score_queue(session)
    board = await _board_id(session, benchmark)
    before = await _places(session, "analyze_board_cells", board)
    held = (
        await session.execute(
            sa.select(AnalyzeBoardCell.config_key, AnalyzeBoardCell.task)
            .where(AnalyzeBoardCell.board_id == board)
            .limit(1)
        )
    ).one()
    await session.execute(
        sa.insert(AnalyzeBoardCell).values(
            board_id=board,
            config_key=held.config_key,
            task=held.task,
            key="retired_measure",
            n=1,
            mean=1.0,
        )
    )
    deletes = await _cell_deletes(session, lambda: _rebuilt(session, benchmark))
    assert len(deletes) == 1
    assert await _places(session, "analyze_board_cells", board) == before
