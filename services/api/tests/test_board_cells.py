"""A stored board's configurations, counted trials and cells: written by every build,
and recalculated for a trial scored in a run still going only where it touched."""

from datetime import timedelta
from pathlib import Path

import pytest
import sqlalchemy as sa
from analyze_board_support import REWARDS, SAMPLED, _boards, _rebuilt, _scored
from custom_benchmark_rounds_api_support import FINISHED, _trial
from test_run_ends import _slot

from ge_api.db.tables import (
    AnalyzeBoardCell,
    AnalyzeBoardConfig,
    AnalyzeBoardTrial,
    AnalyzeGroupStats,
    TrialOutcome,
)
from ge_api.services import analyze_parts, analyze_stats
from ge_api.services.analyze_rebuild import rebuild_owner
from ge_api.testing import drain_score_queue, worker_sessions
from ge_core.ports.runner import RunStatus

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


async def _going(session, group, task):
    """Keep *group*'s run going: one more job of it still running, on its own target;
    returns that job."""
    job, _ = await _trial(session, group, task, model="model-g")
    job.status = RunStatus.RUNNING
    await _slot(session, group, task, job, target=1)
    await session.flush()
    return job


async def _pass(session, kind, owner):
    """Run the owner's rebuild pass, as the commit's ask does."""
    await rebuild_owner(worker_sessions(session), kind, owner)


async def _first(session, tasks, group, model, task, reward, minute):
    """One more scored attempt of *model* on *task* in *group*'s run, projected and
    marked but not yet passed over."""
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
    await _slot(session, group, task, job)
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


def test_the_follows_narrowing_module_is_gone():
    """Scoring reads every sample: the module that narrowed it to a follow's digests
    went with the follow workflow, and nothing may bring it back unused."""
    removed = "services/api/src/ge_api/services/board_follow.py"
    assert not (Path(__file__).resolve().parents[3] / removed).exists()


async def test_a_run_groups_trial_ids_are_stored_in_id_order(session, users):
    """The samples' own order moves with the query plan; stored in id order, an
    unchanged board's main part keeps its digest."""
    benchmark, _, _ = await _scored(session, SAMPLED)
    await drain_score_queue(session)
    [stored] = await _boards(session, benchmark)
    listed = [c["trial_ids"] for c in stored.document["configurations"]]
    assert listed and all(ids == sorted(ids) for ids in listed)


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


async def test_a_trial_in_a_going_run_writes_no_stored_row(session, users):
    """A first attempt on a task a configuration had not run waits for the run's end:
    the board's stored trials and cells stay as the last whole build left them."""
    benchmark, tasks, group = await _scored(session, SAMPLED)
    await _going(session, group, tasks[0])
    await drain_score_queue(session)
    board = await _board_id(session, benchmark)
    configs, members, before = await _stored(session, board)
    await session.execute(
        sa.update(AnalyzeBoardCell)
        .values(mean=SENTINEL)
        .where(AnalyzeBoardCell.board_id == board)
    )
    # model-a never ran the last task: its first attempt there completes its row.
    trial = await _first(session, tasks, group, "model-a", tasks[3], 0.5, 90)
    await _pass(session, "benchmark", benchmark.benchmark_id)
    after_configs, after_members, after = await _stored(session, board)
    assert after_members == members
    assert trial.trial_id not in set().union(*after_members.values())
    assert set(after) == set(before)
    assert all(c.mean == SENTINEL for c in after.values())
    assert set(after_configs) == set(configs)


async def test_an_attempt_that_completes_no_round_changes_nothing(session, users):
    """A second attempt on one task is not yet in any complete round: membership and
    cells stay, as the leaderboard counts them."""
    benchmark, tasks, group = await _scored(session, REWARDS)
    await _going(session, group, tasks[0])
    await drain_score_queue(session)
    board = await _board_id(session, benchmark)
    _, members, before = await _stored(session, board)
    await _first(session, tasks, group, "model-a", tasks[0], 0.0, 90)
    await _pass(session, "benchmark", benchmark.benchmark_id)
    _, after_members, after = await _stored(session, board)
    assert after_members == members
    assert {k: (c.mean, c.n) for k, c in after.items()} == {
        k: (c.mean, c.n) for k, c in before.items()
    }


async def test_a_round_completed_in_a_going_run_is_stored_when_the_run_ends(
    session, users
):
    """model-a's second round completes while its run is going and no cell moves; the
    run's last job builds the board, and each of its cells then holds two trials."""
    benchmark, tasks, group = await _scored(session, REWARDS)
    going, _ = await _trial(session, group, tasks[0], model="model-g")
    going.status = RunStatus.RUNNING
    await _slot(session, group, tasks[0], going, target=1)
    await session.flush()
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
        await _pass(session, "benchmark", benchmark.benchmark_id)
    _, _, held = await _stored(session, board)
    assert all(c.mean == SENTINEL for c in held.values())
    going.status = RunStatus.SUCCEEDED
    await session.flush()
    await drain_score_queue(session)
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


async def _marked_digests(session, board):
    """The digests the board's score mark names."""
    changes = await analyze_parts.scored_changes(session, [board])
    return {digest for _, _, digests in changes.get(board, []) for digest in digests}


async def test_a_scoring_commit_in_a_going_run_marks_the_board_with_its_digests(
    session, users
):
    """The projection only marks: the board's mark names the family and the digests
    the commit rewrote, for the owner's pass to recalculate."""
    benchmark, tasks, group = await _scored(session)
    await _going(session, group, tasks[1])
    await drain_score_queue(session)
    board = await _board_id(session, benchmark)
    trial = await _first(session, tasks, group, "model-a", tasks[0], 0.5, 90)
    [(org, name, _)] = (await analyze_parts.scored_changes(session, [board]))[board]
    assert (org, name) == (tasks[0].org, tasks[0].name)
    assert await _digest(session, trial) in await _marked_digests(session, board)


async def test_a_trial_moved_to_another_digest_marks_both_digests(session, users):
    """A re-keyed trial (the worker start's `rekey_recent_trials`) leaves its old
    configuration: the mark names the digest it left as well as its new one."""
    from custom_benchmark_rounds_api_support import _digest as rekeyed

    from ge_api.db.tables import Trial

    benchmark, tasks, group = await _scored(session)
    await _going(session, group, tasks[1])
    trial = await _first(session, tasks, group, "model-a", tasks[0], 0.5, 90)
    old = await _digest(session, trial)
    await _pass(session, "benchmark", benchmark.benchmark_id)
    board = await _board_id(session, benchmark)
    # No mark yet, so the re-key writes the going run's first mark, digests included;
    # a score over a held mark keeps one entry per task family and drops them.
    assert not await analyze_parts.marks_of(session, [board])
    new = rekeyed("config-model-a-rekeyed")
    await session.execute(
        sa.update(Trial)
        .where(Trial.trial_id == trial.trial_id)
        .values(evaluation_config_digest=new)
    )
    await drain_score_queue(session, rebuild=False)
    assert {old, new} <= await _marked_digests(session, board)


async def test_a_dataset_board_stores_and_recalculates_its_rows(session, users):
    """A public dataset's group board stores its configuration's trials and cells, and
    the pass after a later round adds that round's cells, as a custom's does."""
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
    assert ids
    await _pass(session, "dataset", dataset)
    _, members_after, after = await _stored(session, board)
    assert len(next(iter(members_after.values()))) == 4
    reward = [c for k, c in after.items() if k[2] == "reward"]
    assert {c.n for c in reward} == {2} and all(c.mean != SENTINEL for c in reward)
    assert families


async def test_a_model_board_stores_one_row_per_group_and_holds_them_in_a_run(
    session, users
):
    """A model setup's board keys its rows by model group, and a trial scored in a run
    still going changes none of them."""
    from uuid import uuid4

    from analyze_board_support import THREE
    from custom_benchmark_rounds_api_support import OWNER

    from ge_api.leaderboard_model_schemas import (
        LeaderboardModelGroupDefinition,
        LeaderboardModelSettingsWrite,
    )
    from ge_api.services import leaderboard_model_groups as groups
    from ge_api.testing import stored_setup
    from ge_core.ports.identity import Principal, Role

    benchmark, tasks, run = await _scored(session, THREE)
    await _going(session, run, tasks[1])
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
    await _first(session, tasks, run, "model-a", tasks[0], 0.5, 90)
    await _pass(session, "benchmark", benchmark.benchmark_id)
    configs, followed, after = await _stored(session, board)
    # The pass keeps every stored row: the statistics wait for the run's end.
    assert followed == members and set(after) == set(cells)
    assert {key: (c.covered_tasks, c.complete) for key, c in configs.items()} == held
    assert all(c.mean == SENTINEL for c in after.values())
    # The pass records its hold as a Standard board's does, so the board owes no pass.
    assert await analyze_parts.marks_of(session, [board])
    assert await analyze_stats.marked_owners(session, [board])
    assert not await analyze_stats.marked_owners(session, [board], owed=True)


async def test_a_going_run_builds_no_setup_until_it_ends(session, users, monkeypatch):
    """A model setup is not rebuilt for a job of a run still going, whether or not its
    saved tasks hold the job's family; the run's end rebuilds it once."""
    from analyze_board_support import THREE
    from custom_benchmark_rounds_api_support import OWNER

    from ge_api.leaderboard_model_schemas import LeaderboardModelSettingsWrite
    from ge_api.services import leaderboard_model_groups as groups
    from ge_api.services import leaderboard_model_refresh
    from ge_core.ports.identity import Principal, Role

    benchmark, tasks, run = await _scored(session, THREE)
    going = await _going(session, run, tasks[2])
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
    real = leaderboard_model_refresh.build_model_group_settings

    async def counted(session, settings, *args, **kwargs):
        """Count each setup a pass rebuilds."""
        built.append(settings.id)
        return await real(session, settings, *args, **kwargs)

    monkeypatch.setattr(
        leaderboard_model_refresh, "build_model_group_settings", counted
    )
    await _first(session, tasks, run, "model-a", tasks[0], 0.5, 90)
    await _pass(session, "benchmark", benchmark.benchmark_id)
    assert built == []
    await _first(session, tasks, run, "model-a", tasks[1], 0.5, 91)
    await _pass(session, "benchmark", benchmark.benchmark_id)
    assert built == []
    going.status = RunStatus.SUCCEEDED
    await session.flush()
    await drain_score_queue(session, rebuild=False)
    await _pass(session, "benchmark", benchmark.benchmark_id)
    assert len(built) == 1


async def _one_group_board(session):
    """A model board with one saved group, model-a across two harness versions."""
    from uuid import uuid4

    from analyze_board_support import THREE
    from custom_benchmark_rounds_api_support import OWNER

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
    stops counting, the pass rebuilds the group from its samples at the others."""
    from custom_benchmark_rounds_api_support import _digest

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
    await _pass(session, "benchmark", benchmark.benchmark_id)
    configs, members, _ = await _stored(session, board)
    assert key in configs
    assert newer.trial_id not in members[key] and len(members[key]) == 2


async def test_a_group_losing_every_sample_keeps_no_trial_or_cell(session, users):
    """A group whose last counted samples went has its stored trials and cells cleared
    by the pass that follows the removal."""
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
    await _pass(session, "benchmark", benchmark.benchmark_id)
    configs, members, cells = await _stored(session, board)
    assert digest and not members.get(key)
    assert not any(k[0] == key for k in cells)


async def test_a_board_with_no_stored_inputs_is_built_whole_when_its_run_ends(
    session, users
):
    """A board built before these rows existed is held like any other while its run is
    going, and the run's last job builds it whole and writes every configuration."""
    benchmark, tasks, group = await _scored(session, SAMPLED)
    going, _ = await _trial(session, group, tasks[0], model="model-g")
    going.status = RunStatus.RUNNING
    await _slot(session, group, tasks[0], going, target=1)
    await session.flush()
    await drain_score_queue(session)
    board = await _board_id(session, benchmark)
    for model in (AnalyzeBoardCell, AnalyzeBoardTrial, AnalyzeBoardConfig):
        await session.execute(sa.delete(model).where(model.board_id == board))
    await _first(session, tasks, group, "model-a", tasks[3], 0.5, 90)
    await _pass(session, "benchmark", benchmark.benchmark_id)
    assert await _stored(session, board) == ({}, {}, {})
    going.status = RunStatus.SUCCEEDED
    await session.flush()
    await drain_score_queue(session)
    configs, members, cells = await _stored(session, board)
    # The models sampled before, and the run's own last job's.
    assert len(configs) == len(SAMPLED) + 1 and members and cells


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
