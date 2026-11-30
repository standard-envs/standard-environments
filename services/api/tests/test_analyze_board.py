"""The Analyze board is calculated in the commit that scores a run, stored per group,
and read back whole; the page calculates nothing."""

import asyncio
import gc
import json
import math
import re
import time
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from leaderboard_groups_support import (
    comparison_document,
    seed_comparison_evidence,
    store_groups,
    stored_groups,
)
from scipy import stats as scipy_stats
from sqlalchemy.ext.asyncio import async_sessionmaker
from taxonomy_support import label_task
from test_analyze_board_public import BOARD_PARTS
from test_analyze_statistics import IDENTITIES, _graded
from test_analyze_statistics import _document as _judge_document
from test_custom_benchmark_leaderboard import _launch
from test_custom_benchmark_leaderboard import _read as _leaderboard
from test_custom_benchmark_rounds_api import (
    ADMIN,
    FINISHED,
    OWNER,
    STRANGER,
    _benchmark,
    _trial,
)
from test_leaderboard_groups import _save, _settings
from test_sync_reads import _token as _sync_token
from test_sync_reads import sync_enabled  # noqa: F401  (the fixture)

from ge_api.db.tables import (
    AnalyzeBoardPart,
    AnalyzeGroupStats,
    AnalyzeJudgeStats,
    CustomBenchmark,
    CustomBenchmarkTask,
    JobEnv,
    RunGroupTask,
    ScoreRefreshQueue,
    Task,
    Trial,
    TrialCriterionResult,
    TrialGrade,
    TrialMetricProjection,
    TrialMetricValue,
    TrialOutcome,
    User,
)
from ge_api.services import (
    analyze_cells,
    analyze_parts,
    analyze_queries,
    analyze_stats,
    owned_run_deletion,
    run_list_rows,
    task_deletion,
)
from ge_api.services.analyze_rebuild import (
    RebuildPass,
    rebuild_all_marked,
    rebuild_owner,
)
from ge_api.services.custom_benchmarks import (
    BenchmarkFields,
    append_owned_tasks,
    create_custom_benchmark,
    replace_owned_tasks,
    repoint_members,
    set_member_order,
)
from ge_api.services.leaderboard_groups import LEGACY_GROUP_ID
from ge_api.services.metric_registry import GRADER_PREFIXES, STORED_METRICS
from ge_api.testing import (
    as_user,
    build_benchmark_boards,
    drain_score_queue,
    statement_log,
    worker_sessions,
)
from ge_core.harbor.attempt_outcome import (
    ATTEMPT_OUTCOME_KEY,
    REFUSAL,
    SCORE_REASON_KEY,
)
from ge_core.harbor.reward_errors import JUDGE_KINDS
from ge_core.models.task import TaskVisibility
from ge_core.models.trial import PREFERRED_REWARD_DIMENSION
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

#: Two models over three tasks: model-a ahead on every task.
REWARDS = {"model-a": (1.0, 0.6, 0.2), "model-b": (0.4, 0.4, 0.0)}
#: Three complete run groups, the fewest that give a task correlation matrix.
THREE = {**REWARDS, "model-c": (0.9, 0.1, 0.5)}
#: Four tasks of which model-a and model-b skipped the last: one complete run group.
SAMPLED = {
    "model-a": (1.0, 0.6, 0.2, None),
    "model-b": (0.4, 0.4, 0.0, None),
    "model-c": (0.9, 0.1, 0.5, 1.0),
}


async def _scored(session, rewards=REWARDS):
    """A benchmark whose one launch ran every task once per model, scored; a `None`
    reward is a task that model never ran."""
    benchmark, tasks = await _benchmark(session, len(next(iter(rewards.values()))))
    group = await _launch(session, benchmark, tasks, tasks)
    for model, values in rewards.items():
        for index, (task, reward) in enumerate(zip(tasks, values, strict=True)):
            if reward is None:
                continue
            await _trial(
                session,
                group,
                task,
                model=model,
                reward=reward,
                cost=0.25,
                tokens=(1000, 400, 200),
                finished_at=FINISHED + timedelta(minutes=index),
            )
    return benchmark, tasks, group


async def _boards(session, benchmark):
    """The benchmark's stored board rows as they are now, by group and partition, each
    with its document assembled from its parts; a refresh keeps the row, so a copy."""
    rows = list(
        await session.scalars(
            sa.select(AnalyzeGroupStats)
            .where(AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id)
            .order_by(AnalyzeGroupStats.group_id, AnalyzeGroupStats.partition_id)
            .execution_options(populate_existing=True)
        )
    )
    documents = await analyze_parts.read_documents(session, [r.board_id for r in rows])
    # The stored page's deferred columns stay unloaded: reading one would load it
    # lazily, which an async session refuses.
    return [
        SimpleNamespace(
            **{
                c.key: getattr(row, c.key)
                for c in sa.inspect(row).mapper.column_attrs
                if c.key not in sa.inspect(row).unloaded
            },
            document=documents.get(row.board_id, {}),
        )
        for row in rows
    ]


async def _read(client, benchmark, group_id=LEGACY_GROUP_ID, user=OWNER):
    """The stored board as the page reads it."""
    return await client.get(
        f"/custom-benchmarks/{benchmark.benchmark_id}/analyze",
        params={"group_id": str(group_id)},
        headers=as_user(user),
    )


async def test_scoring_a_run_stores_its_groups_board_and_the_page_reads_it(
    client, session, users
):
    """The commit that projects the trials also stores the legacy group's board, and
    the read returns that stored document with the viewer's regrade count filled in."""
    benchmark, _, _ = await _scored(session)
    await drain_score_queue(session)
    [stored] = await _boards(session, benchmark)
    assert (stored.group_id, stored.partition_id) == (LEGACY_GROUP_ID, "")
    board = stored.document
    by_model = {c["model"]: c for c in board["configurations"]}
    assert set(by_model) == set(REWARDS)
    assert all(c["complete"] for c in by_model.values())
    a = by_model["model-a"]["key"]
    assert board["stats"]["config"][a]["mean"] == pytest.approx(0.6)
    trials = set(
        await session.scalars(
            sa.select(TrialOutcome.trial_id).where(
                TrialOutcome.task_id.in_(
                    sa.select(TrialOutcome.task_id).where(
                        TrialOutcome.trial_id.in_(stored.trial_ids)
                    )
                )
            )
        )
    )
    assert set(stored.trial_ids) == trials and len(trials) == 6
    uncached = [
        c
        for c in board["cells"]
        if c["key"] == "uncached_input_tokens" and c["config"] == a
    ]
    assert {c["mean"] for c in uncached} == {600.0}
    inputs = [
        c for c in board["cells"] if c["key"] == "input_tokens" and c["config"] == a
    ]
    [round_input] = [
        r
        for r in board["usage"]["rounds"]
        if (r["config"], r["key"]) == (a, "input_tokens")
    ]
    assert (round_input["total"], round_input["tasks"]) == (
        sum(c["mean"] for c in inputs),
        len(inputs),
    )
    response = await _read(client, benchmark)
    assert response.status_code == 200, response.text
    body = response.json()
    regrades = {"regraded": 0, "graded": 6}
    # Each run's one grade came from a job naming no judge: one judge, six runs.
    judging = body["board"]["stats"]["judging"]
    assert judging["judges"] == [{"judge": "no judge", "grades": 6, "runs": 6}]
    assert (judging["pairs"], judging["retest"], judging["fleiss"]) == ([], [], None)
    stats = board["stats"] | {"regrades": regrades, "judging": judging}
    assert body["board"] == board | {"stats": stats}
    assert body["scores_updating"] is False


async def test_new_registry_rows_store_uncached_tokens_and_thinking_share(
    session, users
):
    """Uncached input is input minus cached; thinking share needs per-turn reasoning,
    so a trial without a trace stores none."""
    benchmark, _, _ = await _scored(session)
    await drain_score_queue(session)
    keys = set(
        await session.scalars(
            sa.select(TrialMetricValue.metric_key).where(
                TrialMetricValue.metric_key.in_(
                    ["uncached_input_tokens", "thinking_share"]
                )
            )
        )
    )
    assert keys == {"uncached_input_tokens"}


async def test_another_configurations_run_replaces_the_stored_board(session, users):
    """A third model's scored trials re-store the group with three configurations."""
    benchmark, tasks, group = await _scored(session)
    await drain_score_queue(session)
    [before] = await _boards(session, benchmark)
    # The refresh updates the row in place, so the loaded row shows the new board.
    before_count = len(before.document["configurations"])
    for index, task in enumerate(tasks):
        await _trial(
            session,
            group,
            task,
            model="model-c",
            reward=0.5,
            finished_at=FINISHED + timedelta(hours=1, minutes=index),
        )
    await drain_score_queue(session)
    [after] = await _boards(session, benchmark)
    assert before_count == 2
    assert {c["model"] for c in after.document["configurations"]} == {
        "model-a",
        "model-b",
        "model-c",
    }
    assert len(after.trial_ids) == 9


async def test_a_viewer_without_the_benchmark_and_a_group_without_a_board_are_refused(
    client, session, users
):
    """A stranger cannot read the benchmark; a group with no stored board is a 404."""
    benchmark, _, _ = await _scored(session)
    assert (await _read(client, benchmark, user=STRANGER)).status_code == 404
    missing = await _read(
        client, benchmark, group_id="11111111-1111-1111-1111-111111111111"
    )
    assert missing.status_code == 404
    assert "no statistics" in missing.json()["detail"]


async def test_a_failed_rebuild_keeps_scores_and_its_mark(session, users, monkeypatch):
    """Scores commit whatever the board does; a rebuild that fails leaves the board
    marked, and the next rebuild stores it and clears the mark."""
    benchmark, _, _ = await _scored(session)

    async def broken(*args, **kwargs):
        """Fail as a database or statistics error would."""
        raise RuntimeError("statistics failed")

    real = analyze_stats._refresh_group
    monkeypatch.setattr(analyze_stats, "_refresh_group", broken)
    await drain_score_queue(session)
    assert await session.scalar(sa.select(sa.func.count()).select_from(TrialOutcome))
    assert list(await session.scalars(sa.select(ScoreRefreshQueue))) == []
    [placeholder] = await _boards(session, benchmark)
    assert placeholder.document == {}
    marks = await analyze_parts.marks_of(session, [placeholder.board_id])
    assert set(marks) == {placeholder.board_id}
    monkeypatch.setattr(analyze_stats, "_refresh_group", real)
    await drain_score_queue(session)
    [board] = await _boards(session, benchmark)
    assert board.board_id == placeholder.board_id and board.document
    assert await analyze_parts.marks_of(session, [board.board_id]) == {}


async def test_a_pass_with_a_failed_step_says_so_and_the_next_clears_it(
    session, users, monkeypatch
):
    """The owner's pass reports a failed board step, which keeps the mark, so its
    workflow runs again; that pass, with the step fixed, clears the mark cleanly."""
    benchmark, _, _ = await _scored(session)
    owner, sessions = benchmark.benchmark_id, worker_sessions(session)

    async def broken(*args, **kwargs):
        """Fail as a database or statistics error would."""
        raise RuntimeError("statistics failed")

    real = analyze_stats._refresh_group
    monkeypatch.setattr(analyze_stats, "_refresh_group", broken)
    await drain_score_queue(session, rebuild=False)
    failed = await rebuild_owner(sessions, "benchmark", owner)
    assert failed == RebuildPass(failed=True)
    [board] = await _boards(session, benchmark)
    assert set(await analyze_parts.marks_of(session, [board.board_id])) == {
        board.board_id
    }
    monkeypatch.setattr(analyze_stats, "_refresh_group", real)
    clean = await rebuild_owner(sessions, "benchmark", owner)
    assert clean == RebuildPass()
    assert await analyze_parts.marks_of(session, [board.board_id]) == {}


async def _listing(session, task, benchmark_id=None):
    """A second benchmark whose task list holds `task`, created with `benchmark_id`."""
    other = CustomBenchmark(
        **({} if benchmark_id is None else {"benchmark_id": benchmark_id}),
        owner_id=OWNER,
        name=f"listing-{uuid4().hex[:6]}",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add(other)
    await session.flush()
    session.add(
        CustomBenchmarkTask(
            benchmark_id=other.benchmark_id,
            ordinal=0,
            task_id=task.task_id,
            task_digest=task.digest,
        )
    )
    await session.flush()
    return other


def _failing_for(benchmark):
    """`_refresh_group`, failing for `benchmark` alone as its own bad data would."""
    real = analyze_stats._refresh_group

    async def refresh(session, target, *args, **kwargs):
        """Refresh `target`, or fail when it is `benchmark`."""
        if target.benchmark_id == benchmark.benchmark_id:
            raise RuntimeError("statistics failed")
        return await real(session, target, *args, **kwargs)

    return refresh


@pytest.mark.parametrize("bound", [1, 2**128 - 1], ids=["fails-first", "fails-last"])
async def test_one_benchmarks_failed_rebuild_keeps_the_others_and_its_own_mark(
    session, users, monkeypatch, bound
):
    """Benchmarks sharing a family rebuild apart: one that fails, sorted first or last,
    leaves the other's board built and stays marked itself."""
    benchmark, tasks, _ = await _scored(session)
    other = await _listing(session, tasks[0], UUID(int=bound))
    monkeypatch.setattr(analyze_stats, "_refresh_group", _failing_for(other))
    await drain_score_queue(session)
    [built] = await _boards(session, benchmark)
    assert built.document
    assert await analyze_parts.marks_of(session, [built.board_id]) == {}
    [failed] = await _boards(session, other)
    assert failed.document == {}
    assert set(await analyze_parts.marks_of(session, [failed.board_id])) == {
        failed.board_id
    }


async def test_the_start_up_pass_marks_every_benchmark_holding_its_families(
    session, users, monkeypatch
):
    """The start-up pass projects and marks; it builds no board."""
    from test_score_projection import _sessions

    from ge_api.services.score_projection import project_queued

    benchmark, tasks, _ = await _scored(session)
    await drain_score_queue(session)
    other = await _listing(session, tasks[0])
    session.add_all(
        ScoreRefreshQueue(task_org=t.org, task_name=t.name, xact_id=0) for t in tasks
    )
    await session.flush()

    async def never(*_args, **_kwargs):
        """A rebuild the pass must not make."""
        raise AssertionError("the start-up pass rebuilt a board")

    monkeypatch.setattr(analyze_stats, "_refresh_group", never)
    await project_queued(_sessions(session))
    for target in (benchmark, other):
        [board] = await _boards(session, target)
        assert set(await analyze_parts.marks_of(session, [board.board_id])) == {
            board.board_id
        }
    assert list(await session.scalars(sa.select(ScoreRefreshQueue))) == []


async def test_filling_a_case_key_queues_the_tasks_family(session, users):
    """`ge-ingest task-runtime-backfill` fills `case_key` after deploy; that update
    queues the family, so the next drain re-pairs the judge on the new case."""
    _, tasks, _ = await _scored(session)
    await drain_score_queue(session)
    tasks[0].case_key = "case-1"
    await session.flush()
    queued = await session.execute(
        sa.select(ScoreRefreshQueue.task_org, ScoreRefreshQueue.task_name)
    )
    assert set(queued) == {(tasks[0].org, tasks[0].name)}


async def test_a_failed_refresh_of_a_listed_task_without_trials_marks_the_board_stale(
    client, session, users
):
    """The flags cover every task the group compares, as the leaderboard's do: a task
    with no trial yet whose refresh failed still marks the board stale."""
    benchmark, tasks = await _benchmark(session, 4)
    group = await _launch(session, benchmark, tasks[:3], tasks)
    for index, task in enumerate(tasks[:3]):
        await _trial(
            session,
            group,
            task,
            reward=0.5,
            finished_at=FINISHED + timedelta(minutes=index),
        )
    await drain_score_queue(session)
    # As in the rounds flag test: hold the row the in-transaction projector would drain.
    session.info["score_projector"] = False
    session.add(
        ScoreRefreshQueue(
            task_org=tasks[3].org,
            task_name=tasks[3].name,
            failed_at=sa.func.clock_timestamp(),
            last_error="boom",
        )
    )
    await session.flush()
    assert (await _leaderboard(client, benchmark)).json()["scores_stale"] is True
    body = (await _read(client, benchmark)).json()
    assert body["scores_stale"] is True


async def test_two_orgs_tasks_with_one_name_stay_two_tasks(session, users):
    """A task's identity is org/name, so two orgs' tasks of one name are two tasks on
    the board, each with its own cells and its own place in the statistics."""
    benchmark, tasks = await _benchmark(session, 3)
    tasks[1].name, tasks[1].org = tasks[0].name, ADMIN
    await session.flush()
    group = await _launch(session, benchmark, tasks, tasks)
    for model, values in REWARDS.items():
        for index, (task, reward) in enumerate(zip(tasks, values, strict=True)):
            await _trial(
                session,
                group,
                task,
                model=model,
                reward=reward,
                finished_at=FINISHED + timedelta(minutes=index),
            )
    await drain_score_queue(session)
    [stored] = await _boards(session, benchmark)
    board = stored.document
    keys = {f"{t.org}/{t.name}" for t in tasks}
    assert {t["task"] for t in board["tasks"]} == keys
    assert {c["task"] for c in board["cells"] if c["key"] == "reward"} == keys
    a = next(c["key"] for c in board["configurations"] if c["model"] == "model-a")
    assert board["stats"]["config"][a]["n"] == 3
    [scored] = [
        o
        for o in board["outcomes"]
        if o["config"] == a and o["outcome_class"] == "scored"
    ]
    assert scored["tasks"] == 3


async def _metric_rows(session, model, key):
    """One model's stored values of one metric, by trial."""
    return list(
        await session.scalars(
            sa.select(TrialMetricValue)
            .join(Trial, Trial.trial_id == TrialMetricValue.trial_id)
            .where(Trial.model_name == model, TrialMetricValue.metric_key == key)
            .order_by(Trial.finished_at)
        )
    )


async def _rebuilt(session, benchmark):
    """The legacy group's board, recalculated from the stored values as they are now."""
    await build_benchmark_boards(session, benchmark)
    [stored] = await _boards(session, benchmark)
    return stored.document


def _key(board, model):
    """The board key of the configuration that ran `model`."""
    return next(c["key"] for c in board["configurations"] if c["model"] == model)


async def test_a_value_measured_from_part_of_a_trace_counts_for_no_cell(session, users):
    """A value built from only some of its sources (`complete = false`) is left out, so
    the cells count the five trials measured whole."""
    benchmark, _, _ = await _scored(session)
    await drain_score_queue(session)
    [row, *_] = await _metric_rows(session, "model-a", "input_tokens")
    row.value, row.complete = 10**6, False
    await session.flush()
    board = await _rebuilt(session, benchmark)
    cells = [c for c in board["cells"] if c["key"] == "input_tokens"]
    assert sum(c["n"] for c in cells) == 5
    assert 10**6 not in {c["mean"] for c in cells}


async def test_a_median_registry_metric_stores_the_median_of_its_task_means(
    session, users
):
    """The registry aggregates token metrics by median: model-a's input tokens over task
    means 100000, 1000 and 1000 store 1000, with no interval, which is of a mean."""
    benchmark, _, _ = await _scored(session)
    await drain_score_queue(session)
    [row, *_] = await _metric_rows(session, "model-a", "input_tokens")
    row.value = 100000
    await session.flush()
    board = await _rebuilt(session, benchmark)
    [config] = [
        r
        for r in board["configs"]
        if r["config"] == _key(board, "model-a") and r["key"] == "input_tokens"
    ]
    assert (config["value"], config["mean"]) == (1000, 34000)
    assert (config["ci_low"], config["ci_high"]) == (None, None)
    [meta] = [m for m in board["metrics"] if m["key"] == "input_tokens"]
    assert meta["config_aggregate"] == "median"


def _copied(row, key, value):
    """A copy of *row*'s stored value under another metric key, as projection stores."""
    columns = [a.key for a in sa.inspect(TrialMetricValue).column_attrs]
    fields = {c: getattr(row, c) for c in columns}
    return TrialMetricValue(**fields | {"metric_key": key, "value": value})


async def test_the_board_describes_every_grader_dimension_it_stores(session, users):
    """A recorded reward or criteria dimension is described on the board by its registry
    row, with no code naming it. Reward rows are Quality, criteria rows Rubric."""
    benchmark, _, _ = await _scored(session)
    await drain_score_queue(session)
    for row in await _metric_rows(session, "model-a", "input_tokens"):
        for key, value in (("reward:accuracy", 0.8), ("criteria_pass:steps", 0.5)):
            session.add(_copied(row, key, value))
    await session.flush()
    board = await _rebuilt(session, benchmark)
    described = {m["key"]: m for m in board["metrics"]}
    assert described["reward:accuracy"]["label"] == "accuracy"
    assert described["reward:accuracy"]["group"] == "Quality"
    assert described["criteria_pass:steps"]["unit"] == "fraction"
    assert described["criteria_pass:steps"]["group"] == "Rubric"
    assert described["criterion_all_pass"]["group"] == "Rubric"


async def test_a_grader_key_no_run_group_has_on_two_tasks_is_not_stored(session, users):
    """A dimension only one task records, as APEX does each rubric item, is not stored.
    One a run group has on two tasks is stored, a second group's one-task cell too."""
    benchmark, _, _ = await _scored(session)
    await drain_score_queue(session)
    first, second, _ = await _metric_rows(session, "model-a", "input_tokens")
    [other, *_] = await _metric_rows(session, "model-b", "input_tokens")
    for row, key in (
        (first, "reward:ver_first"),
        (second, "reward:ver_second"),
        (first, "reward:shared"),
        (second, "reward:shared"),
        (other, "reward:shared"),
    ):
        session.add(_copied(row, key, 0.5))
    await session.flush()
    board = await _rebuilt(session, benchmark)
    stored = json.dumps(board)
    assert "reward:ver_first" not in stored and "reward:ver_second" not in stored
    shared = [c for c in board["cells"] if c["key"] == "reward:shared"]
    assert len(shared) == 3
    assert "reward:shared" in {m["key"] for m in board["metrics"]}
    assert "reward:shared" in {r["key"] for r in board["metric_field"]}


async def test_a_task_only_the_platform_failed_is_not_on_the_board(session, users):
    """Attempts the platform failed never enter a board, so a board whose other tasks
    only failed that way covers one task and keeps that task's grader keys."""
    benchmark, tasks = await _benchmark(session, 3)
    group = await _launch(session, benchmark, tasks, tasks)
    for model in REWARDS:
        await _trial(
            session, group, tasks[0], model=model, reward=0.5, tokens=(1000, 400, 200)
        )
        for task in tasks[1:]:
            job, trial = await _trial(session, group, task, model=model, reward=None)
            # As ingest records a failed attempt that the platform caused.
            trial.harbor_payload = {
                **trial.harbor_payload,
                ATTEMPT_OUTCOME_KEY: "failed",
            }
            job.failure_reason = "runner_image_stale"
    await session.flush()
    await drain_score_queue(session)
    [scored, *_] = await _metric_rows(session, "model-a", "input_tokens")
    session.add(_copied(scored, "reward:ver_lonely", 0.5))
    await session.flush()
    board = await _rebuilt(session, benchmark)
    assert [t["name"] for t in board["tasks"]] == [tasks[0].name]
    assert "reward:ver_lonely" in {c["key"] for c in board["cells"]}


async def test_graders_one_task_apiece_still_pair_on_their_case(session, users):
    """A case's recall and review tasks each record their own grader's dimension: the
    board drops both one-task keys, and grader agreement still pairs the two graders."""
    benchmark, tasks, _ = await _scored(session)
    await drain_score_queue(session)
    tasks[0].case_key = tasks[1].case_key = "case-1"
    for model, (first, second) in (("model-a", (0.9, 0.8)), ("model-b", (0.2, 0.3))):
        recall, review, _ = await _metric_rows(session, model, "input_tokens")
        session.add(_copied(recall, "reward:recall", first))
        session.add(_copied(review, "reward:review", second))
    await session.flush()
    board = await _rebuilt(session, benchmark)
    assert not {"reward:recall", "reward:review"} & {c["key"] for c in board["cells"]}
    judge = await session.get(AnalyzeJudgeStats, benchmark.benchmark_id)
    assert judge is not None
    judged = await analyze_parts.read_document(session, judge.board_id)
    [pair] = judged["pairs"]
    assert (pair["a"], pair["b"]) == ("recall", "review")


async def test_a_judge_criterion_graded_on_one_task_is_not_stored(session, users):
    """A judge criterion graded on one of three tasks, like a per-finding review check,
    is left out of the board; one graded on two tasks is stored."""
    benchmark, _, _ = await _scored(session)
    trials = list(
        await session.scalars(
            sa.select(Trial)
            .where(Trial.model_name == "model-a")
            .order_by(Trial.finished_at)
        )
    )
    for trial, criterion in (
        (trials[0], "lonely"),
        (trials[0], "paired"),
        (trials[1], "paired"),
    ):
        session.add(
            TrialCriterionResult(
                trial_id=trial.trial_id,
                dimension="reward",
                criterion_id=criterion,
                criterion_name=criterion,
                score=1.0,
                weight=1.0,
                passed=True,
                status="scored",
                kind="agent",
            )
        )
    await session.flush()
    await drain_score_queue(session)
    board = await _rebuilt(session, benchmark)
    judged = {c["key"] for c in board["cells"] if c["key"].startswith("judge:")}
    assert judged == {"judge:paired"}
    assert "judge:lonely" not in json.dumps(board)


async def test_a_criterion_id_worded_differently_on_two_tasks_is_not_stored(
    session, users
):
    """A rubric's local id names a different criterion on each task, as RandomBench's
    r003 does on 8 tasks: it is left out, while one worded alike on both is stored."""
    benchmark, _, _ = await _scored(session)
    trials = list(
        await session.scalars(
            sa.select(Trial)
            .where(Trial.model_name == "model-a")
            .order_by(Trial.finished_at)
        )
    )
    assert trials[0].task_id != trials[1].task_id
    for trial, criterion, description in (
        (trials[0], "r003", "The answer cites the 2019 filing."),
        (trials[1], "r003", "The chart labels both axes."),
        (trials[0], "known_issues", "Finds the known issues."),
        (trials[1], "known_issues", "Finds the known issues."),
    ):
        session.add(
            TrialCriterionResult(
                trial_id=trial.trial_id,
                dimension="rubric_01",
                criterion_id=criterion,
                criterion_name=criterion,
                description=description,
                score=1.0,
                weight=1.0,
                passed=True,
                status="scored",
                kind="agent",
            )
        )
    await session.flush()
    await drain_score_queue(session)
    board = await _rebuilt(session, benchmark)
    judged = {c["key"] for c in board["cells"] if c["key"].startswith("judge:")}
    assert judged == {"judge:rubric_01/known_issues"}
    assert "judge:rubric_01/r003" not in json.dumps(board)


async def test_the_board_names_each_groups_tools_and_mcp_servers(session, users):
    """Tool names come from each read trace, code-mode calls unpacked, with MCP servers
    named where the harness reports them apart (Antigravity's `call_mcp_tool`)."""
    benchmark, _, _ = await _scored(session)
    trials = list(
        await session.scalars(
            sa.select(Trial)
            .where(Trial.model_name == "model-a")
            .order_by(Trial.finished_at)
        )
    )
    # Shaped as production's version-7 projections of codex and agy (2026-11-04).
    documents = (
        {
            "trace_status": "available",
            "tools": {"exec": 19},
            "inner_tools": {"exec_command": 13, "mcp__enterprise_matter__gmail_get": 3},
            "mcp_servers": {"enterprise_matter": 3},
        },
        {
            "trace_status": "available",
            "tools": {"read_file": 27, "call_mcp_tool": 1},
            "inner_tools": {"read_file": 27, "call_mcp_tool": 1},
            "mcp_servers": {"filesystem_server": 1},
        },
    )
    for trial, document in zip(trials, documents, strict=False):
        session.add(
            TrialMetricProjection(
                trial_id=trial.trial_id,
                source_revision="r",
                extractor_version=7,
                document=document,
            )
        )
    await session.flush()
    await drain_score_queue(session)
    board = await _rebuilt(session, benchmark)
    named = {
        (r["kind"], r["name"]): (r["calls"], r["trials"], r["traced"])
        for r in board["tool_names"]
    }
    assert named[("tool", "exec_command")] == (13.0, 1, 2)
    assert named[("tool", "read_file")] == (27.0, 1, 2)
    assert named[("server", "enterprise_matter")] == (3.0, 1, 2)
    assert named[("server", "filesystem_server")] == (1.0, 1, 2)
    assert ("tool", "exec") not in named


async def test_the_board_reads_each_tasks_sector_from_its_taxonomy_labels(
    session, users
):
    """The board counts the tasks a publish labelled, by the version its trials ran,
    and a board under the 30-task gate says so instead of drawing sectors."""
    benchmark, tasks, _ = await _scored(session)
    for task in tasks[:-1]:
        await label_task(session, task)
    await drain_score_queue(session)
    board = await _rebuilt(session, benchmark)
    gate = board["sectors"]["gate"]
    assert (gate["tasks"], gate["labelled"], gate["ok"]) == (
        len(tasks),
        len(tasks) - 1,
        False,
    )
    assert board["sectors"]["axes"] == []


async def test_a_failed_jobs_scored_sibling_adds_no_value_to_the_board(session, users):
    """A scored trial of a failed job is no error and no leaderboard sample, so it adds
    no reward, cost or failure observation to the board."""
    benchmark, tasks, group = await _scored(session)
    job, _ = await _trial(
        session,
        group,
        tasks[0],
        model="model-a",
        reward=0.0,
        cost=9999,
        tokens=(1000, 400, 200),
        finished_at=FINISHED + timedelta(minutes=5),
    )
    job.status = RunStatus.FAILED
    await session.flush()
    await drain_score_queue(session)
    board = await _rebuilt(session, benchmark)
    a = _key(board, "model-a")
    cells = {
        c["key"]: c
        for c in board["cells"]
        if c["config"] == a and c["task"] == f"{tasks[0].org}/{tasks[0].name}"
    }
    assert cells["reward"]["mean"] == pytest.approx(1.0)
    assert cells["cost_usd"]["mean"] == pytest.approx(0.25)
    assert cells["agent_failure"]["n"] == 1


async def test_each_run_group_lists_the_trials_it_counts_and_their_runs(session, users):
    """Export reads a run group's counted trials from the board, a failed attempt
    included, with the run and job each one came from."""
    benchmark, tasks, group = await _scored(session)
    _, failed = await _trial(
        session, group, tasks[1], failed=True, finished_at=FINISHED + timedelta(hours=1)
    )
    await session.flush()
    await drain_score_queue(session)
    board = await _rebuilt(session, benchmark)
    [a] = [c for c in board["configurations"] if c["model"] == "model-a"]
    assert len(a["trial_ids"]) == 4 and str(failed.trial_id) in a["trial_ids"]
    assert set(a["trial_runs"]) == set(a["trial_ids"])
    assert {run for run, _ in a["trial_runs"].values()} == {str(group.group_id)}
    assert a["trial_runs"][str(failed.trial_id)] == [
        str(group.group_id),
        str(failed.job_id),
    ]


async def test_a_configurations_failed_attempts_count_in_its_outcomes(session, users):
    """A failed attempt is no leaderboard sample, but the board counts it in its
    configuration's outcomes and failure rate, in the runs and tasks it counts."""
    benchmark, tasks, group = await _scored(session)
    later = FINISHED + timedelta(minutes=5)
    _, agent = await _trial(
        session, group, tasks[0], reward=None, cost=10.0, finished_at=later
    )
    # As ingest records a failed attempt; an exception alone makes the attempt void.
    agent.harbor_payload = {**agent.harbor_payload, ATTEMPT_OUTCOME_KEY: "failed"}
    await _trial(session, group, tasks[1], failed=True, finished_at=later)
    await session.flush()
    await drain_score_queue(session)
    board = await _rebuilt(session, benchmark)
    a, b = _key(board, "model-a"), _key(board, "model-b")
    outcomes = {
        (r["config"], r["outcome_class"], r["fclass"]): r["trials"]
        for r in board["outcomes"]
    }
    # A failure with no job reason is the agent's, as `failure_class` classes it.
    assert outcomes == {
        (a, "scored", ""): 3,
        (a, "failed", "agent"): 1,
        (a, "void", ""): 1,
        (b, "scored", ""): 3,
    }
    [cell] = [
        c
        for c in board["cells"]
        if (c["config"], c["key"]) == (a, "agent_failure")
        and c["task"].endswith(tasks[0].name)
    ]
    assert (cell["mean"], cell["n"]) == (0.5, 2)
    # Only the failure figures change: cost and the other values stay on scored trials.
    [cost] = [
        c
        for c in board["cells"]
        if (c["config"], c["key"]) == (a, "cost_usd")
        and c["task"].endswith(tasks[0].name)
    ]
    assert (cost["mean"], cost["n"]) == (0.25, 1)


async def test_a_failed_attempt_on_a_version_the_board_does_not_count_is_left_out(
    session, users
):
    """The board counts failures only on the task versions its samples come from, so a
    failed attempt on another version of a member's family, in one run, adds none."""
    benchmark, tasks, group = await _scored(session)
    other = Task(
        org=tasks[0].org,
        name=tasks[0].name,
        version=2,
        digest=f"sha256:{uuid4().hex}{uuid4().hex}",
        archive_digest=f"sha256:{uuid4().hex}{uuid4().hex}",
        contributor_id=OWNER,
        title="Task 0, version 2",
    )
    session.add(other)
    await session.flush()
    session.add(
        RunGroupTask(
            group_id=group.group_id,
            ordinal=len(tasks),
            task_id=other.task_id,
            task_digest=other.digest,
            archive_digest=other.archive_digest,
        )
    )
    later = FINISHED + timedelta(minutes=5)
    _, agent = await _trial(session, group, other, reward=None, finished_at=later)
    agent.harbor_payload = {**agent.harbor_payload, ATTEMPT_OUTCOME_KEY: "failed"}
    await session.flush()
    await drain_score_queue(session)
    board = await _rebuilt(session, benchmark)
    assert {r["outcome_class"] for r in board["outcomes"]} == {"scored"}


async def test_a_pairs_wins_follow_each_metrics_direction(session, users):
    """A configuration wins a task by scoring higher on reward and by spending less on
    cost, as the registry's direction says."""
    benchmark, _, _ = await _scored(session)
    await drain_score_queue(session)
    for row in await _metric_rows(session, "model-a", "cost_usd"):
        row.value = 1.0
    await session.flush()
    board = await _rebuilt(session, benchmark)
    a, b = _key(board, "model-a"), _key(board, "model-b")
    wins = {
        r["key"]: (r["a_wins"], r["ties"], r["b_wins"])
        for r in board["pairs"]
        if (r["a"], r["b"]) == (a, b)
    }
    assert (wins["reward"], wins["cost_usd"]) == ((3, 0, 0), (0, 0, 3))


async def test_a_configuration_without_a_cost_is_on_no_cost_frontier(session, users):
    """A configuration whose trials report no cost has nothing to compare, so it is not
    a frontier point, though NULL comparisons find it no dominator."""
    benchmark, _, _ = await _scored(session)
    await drain_score_queue(session)
    for row in await _metric_rows(session, "model-b", "cost_usd"):
        await session.delete(row)
    await session.flush()
    board = await _rebuilt(session, benchmark)
    [b] = [f for f in board["frontier"] if f["config"] == _key(board, "model-b")]
    assert b["cost"] is None and b["cost_frontier"] is False


async def test_a_board_without_three_complete_run_groups_compares_its_shared_tasks(
    session, users
):
    """Only model-c ran every task: the three run groups on the three tasks all ran get
    the omnibus, ranks and field, the board names that set, and only model-c is ranked
    on the frontier."""
    benchmark, _, _ = await _scored(session, SAMPLED)
    await drain_score_queue(session)
    board = await _rebuilt(session, benchmark)
    a, b, c = (_key(board, m) for m in SAMPLED)
    assert sorted(board["compared"]["configs"]) == sorted([a, b, c])
    assert board["compared"]["tasks"] == 3
    omnibus = board["stats"]["omnibus"]
    assert (omnibus["configs"], omnibus["tasks"]) == (3, 3)
    assert set(board["stats"]["ranks"]) == {a, b, c}
    reward = [r for r in board["task_field"] if r["key"] == "reward"]
    assert len(reward) == 3 and all(r["n"] == 3 for r in reward)
    assert next(r for r in board["metric_field"] if r["key"] == "reward")["n"] == 3
    # Only model-c is complete, so only it is ranked (2026-11-06): a beats it on the
    # shared tasks (0.6 to 0.5) but is drawn at its own mean, unranked.
    marks = {f["config"]: f["cost_frontier"] for f in board["frontier"]}
    assert marks == {a: False, b: False, c: True}


async def test_a_task_some_compared_run_groups_only_failed_stays_in_their_failure_field(
    session, users
):
    """A task two compared run groups only failed stays out of the reward field, which
    needs every group's reward, and in the failure field, which all attempts record."""
    benchmark, tasks, group = await _scored(session, SAMPLED)
    for model in ("model-a", "model-b"):
        _, agent = await _trial(
            session,
            group,
            tasks[3],
            model=model,
            reward=None,
            finished_at=FINISHED + timedelta(minutes=5),
        )
        agent.harbor_payload = {**agent.harbor_payload, ATTEMPT_OUTCOME_KEY: "failed"}
    await session.flush()
    await drain_score_queue(session)
    board = await _rebuilt(session, benchmark)
    assert board["compared"]["tasks"] == 3
    failed_only = f"{tasks[3].org}/{tasks[3].name}"
    by_key = {}
    for r in board["task_field"]:
        by_key.setdefault(r["key"], {})[r["task"]] = r["n"]
    assert failed_only not in by_key["reward"] and len(by_key["reward"]) == 3
    assert by_key["agent_failure"][failed_only] == 3


async def test_a_compared_pairs_win_counts_read_the_tasks_the_whole_set_shares(
    session, users
):
    """model-a and model-c also share the fourth task, which model-b did not run: their
    W/L counts read the three tasks the set shares, as their tested gap does."""
    rewards = {
        "model-a": (1.0, 0.6, 0.2, 0.9),
        "model-b": (0.4, 0.4, 0.0, None),
        "model-c": (0.9, 0.1, 0.5, 0.1),
    }
    benchmark, _, _ = await _scored(session, rewards)
    await drain_score_queue(session)
    board = await _rebuilt(session, benchmark)
    a, _, c = (_key(board, m) for m in rewards)
    assert board["compared"]["tasks"] == 3
    [row] = [
        r for r in board["pairs"] if (r["key"], r["a"], r["b"]) == ("reward", a, c)
    ]
    assert (row["shared"], row["a_wins"], row["b_wins"]) == (3, 2, 1)


async def test_a_configuration_with_cost_on_some_tasks_takes_no_frontier(
    session, users
):
    """A cost or time over fewer tasks than its reward is not comparable: it puts its
    configuration on no frontier and knocks no fully measured one off."""
    rewards = {"model-a": (0.5, 0.5, 0.5), "model-b": (0.6, 0.6, 0.6)}
    benchmark, _, _ = await _scored(session, rewards)
    await drain_score_queue(session)
    for key in ("cost_usd", "wall_seconds"):
        kept, *dropped = await _metric_rows(session, "model-b", key)
        kept.value = kept.value / 2
        for row in dropped:
            await session.delete(row)
    await session.flush()
    board = await _rebuilt(session, benchmark)
    marks = {
        f["config"]: (f["cost_frontier"], f["time_frontier"]) for f in board["frontier"]
    }
    a, b = _key(board, "model-a"), _key(board, "model-b")
    assert (marks[a], marks[b]) == ((True, True), (False, False))


async def test_a_family_whose_versions_name_different_cases_has_no_case(session, users):
    """Combined versions count as one task, so a family whose versions name two cases
    pairs with neither; a family naming one case in every version keeps it."""
    _, versions, _ = await seed_comparison_evidence(session)
    for version, tasks in versions.items():
        tasks[0].case_key = "case-a" if version == 1 else "case-b"
        tasks[1].case_key = "case-c"
    await session.flush()
    await drain_score_queue(session)
    trials = [str(t) for t in await session.scalars(sa.select(TrialOutcome.trial_id))]
    rows = await session.execute(sa.text(analyze_queries.TASKS), {"trials": trials})
    cases = {row.task_name: row.case_key for row in rows}
    first, second = versions[1]
    assert cases == {first.name: None, second.name: "case-c"}


async def test_a_familys_case_comes_only_from_its_scored_trials(session, users):
    """A version whose attempts are all void adds no value to pair, so its case does not
    stop the family pairing on the case its scored versions name."""
    _, versions, _ = await seed_comparison_evidence(session)
    for version, tasks in versions.items():
        tasks[0].case_key = "case-b" if version == 2 else "case-a"
    voided = versions[2][0].task_id
    for trial in await session.scalars(sa.select(Trial).where(Trial.task_id == voided)):
        trial.exception_type = "RuntimeError"
    await session.flush()
    await drain_score_queue(session)
    classes = await session.scalars(
        sa.select(TrialOutcome.outcome_class).where(TrialOutcome.task_id == voided)
    )
    assert set(classes) == {"void"}
    trials = [str(t) for t in await session.scalars(sa.select(TrialOutcome.trial_id))]
    rows = await session.execute(sa.text(analyze_queries.TASKS), {"trials": trials})
    cases = {row.task_name: row.case_key for row in rows}
    assert cases[versions[1][0].name] == "case-a"


async def test_a_configurations_interval_uses_the_exact_t_quantile(session, users):
    """Over its three task means (1.0, 0.6, 0.2), model-a's reward interval is the mean
    plus or minus t(0.975, 2) times the standard error, at full precision."""
    benchmark, _, _ = await _scored(session)
    await drain_score_queue(session)
    [stored] = await _boards(session, benchmark)
    a = next(
        c["key"] for c in stored.document["configurations"] if c["model"] == "model-a"
    )
    [row] = [
        r
        for r in stored.document["configs"]
        if r["config"] == a and r["key"] == "reward"
    ]
    half = scipy_stats.t.ppf(0.975, 2) * 0.4 / math.sqrt(3)
    assert row["ci_low"] == pytest.approx(0.6 - half, rel=1e-9)
    assert row["ci_high"] == pytest.approx(0.6 + half, rel=1e-9)


async def test_agent_failure_rate_leaves_platform_failures_out(session, users):
    """One scored trial, one the agent failed and one the platform failed: the agent
    failure rate is one in two, as a platform failure counts toward no metric."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    _, scored = await _trial(session, group, tasks[0], reward=1.0)
    _, agent = await _trial(session, group, tasks[0], reward=None)
    platform_job, platform = await _trial(session, group, tasks[0], reward=None)
    # As ingest records a failed attempt; the platform's carries a platform reason.
    for trial in (agent, platform):
        trial.harbor_payload = {**trial.harbor_payload, ATTEMPT_OUTCOME_KEY: "failed"}
    platform_job.failure_reason = "runner_image_stale"
    await session.flush()
    await drain_score_queue(session)
    params = {
        "configs": ["c0"] * 3,
        "trials": [str(t.trial_id) for t in (scored, agent, platform)],
        "run_keys": [m.key for m in STORED_METRICS if not m.graded],
        "primary": PREFERRED_REWARD_DIMENSION,
        "judge_kinds": sorted(JUDGE_KINDS),
        "graders": list(GRADER_PREFIXES),
    }
    rows = (await session.execute(sa.text(analyze_queries.CELLS), params)).all()
    [cell] = [r for r in rows if r.key == "agent_failure"]
    assert (cell.mean, cell.n) == (pytest.approx(0.5), 2)


async def test_a_scored_trial_in_a_job_with_a_failure_reason_keeps_no_failure_class(
    session, users
):
    """A job's failure reason classes its failed trials only; a trial the grader scored
    stays a plain scored trial in the outcome counts."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    job, _ = await _trial(session, group, tasks[0], reward=1.0)
    job.failure_reason = "runner_image_stale"
    await session.flush()
    await drain_score_queue(session)
    board = await _rebuilt(session, benchmark)
    assert {(r["outcome_class"], r["fclass"]) for r in board["outcomes"]} == {
        ("scored", "")
    }


async def test_a_scored_refusal_is_its_own_row_in_the_boards_outcomes(session, users):
    """A scored refusal the projector stored reaches the board's outcomes as its own
    row, apart from the other configuration's plain scored trial."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    _, refused = await _trial(session, group, tasks[0], model="model-a", reward=0.0)
    refused.harbor_payload = {**refused.harbor_payload, SCORE_REASON_KEY: REFUSAL}
    await _trial(session, group, tasks[0], model="model-b", reward=1.0)
    await session.flush()
    await drain_score_queue(session)
    board = await _rebuilt(session, benchmark)
    a, b = _key(board, "model-a"), _key(board, "model-b")
    assert {
        (r["config"], r["outcome_class"], r["refusal"]): r["trials"]
        for r in board["outcomes"]
    } == {(a, "scored", True): 1, (b, "scored", False): 1}


async def _regraded(session):
    """A benchmark whose one run (cost 2, scored 0.5) was regraded; the regrade's own
    trial records 9999 of everything, as the leaderboard usage test's does."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    source, run = await _trial(
        session, group, tasks[0], reward=0.5, tokens=(200, 160, 20), cost=2
    )
    regrade, final = await _trial(
        session,
        group,
        tasks[0],
        reward=0.8,
        tokens=(9999, 9999, 9999),
        cost=9999,
        seconds=9999,
        member=False,
        finished_at=FINISHED + timedelta(days=1),
    )
    regrade.retry_of_trial_id = run.trial_id
    regrade.source_agent_job_id = source.job_id
    await session.flush()
    await drain_score_queue(session)
    return benchmark, final


async def test_a_regraded_runs_measurements_come_from_its_run_not_the_regrade(
    session, users
):
    """A regrade sets the run's reward; its cost, tokens and time are the run's own,
    as the leaderboard's usage reads them, not the grading trial's."""
    benchmark, final = await _regraded(session)
    board = await _rebuilt(session, benchmark)
    cells = {c["key"]: c["mean"] for c in board["cells"]}
    assert cells["reward"] == pytest.approx(0.8)
    assert cells["cost_usd"] == pytest.approx(2)
    assert 9999 not in cells.values()


async def test_a_rounds_usage_keeps_retried_spend_beside_the_counted_runs(
    session, users
):
    """Per round sums the counted run's own spend (cost 2), and the retried attempt's
    spend (cost 1) is stored beside it, on the one task that had a retry."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    failed, _ = await _trial(
        session, group, tasks[0], reward=None, failed=True, tokens=(100, 80, 10), cost=1
    )
    source, run = await _trial(
        session,
        group,
        tasks[0],
        reward=0.5,
        tokens=(200, 160, 20),
        cost=2,
        retry_of=failed,
        member=False,
    )
    regrade, _ = await _trial(
        session,
        group,
        tasks[0],
        reward=0.8,
        tokens=(9999, 9999, 9999),
        cost=9999,
        member=False,
        finished_at=FINISHED + timedelta(days=1),
    )
    regrade.retry_of_trial_id = run.trial_id
    regrade.source_agent_job_id = source.job_id
    await session.flush()
    await drain_score_queue(session)
    board = await _rebuilt(session, benchmark)
    cells = {c["key"]: c["mean"] for c in board["cells"]}
    assert cells["cost_usd"] == pytest.approx(2)
    rounds = {r["key"]: r for r in board["usage"]["rounds"]}
    assert rounds["cost_usd"]["total"] == pytest.approx(2)
    assert rounds["cost_usd"]["retried"] == pytest.approx(1)
    assert rounds["cost_usd"]["retried_tasks"] == 1
    assert rounds["input_tokens"]["total"] == pytest.approx(cells["input_tokens"])
    assert rounds["input_tokens"]["retried"] == pytest.approx(100)
    # Total tokens' retries are the retried input (100) plus output (10), as its total.
    assert rounds["total_tokens"]["retried"] == pytest.approx(100 + 10)


async def test_a_retry_that_recorded_no_usage_still_makes_its_task_one_with_a_retry(
    session, users
):
    """An earlier attempt whose agent started but recorded no usage (16 of 84 on
    production, 2026-11-02) adds no spend; its task still counts as one with a retry."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    failed, bare = await _trial(session, group, tasks[0], reward=None, failed=True)
    # Shaped as production's 16: an agent start in Harbor's payload, no cost or tokens.
    started = (FINISHED - timedelta(seconds=30)).isoformat()
    bare.harbor_payload = {
        **bare.harbor_payload,
        "agent_execution": {"started_at": started},
    }
    await _trial(
        session,
        group,
        tasks[0],
        reward=0.5,
        tokens=(200, 160, 20),
        cost=2,
        retry_of=failed,
        member=False,
    )
    await drain_score_queue(session)
    board = await _rebuilt(session, benchmark)
    rounds = {r["key"]: r for r in board["usage"]["rounds"]}
    assert rounds["cost_usd"]["total"] == pytest.approx(2)
    assert rounds["cost_usd"]["retried"] == 0
    assert rounds["cost_usd"]["retried_tasks"] == 1
    assert rounds["total_tokens"]["retried_tasks"] == 1


async def test_a_regraded_run_counts_as_regraded(client, session, users):
    """The board counts a run graded twice once, as regraded, whichever of its grades
    the leaderboard counts."""
    benchmark, _final = await _regraded(session)
    board = (await _read(client, benchmark)).json()["board"]
    assert board["stats"]["regrades"] == {"regraded": 1, "graded": 1}


async def test_the_judging_summary_reads_each_runs_grades_in_submission_order(
    client, session, users, monkeypatch
):
    """First and second grade mean submitted first and second: the summary gets a run's
    grades by `submitted_at`, whatever order the database holds them in."""
    from ge_api.services import analyze_judging

    benchmark, _final = await _regraded(session)
    stored = list(
        await session.execute(
            sa.text("SELECT grade_trial_id FROM trial_grades ORDER BY ctid")
        )
    )
    [first_held, second_held] = [row[0] for row in stored]
    for grade, minutes in ((first_held, 60), (second_held, 0)):
        await session.execute(
            sa.update(TrialGrade)
            .where(TrialGrade.grade_trial_id == grade)
            .values(submitted_at=FINISHED + timedelta(minutes=minutes))
        )
    rewards = dict(
        (g.grade_trial_id, g.reward)
        for g in await session.scalars(sa.select(TrialGrade))
    )
    seen: list = []
    summarize = analyze_judging.summarize

    def capture(grades, configs):
        """Keep the grades the summary was given."""
        seen.extend(grades)
        return summarize(grades, configs)

    monkeypatch.setattr(analyze_judging, "summarize", capture)
    await _read(client, benchmark)
    assert [g[2] for g in seen] == [rewards[second_held], rewards[first_held]]


async def test_the_board_compares_the_judges_that_graded_one_run(
    client, session, users
):
    """A run graded by its own job's judge and regraded by another names both judges and
    their pair on the board, from each grading job's `REWARDKIT_*` selectors."""
    benchmark, final = await _regraded(session)
    grades = list(await session.scalars(sa.select(TrialGrade)))
    [run] = [g for g in grades if g.grade_trial_id == g.run_trial_id]
    [regrade] = [g for g in grades if g is not run]
    for grade, judge, model in (
        (run, "claude-code", "claude-haiku-5-5"),
        (regrade, "codex", "gpt-6-luna"),
    ):
        session.add(
            JobEnv(job_id=grade.grading_job_id, name="REWARDKIT_JUDGE", value=judge)
        )
        session.add(
            JobEnv(job_id=grade.grading_job_id, name="REWARDKIT_MODEL", value=model)
        )
    await session.flush()
    board = (await _read(client, benchmark)).json()["board"]
    judging = board["stats"]["judging"]
    # The run graded twice is named by the board's own key, which the page labels.
    [config] = board["configurations"]
    assert judging["groups"] == [{"config": config["key"], "runs": 1}]
    assert {j["judge"] for j in judging["judges"]} == {
        "claude-code claude-haiku-5-5",
        "codex gpt-6-luna",
    }
    [pair] = judging["pairs"]
    assert pair["runs"] == 1
    # The pair reads b minus a, judges by name: the regrade's 0.8 less the run's 0.5.
    assert (pair["a"], pair["b"]) == (
        "claude-code claude-haiku-5-5",
        "codex gpt-6-luna",
    )
    assert pair["mean_diff"] == pytest.approx(0.3)


async def test_the_board_counts_only_grades_the_viewer_can_read(client, session, users):
    """Another user's private grade of the run is not counted for a viewer who cannot
    read it, as the leaderboard's grade counts leave it out."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    source, run = await _trial(session, group, tasks[0], reward=0.5)
    hidden, graded = await _trial(
        session,
        group,
        tasks[0],
        reward=None,
        member=False,
        submitted_by=STRANGER,
        finished_at=FINISHED + timedelta(days=1),
    )
    hidden.retry_of_trial_id = run.trial_id
    hidden.source_agent_job_id = source.job_id
    graded.owner_only = True
    await session.flush()
    await drain_score_queue(session)
    grades = sa.select(sa.func.count()).select_from(TrialGrade)
    assert await session.scalar(grades) == 2
    board = (await _read(client, benchmark)).json()["board"]
    assert board["stats"]["regrades"] == {"regraded": 0, "graded": 1}


async def test_judge_criteria_sharing_an_id_across_rewards_keep_their_own_keys(
    session, users
):
    """Two reward dimensions may grade criteria under one local id; each keeps its own
    cell, and the primary reward's criteria keep their plain key."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    _, trial = await _trial(session, group, tasks[0], reward=1.0)
    for dimension, score in (("reward", 0.5), ("security", 0.0), ("correctness", 1.0)):
        session.add(
            TrialCriterionResult(
                trial_id=trial.trial_id,
                dimension=dimension,
                criterion_id="quality",
                criterion_name="Quality",
                score=score,
                weight=1.0,
                passed=score >= 0.5,
                status="scored",
                kind="agent",
            )
        )
    await session.flush()
    await drain_score_queue(session)
    board = await _rebuilt(session, benchmark)
    judged = {
        c["key"]: (c["mean"], c["n"])
        for c in board["cells"]
        if c["key"].startswith("judge:")
    }
    assert judged == {
        "judge:quality": (0.5, 1),
        "judge:security/quality": (0.0, 1),
        "judge:correctness/quality": (1.0, 1),
    }


@pytest.mark.parametrize("kind", ["llm", "agent", "jev"])
async def test_every_judge_kind_has_criterion_cells_and_a_check_has_none(
    session, users, kind
):
    """An LLM judge's criteria (`llm`, as verifier ingestion labels them) get cells as
    an agent judge's do; a programmatic check's do not."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    _, trial = await _trial(session, group, tasks[0], reward=1.0)
    for criterion, criterion_kind in (("judged", kind), ("checked", "programmatic")):
        session.add(
            TrialCriterionResult(
                trial_id=trial.trial_id,
                dimension="reward",
                criterion_id=criterion,
                criterion_name=criterion,
                score=1.0,
                weight=1.0,
                passed=True,
                status="scored",
                kind=criterion_kind,
            )
        )
    await session.flush()
    await drain_score_queue(session)
    board = await _rebuilt(session, benchmark)
    judged = {c["key"] for c in board["cells"] if c["key"].startswith("judge:")}
    assert judged == {"judge:judged"}


async def test_saving_a_group_commits_a_marked_placeholder_the_rebuild_builds(
    client, session, users
):
    """A saved group has a board row at once, holding only a definition mark, so the
    page has a board to subscribe to; the rebuild builds into that row."""
    benchmark, _, _ = await _scored(session)
    settings = await _settings(client, benchmark)
    group = comparison_document(
        settings, task_version_to=1, harness_versions={"codex": ["1.0.0"]}
    )
    response = await _save(client, benchmark, settings, group)
    assert response.status_code == 200, response.text
    [placeholder] = [
        r
        for r in await _boards(session, benchmark)
        if str(r.group_id) == group["group_id"]
    ]
    assert placeholder.document == {}
    marks = await analyze_parts.marks_of(session, [placeholder.board_id])
    assert marks[placeholder.board_id][1] == analyze_parts.DEFINITION
    await drain_score_queue(session)
    built = [
        r
        for r in await _boards(session, benchmark)
        if str(r.group_id) == group["group_id"]
    ]
    assert [r.board_id for r in built] == [placeholder.board_id]
    page = await _read(client, benchmark, group_id=group["group_id"])
    assert page.status_code == 200, page.text
    assert page.json()["board"]["group"]["name"] == "Group 2"


async def test_a_failed_rebuild_after_a_group_save_keeps_the_save_and_the_mark(
    client, session, users, monkeypatch
):
    """The save commits whatever the board does; a rebuild that fails leaves the
    group's board marked, and the next rebuild builds it."""
    benchmark, _, _ = await _scored(session)
    await drain_score_queue(session)
    # The suite's requests rebuild what is marked before they run, as the worker would
    # within seconds; this test holds that back until it asks.
    session.info["score_projector"] = False
    settings = await _settings(client, benchmark)
    group = comparison_document(
        settings, task_version_to=1, harness_versions={"codex": ["1.0.0"]}
    )
    assert (await _save(client, benchmark, settings, group)).status_code == 200
    saved = await _settings(client, benchmark)
    assert group["group_id"] in {g["group_id"] for g in saved["groups"]}

    async def broken(*args, **kwargs):
        """Fail as a database or statistics error would."""
        raise RuntimeError("statistics failed")

    real = analyze_stats._refresh_group
    monkeypatch.setattr(analyze_stats, "_refresh_group", broken)
    await rebuild_all_marked(worker_sessions(session))
    [held] = [
        r
        for r in await _boards(session, benchmark)
        if str(r.group_id) == group["group_id"]
    ]
    assert held.document == {}
    assert await analyze_parts.marks_of(session, [held.board_id])
    monkeypatch.setattr(analyze_stats, "_refresh_group", real)
    await rebuild_all_marked(worker_sessions(session))
    [built] = [
        r
        for r in await _boards(session, benchmark)
        if str(r.group_id) == group["group_id"]
    ]
    assert built.document
    assert await analyze_parts.marks_of(session, [built.board_id]) == {}


async def test_a_group_save_builds_nothing_in_its_commit(
    client, session, users, monkeypatch
):
    """The save marks and asks for a rebuild; it does not hold its commit for one."""
    benchmark, _, _ = await _scored(session)
    await drain_score_queue(session)
    settings = await _settings(client, benchmark)
    group = comparison_document(
        settings, task_version_to=1, harness_versions={"codex": ["1.0.0"]}
    )
    calls = []

    async def counted(*args, **kwargs):
        """Count a build the save must not make."""
        calls.append(args)

    monkeypatch.setattr(analyze_stats, "_refresh_group", counted)
    assert (await _save(client, benchmark, settings, group)).status_code == 200
    assert calls == []


async def test_a_save_that_only_removes_a_group_drops_its_board_and_marks_the_rest(
    client, session, users
):
    """A removed group's board goes in the save; the remaining groups and the pairing
    are marked, so the rebuild re-pairs without it."""
    benchmark, _, _ = await _scored(session)
    await drain_score_queue(session)
    settings = await _settings(client, benchmark)
    group = comparison_document(
        settings, task_version_to=1, harness_versions={"codex": ["1.0.0"]}
    )
    assert (await _save(client, benchmark, settings, group)).status_code == 200
    await drain_score_queue(session)
    settings = await _settings(client, benchmark)
    kept = [g for g in settings["groups"] if g["group_id"] != group["group_id"]]
    response = await client.put(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/groups",
        headers=as_user(OWNER),
        json={"version": settings["version"], "groups": kept},
    )
    assert response.status_code == 200, response.text
    boards = await _boards(session, benchmark)
    assert group["group_id"] not in {str(r.group_id) for r in boards}
    assert boards
    marks = await analyze_parts.marks_of(session, [r.board_id for r in boards])
    assert set(marks) == {r.board_id for r in boards} or not marks


async def test_a_group_save_marks_the_judge_pairing(session, users):
    """A save marks the pairing built from the groups before it, so it is rebuilt."""
    benchmark, _ = await _benchmark(session, 1)
    recall = {"c0": 0.9, "c1": 0.5, "c2": 0.1}
    judged = {"c0": 0.8, "c1": 0.55, "c2": 0.2}
    documents = {
        "key": _judge_document(
            IDENTITIES, _graded("ge-a", "recall", recall), {"ge-a": "ge-a"}
        ),
        "judge": _judge_document(
            IDENTITIES,
            _graded("ge-a-llm-judge", "review", judged),
            {"ge-a-llm-judge": "ge-a"},
        ),
    }
    for name, document in documents.items():
        await _stored_board(
            session,
            document,
            benchmark_id=benchmark.benchmark_id,
            group_id=LEGACY_GROUP_ID,
            partition_id=name,
            revision=None,
            trial_ids=[uuid4()],
            run_group_ids=[uuid4()],
        )
    await (await analyze_stats._refresh_judge(session, benchmark)).run(session)
    judge = await session.get(AnalyzeJudgeStats, benchmark.benchmark_id)
    assert judge is not None
    await analyze_stats.mark_saved_groups(session, benchmark, {LEGACY_GROUP_ID})
    assert set(await analyze_parts.marks_of(session, [judge.board_id])) == {
        judge.board_id
    }


async def test_saving_groups_recalculates_only_the_groups_that_changed(
    client, session, users, monkeypatch
):
    """A save holds the benchmark's write lock, so it recalculates the groups it
    changed and leaves the others' stored boards as they are."""
    benchmark, _, _ = await _scored(session)
    settings = await _settings(client, benchmark)
    group = comparison_document(
        settings, task_version_to=1, harness_versions={"codex": ["1.0.0"]}
    )
    assert (await _save(client, benchmark, settings, group)).status_code == 200
    await drain_score_queue(session)
    real, recalculated = analyze_stats._refresh_group, []

    async def spy(session, benchmark, owner, group):
        """Record which group the save recalculates, then recalculate it."""
        recalculated.append(str(group.group_id))
        return await real(session, benchmark, owner, group)

    monkeypatch.setattr(analyze_stats, "_refresh_group", spy)
    settings = await _settings(client, benchmark)
    groups = [
        {**g, "name": "Renamed"} if g["group_id"] == group["group_id"] else g
        for g in settings["groups"]
    ]
    response = await client.put(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/groups",
        headers=as_user(OWNER),
        json={"version": settings["version"], "groups": groups},
    )
    assert response.status_code == 200, response.text
    assert recalculated == []
    await rebuild_all_marked(worker_sessions(session))
    assert recalculated == [group["group_id"]]
    page = await _read(client, benchmark, group_id=group["group_id"])
    assert page.json()["board"]["group"]["name"] == "Renamed"


async def test_a_read_without_a_partition_returns_the_leaderboards_default(
    client, session, users
):
    """With several task-version partitions, the stored rows mark the one `/leaderboard`
    shows first, and `/analyze` with no partition returns it, not the lowest id."""
    benchmark, _, _ = await seed_comparison_evidence(session)
    await drain_score_queue(session)
    settings = await _settings(client, benchmark)
    group = comparison_document(
        settings, task_versions="separate", harness_version_mode="separate"
    )
    assert (await _save(client, benchmark, settings, group)).status_code == 200
    page = (await _leaderboard(client, benchmark, group_id=group["group_id"])).json()
    assert len(page["partitions"]) == 3
    marked = {
        r.partition_id: r.document["group"].get("default")
        for r in await _boards(session, benchmark)
        if str(r.group_id) == group["group_id"]
    }
    assert marked == {
        p["partition_id"]: p["partition_id"] == page["partition_id"]
        for p in page["partitions"]
    }
    board = await _read(client, benchmark, group_id=group["group_id"])
    assert board.json()["board"]["group"]["partition_id"] == page["partition_id"]


async def test_the_stored_board_keeps_no_other_partitions_runs_or_counts(
    session, users
):
    """Other partitions' run ids and trial counts are the owner's view of the group, so
    the stored board, which other viewers read, carries none of them."""
    benchmark, _, _ = await _scored(session)
    await drain_score_queue(session)
    [stored] = await _boards(session, benchmark)
    assert "partitions" not in stored.document["group"]


async def test_a_board_counting_a_run_the_viewers_leaderboard_hides_is_refused(
    client, session, users
):
    """A run is owner-only when one of its jobs is private; its other jobs' trials stay
    readable, so the board also applies the leaderboard's own run rule."""
    benchmark, _, group = await _scored(session)
    await drain_score_queue(session)
    assert (await _read(client, benchmark, user=ADMIN)).status_code == 200
    # As finalize_run_group stores a run whose one private job counted no trial.
    group.owner_only = True
    await session.flush()
    refused = await _read(client, benchmark, user=ADMIN)
    assert refused.status_code == 404
    assert refused.json()["detail"] == "Trials unavailable"
    assert (await _read(client, benchmark)).status_code == 200


async def test_a_task_the_viewer_cannot_see_is_relabelled_everywhere_in_the_board(
    client, session, users, monkeypatch
):
    """As the trial-set read omits tasks the viewer cannot see, the board names such a
    task nowhere: its name becomes an alias and its org is dropped."""
    benchmark, tasks, _ = await _scored(session)
    await drain_score_queue(session)
    hidden = tasks[0]
    # The predicate is stubbed on purpose: the service passes the requesting viewer to
    # it and to `authorize_trial_set`, and `visible_to` is main's shared rule with its
    # own tests; a benchmark grant opens member tasks, so no plain fixture hides one.
    monkeypatch.setattr(
        analyze_stats,
        "visible_to",
        lambda principal: Task.task_id != hidden.task_id,
        raising=False,
    )
    response = await _read(client, benchmark)
    assert response.status_code == 200, response.text
    body = response.json()
    assert hidden.name not in json.dumps(body)
    assert all(task.name in json.dumps(body) for task in tasks[1:])
    [alias] = [t for t in body["board"]["tasks"] if t["name"] == "hidden task 1"]
    assert alias["org"] is None and len(body["board"]["tasks"]) == len(tasks)
    assert {c["task"] for c in body["board"]["cells"]} >= {"hidden task 1"}


async def test_a_hidden_familys_versions_share_one_alias(session, users, monkeypatch):
    """Two versions of one hidden family are one task to the viewer: one alias and no
    skipped number, so the count of hidden versions stays hidden."""
    _, tasks, _ = await _scored(session)
    hidden = tasks[0]
    newer = await _next_version(session, hidden)
    hidden.case_key = newer.case_key = "case-1"
    [moved, *_] = await session.scalars(
        sa.select(Trial).where(Trial.task_id == hidden.task_id)
    )
    moved.task_id = newer.task_id
    await session.flush()
    family = [hidden.task_id, newer.task_id]
    monkeypatch.setattr(
        analyze_stats,
        "visible_to",
        lambda principal: Task.task_id.not_in(family),
        raising=False,
    )
    trials = list(await session.scalars(sa.select(Trial.trial_id)))
    names, cases = await analyze_stats._hidden_tasks(session, None, trials)
    assert names == {f"{hidden.org}/{hidden.name}": "hidden task 1"}
    assert cases == {"case-1": "hidden case 1"}


@pytest.mark.parametrize("case", ["reward", "org"])
async def test_a_hidden_tasks_case_is_replaced_only_where_the_board_names_a_case(
    client, session, users, monkeypatch, case
):
    """A case is any author's string: one equal to a metric key or a field name renames
    only the hidden task's case, never a metric, a key or another field's value."""
    benchmark, tasks, _ = await _scored(session)
    hidden = tasks[0]
    hidden.case_key = case
    await session.flush()
    await drain_score_queue(session)
    monkeypatch.setattr(
        analyze_stats,
        "visible_to",
        lambda principal: Task.task_id != hidden.task_id,
        raising=False,
    )
    body = (await _read(client, benchmark)).json()
    assert {c["key"] for c in body["board"]["cells"]} >= {"reward"}
    [alias] = [t for t in body["board"]["tasks"] if t["name"] == "hidden task 1"]
    assert alias == {
        "task": "hidden task 1",
        "org": None,
        "name": "hidden task 1",
        "case": "hidden case 1",
        "dimensions": ["reward"],
    }


async def _stored_board(session, document, **fields):
    """Insert a board row with these columns and store *document* as its parts."""
    row = AnalyzeGroupStats(**fields)
    session.add(row)
    await session.flush()
    await analyze_parts.store_parts(session, row.board_id, document)


async def _parts(session, board_id):
    """A stored board's part names and their content hashes."""
    rows = await session.execute(
        sa.select(AnalyzeBoardPart.part, AnalyzeBoardPart.digest).where(
            AnalyzeBoardPart.board_id == board_id
        )
    )
    return dict(rows.tuples().all())


def _sorted(document):
    """*document* with its split sections' rows in one order, to compare contents."""
    return {
        **document,
        **{
            section: sorted(
                document[section], key=lambda row: json.dumps(row, sort_keys=True)
            )
            for section in analyze_parts.SPLIT
            if section in document
        },
    }


async def test_a_board_read_from_its_parts_is_the_document_its_refresh_built(
    session, users, monkeypatch
):
    """The parts are the only copy of a board: assembled, they give back every row and
    statistic the refresh built, through a JSONB round trip."""
    built = {}
    real = analyze_stats.store_parts

    async def captured(session, board_id, document):
        """Keep the document a refresh stores, then store it."""
        built[board_id] = json.loads(json.dumps(document))
        return await real(session, board_id, document)

    monkeypatch.setattr(analyze_stats, "store_parts", captured)
    benchmark, _, _ = await _scored(session, THREE)
    await drain_score_queue(session)
    [stored] = await _boards(session, benchmark)
    assert stored.document["cells"] and stored.document["stats"]["task_corr"]
    matrix = await session.scalar(
        sa.select(AnalyzeBoardPart.content).where(
            AnalyzeBoardPart.board_id == stored.board_id,
            AnalyzeBoardPart.part == '["stats", "task_corr"]',
        )
    )
    assert set(matrix) == {"tasks", "r"} and len(matrix["r"]) == 9
    assert _sorted(stored.document) == _sorted(built[stored.board_id])


async def test_the_parts_downgrade_rebuilds_the_document_with_its_matrix_as_rows(
    session, users
):
    """The downgrade's SQL rebuilds each board as the older release stored it: the
    document the parts assemble to, the correlation matrix expanded to pair rows."""
    benchmark, _, _ = await _scored(session, THREE)
    await drain_score_queue(session)
    [stored] = await _boards(session, benchmark)
    await session.execute(
        sa.text("CREATE TEMP TABLE rebuilt (board_id uuid, document jsonb)")
    )
    await session.execute(
        sa.text("INSERT INTO rebuilt VALUES (:id, NULL)"), {"id": stored.board_id}
    )
    await session.execute(
        sa.text(
            BOARD_PARTS["ASSEMBLE"].format(table="rebuilt", pairs=BOARD_PARTS["PAIRS"])
        )
    )
    rebuilt = await session.scalar(sa.text("SELECT document FROM rebuilt"))
    assert len(rebuilt["stats"]["task_corr"]) == 9
    assert rebuilt == stored.document


async def test_a_rank_change_rewrites_no_cell_part_of_the_run_group_it_passes(
    session, users
):
    """One trial completes model-b and lifts it above model-a: model-a's cells are
    unchanged, so every part of them keeps its name and hash (AE5)."""
    benchmark, tasks = await _benchmark(session, 3)
    group = await _launch(session, benchmark, tasks, tasks)
    for model, values in {"model-a": (0.5, 0.5, 0.5), "model-b": (0.6, 0.6)}.items():
        for index, (task, reward) in enumerate(zip(tasks, values, strict=False)):
            await _trial(
                session,
                group,
                task,
                model=model,
                reward=reward,
                finished_at=FINISHED + timedelta(minutes=index),
            )
    await drain_score_queue(session)
    [before] = await _boards(session, benchmark)
    first = _key(before.document, "model-a")
    held = {
        name: digest
        for name, digest in (await _parts(session, before.board_id)).items()
        if json.loads(name)[:2] == ["cells", first]
    }
    await _trial(
        session,
        group,
        tasks[2],
        model="model-b",
        reward=0.6,
        finished_at=FINISHED + timedelta(minutes=5),
    )
    await drain_score_queue(session)
    [after] = await _boards(session, benchmark)
    ranks = {c["model"]: c["rank"] for c in after.document["configurations"]}
    assert ranks["model-b"] < ranks["model-a"]
    assert after.board_id == before.board_id
    assert _key(after.document, "model-a") == first
    now = await _parts(session, after.board_id)
    assert held and {name: now.get(name) for name in held} == held


def test_the_web_parts_fixture_is_what_the_api_splits_its_board_into():
    """The page assembles Zero's parts in TypeScript; its fixture holds the parts this
    splitter writes for the web's stored board, so both read one production shape."""
    root = Path(__file__).parents[3] / "web/src/components/analyze-board/fixtures"
    document = json.loads((root / "stored-board.json").read_text())
    parts = json.loads((root / "stored-board-parts.json").read_text())
    assert parts == [
        {"part": p.part, "digest": p.digest, "content": p.content}
        for p in analyze_parts.split(document)
    ]


def test_a_run_groups_key_follows_its_digest_and_widens_only_on_a_clash():
    """Keys are digest prefixes, eight characters while unique and longer for a clash,
    so they do not move with rank order or with another configuration joining."""
    one, two = "sha256:" + "ab" * 32, "sha256:" + "cd" * 32
    clash = "sha256:" + "ab" * 4 + "ef" * 28
    assert analyze_cells.config_keys([two, one]) == {
        one: "cabababab",
        two: "ccdcdcdcd",
    }
    keys = analyze_cells.config_keys([one, two, clash])
    assert keys[two] == "c" + ("cd" * 32)[:9]
    assert keys[one] != keys[clash] and len(set(keys.values())) == 3


async def test_deleting_a_board_row_deletes_its_parts(session, users):
    """A board row's parts carry only its id, so its delete trigger removes them."""
    benchmark, _, _ = await _scored(session)
    await drain_score_queue(session)
    [stored] = await _boards(session, benchmark)
    assert await _parts(session, stored.board_id)
    await session.execute(
        sa.delete(AnalyzeGroupStats).where(
            AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id
        )
    )
    assert await _parts(session, stored.board_id) == {}


@pytest.mark.usefixtures("sync_enabled")
async def test_zero_serves_a_benchmark_board_to_its_owner_alone_and_no_alias(
    client, session, users
):
    """A custom board is calculated as its owner sees it, so Zero serves it to the owner
    alone; an admin, who may not read owner-only runs, reads REST, as does any alias."""
    benchmark, tasks, _ = await _scored(session)
    await drain_score_queue(session)
    [stored] = await _boards(session, benchmark)

    async def granted(user):
        """Whether `/sync/authorize` grants *user* the board."""
        token = await _sync_token(client, user)
        response = await client.post(
            "/sync/authorize",
            headers={"authorization": f"Bearer {token}"},
            json={"resources": [{"kind": "analyze_board", "id": str(stored.board_id)}]},
        )
        assert response.status_code == 200, response.text
        return bool(response.json()["allowed"])

    assert await granted(OWNER)
    assert not await granted(ADMIN) and not await granted(STRANGER)
    # Another contributor's member task turns private: the owner would see it aliased.
    tasks[0].contributor_id, tasks[0].visibility = STRANGER, TaskVisibility.PRIVATE
    await session.flush()
    assert not await granted(OWNER)
    # The run pass drops the board's key, and the status then tells the owner's page
    # to read REST, which serves the alias.
    await run_list_rows.drain_run_asks(worker_sessions(session))
    status = await client.get(
        f"/custom-benchmarks/{benchmark.benchmark_id}/analyze/status",
        params={"group_id": str(LEGACY_GROUP_ID)},
        headers=as_user(OWNER),
    )
    assert status.status_code == 200 and status.json()["replicated"] is False


async def test_the_status_read_gives_a_boards_ids_and_flags_under_its_read_rule(
    client, session, users
):
    """The status route serves what the page polls without the document, to the same
    viewers as the board read; another user is refused as the board read refuses."""
    benchmark, _, _ = await _scored(session)
    await drain_score_queue(session)
    [stored] = await _boards(session, benchmark)
    path = f"/custom-benchmarks/{benchmark.benchmark_id}/analyze/status"
    params = {"group_id": str(LEGACY_GROUP_ID)}
    owned = await client.get(path, params=params, headers=as_user(OWNER))
    assert owned.status_code == 200, owned.text
    body = owned.json()
    assert body["board_id"] == str(stored.board_id) and body["replicated"] is True
    assert body["scores_updating"] is False and "board" not in body
    board = (await _read(client, benchmark)).json()
    assert board["board_id"] == body["board_id"]
    assert body["regrades"] == board["board"]["stats"]["regrades"]
    refused = await client.get(path, params=params, headers=as_user(STRANGER))
    assert (
        refused.status_code
        == (await _read(client, benchmark, user=STRANGER)).status_code
    )
    assert refused.status_code == 404


async def test_a_stored_board_of_a_group_no_longer_saved_is_not_served(
    client, session, users
):
    """A row can outlive its group when the save's refresh fails; the read serves only
    the benchmark's saved groups."""
    benchmark, _, _ = await _scored(session)
    await drain_score_queue(session)
    [legacy] = await _boards(session, benchmark)
    removed = "22222222-2222-4222-8222-222222222222"
    session.add(
        AnalyzeGroupStats(
            benchmark_id=benchmark.benchmark_id,
            group_id=removed,
            partition_id="",
            revision=legacy.revision,
            trial_ids=legacy.trial_ids,
            run_group_ids=legacy.run_group_ids,
        )
    )
    await session.flush()
    assert (await _read(client, benchmark, group_id=removed)).status_code == 404


async def test_a_refresh_holding_a_removed_group_drops_its_board(
    client, session, users
):
    """A score refresh that loaded the benchmark before a save removed a group still
    recalculates it; the judge step reads the saved groups again and drops it."""
    benchmark, _, _ = await _scored(session)
    await drain_score_queue(session)
    settings = await _settings(client, benchmark)
    group = comparison_document(
        settings, task_version_to=1, harness_versions={"codex": ["1.0.0"]}
    )
    assert (await _save(client, benchmark, settings, group)).status_code == 200
    kept = [
        g
        for g in await stored_groups(session, benchmark)
        if g["group_id"] != group["group_id"]
    ]
    # As the save commits while this refresh holds its earlier copy of the benchmark.
    await store_groups(session, benchmark, kept)
    await build_benchmark_boards(session, benchmark)
    groups = {str(r.group_id) for r in await _boards(session, benchmark)}
    assert group["group_id"] not in groups


async def test_a_refresh_holding_an_earlier_group_definition_stores_the_saved_one(
    client, session, users
):
    """A score refresh that loaded the benchmark before a save changed a group rebuilds
    that group from the saved definition, not from its earlier copy."""
    benchmark, _, _ = await _scored(session)
    await drain_score_queue(session)
    settings = await _settings(client, benchmark)
    group = comparison_document(
        settings, task_version_to=1, harness_versions={"codex": ["1.0.0"]}
    )
    assert (await _save(client, benchmark, settings, group)).status_code == 200
    renamed = [
        {**g, "name": "Renamed"} if g["group_id"] == group["group_id"] else g
        for g in await stored_groups(session, benchmark)
    ]
    # As the save commits while this refresh holds its earlier copy of the benchmark.
    await store_groups(session, benchmark, renamed)
    await build_benchmark_boards(session, benchmark)
    names = {
        r.document["group"]["name"]
        for r in await _boards(session, benchmark)
        if str(r.group_id) == group["group_id"]
    }
    assert names == {"Renamed"}


async def test_removing_a_member_recalculates_an_untouched_benchmarks_board(
    client, session, users
):
    """An untouched benchmark's board compares its member list, so a member edit marks
    it and the rebuild recalculates it."""
    benchmark, tasks, _ = await _scored(session)
    await drain_score_queue(session)
    ids = [str(task.task_id) for task in tasks]
    response = await client.put(
        f"/custom-benchmarks/{benchmark.benchmark_id}/tasks",
        headers=as_user(OWNER),
        json={"task_ids": ids[:2], "expected_task_ids": ids},
    )
    assert response.status_code == 200, response.text
    await rebuild_all_marked(worker_sessions(session))
    [board] = await _boards(session, benchmark)
    assert len(board.document["tasks"]) == 2


async def test_replacing_the_members_recalculates_the_board_once(
    session, users, monkeypatch
):
    """A replacement appends new members, then rewrites the list; only the final
    list is worth a recalculation."""
    benchmark, tasks = await _benchmark(session, 3)
    await session.execute(
        sa.delete(CustomBenchmarkTask).where(
            CustomBenchmarkTask.task_id == tasks[2].task_id
        )
    )
    calls = []

    async def counted(_session, benchmark, _removed=()) -> None:
        """Record each recalculation the member writes ask for."""
        calls.append(benchmark.benchmark_id)

    monkeypatch.setattr(analyze_stats, "mark_member_boards", counted)
    owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    references = [(task.task_id, task.digest) for task in tasks]
    await replace_owned_tasks(session, owner, benchmark.benchmark_id, references)
    assert calls == [benchmark.benchmark_id]


async def test_saving_leaderboard_settings_recalculates_an_untouched_benchmarks_board(
    client, session, users
):
    """An untouched benchmark's board counts the tasks its leaderboard settings select,
    so a settings save recalculates it."""
    benchmark, tasks, _ = await _scored(session)
    await drain_score_queue(session)
    path = f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/settings"
    current = await client.get(path, headers=as_user(OWNER))
    assert current.status_code == 200, current.text
    saved = await client.put(
        path,
        headers=as_user(OWNER),
        json={
            "version": current.json()["version"],
            "task_ids": [str(task.task_id) for task in tasks[:2]],
        },
    )
    assert saved.status_code == 200, saved.text
    await rebuild_all_marked(worker_sessions(session))
    [board] = await _boards(session, benchmark)
    assert len(board.document["tasks"]) == 2


async def test_a_member_edit_recalculates_a_kept_legacy_groups_board(
    client, session, users
):
    """A benchmark that saved groups and kept its legacy one still compares the member
    list there, so a member edit recalculates that board too."""
    benchmark, tasks, _ = await _scored(session)
    await drain_score_queue(session)
    settings = await _settings(client, benchmark)
    group = comparison_document(
        settings, task_version_to=1, harness_versions={"codex": ["1.0.0"]}
    )
    assert (await _save(client, benchmark, settings, group)).status_code == 200
    ids = [str(task.task_id) for task in tasks]
    response = await client.put(
        f"/custom-benchmarks/{benchmark.benchmark_id}/tasks",
        headers=as_user(OWNER),
        json={"task_ids": ids[:2], "expected_task_ids": ids},
    )
    assert response.status_code == 200, response.text
    await rebuild_all_marked(worker_sessions(session))
    [legacy] = [
        r
        for r in await _boards(session, benchmark)
        if str(r.group_id) == str(LEGACY_GROUP_ID)
    ]
    assert len(legacy.document["tasks"]) == 2


async def test_a_refresh_holding_earlier_leaderboard_settings_stores_the_saved_ones(
    session, users
):
    """A score refresh that loaded the benchmark before a settings save rebuilds the
    legacy board from the saved selection, not from its earlier copy."""
    benchmark, tasks, _ = await _scored(session)
    await drain_score_queue(session)
    # As the settings save commits while this refresh holds its earlier benchmark.
    await session.execute(
        sa.update(CustomBenchmark)
        .where(CustomBenchmark.benchmark_id == benchmark.benchmark_id)
        .values(leaderboard_task_ids=[task.task_id for task in tasks[:2]])
        .execution_options(synchronize_session=False)
    )
    await build_benchmark_boards(session, benchmark)
    [board] = await _boards(session, benchmark)
    assert len(board.document["tasks"]) == 2


async def test_deleting_a_member_task_version_recalculates_its_benchmarks_boards(
    client, session, users, monkeypatch
):
    """Deleting a version takes its runs and memberships, after which no score refresh
    can find the benchmark, so the delete recalculates the boards that held it."""

    async def freed(*_args) -> int:
        """Nothing to free in a test."""
        return 0

    monkeypatch.setattr(owned_run_deletion, "_purge_bucket", freed)
    monkeypatch.setattr(owned_run_deletion, "_purge_local", freed)
    benchmark, tasks, _ = await _scored(session)
    await drain_score_queue(session)
    # Only a private version is deleted; the owner's private save is one.
    task_id = tasks[0].task_id
    await session.execute(
        sa.update(Task)
        .where(Task.task_id == task_id)
        .values(visibility=TaskVisibility.PRIVATE)
    )
    path = f"/tasks/{task_id}/delete"
    preview = await client.post(f"{path}/preview", headers=as_user(OWNER))
    assert preview.status_code == 200, preview.text
    deleted = await client.post(
        path,
        json={"preview_token": preview.json()["preview_token"]},
        headers=as_user(OWNER),
    )
    assert deleted.status_code == 200, deleted.text
    session.expire_all()
    await session.refresh(benchmark)
    await rebuild_all_marked(worker_sessions(session))
    [board] = await _boards(session, benchmark)
    assert len(board.document["tasks"]) == 2
    assert (await _read(client, benchmark)).status_code == 200


async def _unrun_member(session, benchmark, ordinal):
    """A private owner version listed at *ordinal* that no configuration ran."""
    task = Task(
        org=OWNER,
        name=f"t-{uuid4().hex[:6]}",
        version=1,
        digest=f"sha256:{uuid4().hex}{uuid4().hex}",
        archive_digest=f"sha256:{uuid4().hex}{uuid4().hex}",
        contributor_id=OWNER,
        title="A member nobody ran",
        visibility=TaskVisibility.PRIVATE,
    )
    session.add(task)
    await session.flush()
    session.add(
        CustomBenchmarkTask(
            benchmark_id=benchmark.benchmark_id,
            ordinal=ordinal,
            task_id=task.task_id,
            task_digest=task.digest,
        )
    )
    await session.flush()
    return task


async def _delete_version(client, task):
    """Delete a task version through its preview, as the owner's page does."""
    path = f"/tasks/{task.task_id}/delete"
    preview = await client.post(f"{path}/preview", headers=as_user(OWNER))
    assert preview.status_code == 200, preview.text
    deleted = await client.post(
        path,
        json={"preview_token": preview.json()["preview_token"]},
        headers=as_user(OWNER),
    )
    assert deleted.status_code == 200, deleted.text


async def _group_naming(client, session, benchmark, task):
    """Save a comparison group over every member, *task* included; returns its id."""
    settings = await _settings(client, benchmark)
    group = comparison_document(
        settings, task_version_to=1, harness_versions={"codex": ["1.0.0"]}
    )
    assert str(task.task_id) in group["task_ids"]
    assert (await _save(client, benchmark, settings, group)).status_code == 200
    await rebuild_all_marked(worker_sessions(session))
    assert (await _read(client, benchmark, group["group_id"])).status_code == 200
    return group["group_id"]


async def _compares(client, benchmark, group_id, task):
    """Whether saved group *group_id* still compares *task*'s family, as its editor
    reports it."""
    settings = await _settings(client, benchmark)
    group = next(g for g in settings["groups"] if g["group_id"] == group_id)
    named = {t["task_id"]: t["task_name"] for t in settings["tasks"]}
    return task.name in {named.get(str(task_id)) for task_id in group["task_ids"]}


async def test_deleting_a_member_no_one_ran_recalculates_the_board_that_listed_it(
    client, session, users, monkeypatch
):
    """A member no configuration ran leaves every configuration incomplete; deleting it
    recalculates the board, whose configurations then cover every member."""

    async def freed(*_args) -> int:
        """Nothing to free in a test."""
        return 0

    monkeypatch.setattr(owned_run_deletion, "_purge_bucket", freed)
    monkeypatch.setattr(owned_run_deletion, "_purge_local", freed)
    benchmark, tasks, _ = await _scored(session)
    unrun = await _unrun_member(session, benchmark, len(tasks))
    await drain_score_queue(session)
    board = await _rebuilt(session, benchmark)
    assert not any(c["complete"] for c in board["configurations"])
    await _delete_version(client, unrun)
    session.expire_all()
    await session.refresh(benchmark)
    await rebuild_all_marked(worker_sessions(session))
    [row] = await _boards(session, benchmark)
    assert all(c["complete"] for c in row.document["configurations"])


async def test_deleting_a_member_a_saved_group_names_keeps_its_board_without_it(
    client, session, users, monkeypatch
):
    """Deleting a member a saved group names takes only that task from the group: its
    board is rebuilt over the rest, as if the task had never been there."""

    async def freed(*_args) -> int:
        """Nothing to free in a test."""
        return 0

    monkeypatch.setattr(owned_run_deletion, "_purge_bucket", freed)
    monkeypatch.setattr(owned_run_deletion, "_purge_local", freed)
    benchmark, tasks, _ = await _scored(session)
    unrun = await _unrun_member(session, benchmark, len(tasks))
    await drain_score_queue(session)
    await session.commit()
    group_id = await _group_naming(client, session, benchmark, unrun)
    await _delete_version(client, unrun)
    await rebuild_all_marked(worker_sessions(session))
    assert (await _read(client, benchmark, group_id)).status_code == 200
    assert not await _compares(client, benchmark, group_id, unrun)


async def test_a_groups_stored_board_stops_covering_a_removed_member_that_ran(
    client, session, users
):
    """A saved group's stored board records the tasks it compares; a removed member
    that ran leaves that record, so a reader who cannot see it still gets the board."""
    benchmark, tasks, _ = await _scored(session)
    await drain_score_queue(session)
    await session.commit()
    group_id = await _group_naming(client, session, benchmark, tasks[-1])
    owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    kept = [task.task_id for task in tasks[:-1]]
    await set_member_order(
        session, owner, benchmark.benchmark_id, kept, [t.task_id for t in tasks]
    )
    await session.commit()
    await rebuild_all_marked(worker_sessions(session))
    stored = [
        b for b in await _boards(session, benchmark) if str(b.group_id) == group_id
    ]
    assert stored and all(tasks[-1].task_id not in b.task_ids for b in stored)
    assert all(set(kept) <= set(b.task_ids) for b in stored)


async def test_a_removed_members_failed_refresh_leaves_its_former_groups_status(
    client, session, users
):
    """A saved group's status flags cover the families it still compares: a removed
    member's failed score refresh no longer marks that group's board stale."""
    benchmark, tasks, _ = await _scored(session)
    await drain_score_queue(session)
    await session.commit()
    group_id = await _group_naming(client, session, benchmark, tasks[-1])
    owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    kept = [task.task_id for task in tasks[:-1]]
    await set_member_order(
        session, owner, benchmark.benchmark_id, kept, [t.task_id for t in tasks]
    )
    await session.commit()
    await rebuild_all_marked(worker_sessions(session))
    # As in the rounds flag test: hold the row the in-transaction projector would drain.
    session.info["score_projector"] = False
    session.add(
        ScoreRefreshQueue(
            task_org=tasks[-1].org,
            task_name=tasks[-1].name,
            failed_at=sa.func.clock_timestamp(),
            last_error="boom",
        )
    )
    await session.flush()
    status = await client.get(
        f"/custom-benchmarks/{benchmark.benchmark_id}/analyze/status",
        params={"group_id": group_id},
        headers=as_user(OWNER),
    )
    assert status.status_code == 200, status.text
    assert status.json()["scores_stale"] is False


async def test_a_version_reached_only_through_a_run_is_not_offered_to_groups(
    client, session, users
):
    """A version no benchmark lists, though one of its launches ran it, is not one of
    the benchmark's tasks, so a saved group cannot choose it."""
    benchmark, tasks, launch = await _scored(session)
    ran = Task(
        org=OWNER,
        name=f"t-{uuid4().hex[:6]}",
        version=1,
        digest=f"sha256:{uuid4().hex}{uuid4().hex}",
        archive_digest=f"sha256:{uuid4().hex}{uuid4().hex}",
        contributor_id=OWNER,
        title="A version only a run reached",
        visibility=TaskVisibility.PRIVATE,
    )
    session.add(ran)
    await session.flush()
    session.add(
        RunGroupTask(
            group_id=launch.group_id,
            ordinal=len(tasks),
            task_id=ran.task_id,
            task_digest=ran.digest,
            archive_digest=ran.archive_digest,
        )
    )
    await _trial(
        session, launch, ran, model="model-a", reward=0.5, finished_at=FINISHED
    )
    await drain_score_queue(session)
    await session.commit()
    settings = await _settings(client, benchmark)
    assert ran.name not in {t["task_name"] for t in settings["tasks"]}
    assert {t["task_name"] for t in settings["tasks"]} == {t.name for t in tasks}


async def test_a_benchmark_created_empty_stores_its_legacy_board(
    client, session, users
):
    """A benchmark created with no members stores its legacy group's empty board, so
    the Analyze tab reads it rather than a 404 (Codex review, PR 1174)."""
    benchmark = await create_custom_benchmark(
        session,
        Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
        BenchmarkFields(
            name=f"empty-{uuid4().hex[:6]}",
            description="",
            domain_keys=("software_computing",),
            capability_keys=("coding_software_maintenance",),
            environment_keys=(),
            tags=(),
        ),
    )
    await session.commit()
    assert (await _read(client, benchmark)).status_code == 200


async def test_deleting_a_version_refreshes_its_benchmarks_in_id_order(
    session, users, monkeypatch
):
    """A version delete refreshes its benchmarks by id, so two deletes sharing them take
    the boards' locks in one order and cannot deadlock (Codex review, PR 1174)."""
    task = Task(
        org=OWNER,
        name=f"t-{uuid4().hex[:6]}",
        version=1,
        digest=f"sha256:{uuid4().hex}{uuid4().hex}",
        archive_digest=f"sha256:{uuid4().hex}{uuid4().hex}",
        contributor_id=OWNER,
        title="A version two benchmarks list",
    )
    session.add(task)
    await session.flush()
    # The larger id goes in first, so the table's own order is not the ids' order.
    for lead in "f0":
        benchmark = CustomBenchmark(
            benchmark_id=UUID(lead + uuid4().hex[1:]),
            owner_id=OWNER,
            name=f"order-{uuid4().hex[:6]}",
            domain_keys=["software_computing"],
            capability_keys=["coding_software_maintenance"],
            taxonomy_version="v1",
        )
        session.add(benchmark)
        await session.flush()
        session.add(
            CustomBenchmarkTask(
                benchmark_id=benchmark.benchmark_id,
                ordinal=0,
                task_id=task.task_id,
                task_digest=task.digest,
            )
        )
        await session.flush()
    refreshed: list[UUID] = []

    async def record(_session, benchmark, _versions, *, cause: str = "") -> None:
        """Note which benchmark is refreshed, in order."""
        refreshed.append(benchmark.benchmark_id)
        assert cause == "removal"

    monkeypatch.setattr(task_deletion, "mark_member_boards", record)
    await task_deletion.remove_version(session, task)
    assert len(refreshed) == 2
    assert refreshed == sorted(refreshed)


@pytest.mark.parametrize("edit", ["order", "replace"])
async def test_dropping_a_member_a_saved_group_names_keeps_its_board_without_it(
    client, session, users, edit
):
    """Either member rewrite that drops a member takes only that task from the saved
    groups naming it; their boards are rebuilt over the rest."""
    benchmark, tasks, _ = await _scored(session)
    unrun = await _unrun_member(session, benchmark, len(tasks))
    await drain_score_queue(session)
    await session.commit()
    group_id = await _group_naming(client, session, benchmark, unrun)
    owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    kept = [task.task_id for task in tasks]
    if edit == "order":
        await set_member_order(
            session, owner, benchmark.benchmark_id, kept, [*kept, unrun.task_id]
        )
    else:
        await replace_owned_tasks(
            session,
            owner,
            benchmark.benchmark_id,
            [(task.task_id, task.digest) for task in tasks],
        )
    await session.commit()
    await rebuild_all_marked(worker_sessions(session))
    assert (await _read(client, benchmark, group_id)).status_code == 200
    assert not await _compares(client, benchmark, group_id, unrun)


async def _next_version(session, task):
    """The next version of *task*'s family, which *task* now points to."""
    newer = Task(
        org=task.org,
        name=task.name,
        version=task.version + 1,
        digest=f"sha256:{uuid4().hex}{uuid4().hex}",
        archive_digest=f"sha256:{uuid4().hex}{uuid4().hex}",
        contributor_id=OWNER,
        title=task.title,
        visibility=TaskVisibility.PRIVATE,
    )
    session.add(newer)
    await session.flush()
    task.superseded_by_task_id = newer.task_id
    await session.flush()
    return newer


@pytest.mark.parametrize("edit", ["order", "delete"])
async def test_dropping_another_version_of_a_named_family_drops_it_from_the_group(
    client, session, users, monkeypatch, edit
):
    """A saved group names a family by the version it was saved with; dropping or
    deleting the member's newer version takes the family from the group, which stays."""

    async def freed(*_args) -> int:
        """Nothing to free in a test."""
        return 0

    monkeypatch.setattr(owned_run_deletion, "_purge_bucket", freed)
    monkeypatch.setattr(owned_run_deletion, "_purge_local", freed)
    benchmark, tasks, _ = await _scored(session)
    first = await _unrun_member(session, benchmark, len(tasks))
    await drain_score_queue(session)
    await session.commit()
    group_id = await _group_naming(client, session, benchmark, first)
    owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    second = await _next_version(session, first)
    await repoint_members(session, owner, first, second)
    await session.commit()
    await rebuild_all_marked(worker_sessions(session))
    assert (await _read(client, benchmark, group_id)).status_code == 200
    assert await _compares(client, benchmark, group_id, first)
    if edit == "order":
        kept = [task.task_id for task in tasks]
        await set_member_order(
            session, owner, benchmark.benchmark_id, kept, [*kept, second.task_id]
        )
        await session.commit()
    else:
        await _delete_version(client, second)
    await rebuild_all_marked(worker_sessions(session))
    assert (await _read(client, benchmark, group_id)).status_code == 200
    assert not await _compares(client, benchmark, group_id, first)


async def test_adding_another_version_of_a_named_family_restores_it_to_the_group(
    client, session, users
):
    """A family that left the benchmark returns to the saved group naming it once
    another version of that family is added."""
    benchmark, tasks, _ = await _scored(session)
    first = await _unrun_member(session, benchmark, len(tasks))
    await drain_score_queue(session)
    await session.commit()
    group_id = await _group_naming(client, session, benchmark, first)
    # Made first: a new version queues its family, whose scoring refreshes the boards.
    second = await _next_version(session, first)
    await session.commit()
    owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    kept = [task.task_id for task in tasks]
    await set_member_order(
        session, owner, benchmark.benchmark_id, kept, [*kept, first.task_id]
    )
    await session.commit()
    await rebuild_all_marked(worker_sessions(session))
    assert (await _read(client, benchmark, group_id)).status_code == 200
    assert not await _compares(client, benchmark, group_id, first)
    await append_owned_tasks(
        session, owner, benchmark.benchmark_id, [(second.task_id, second.digest)]
    )
    await session.commit()
    await rebuild_all_marked(worker_sessions(session))
    assert (await _read(client, benchmark, group_id)).status_code == 200
    assert await _compares(client, benchmark, group_id, first)


async def test_re_adding_a_dropped_member_restores_it_to_the_saved_group(
    client, session, users
):
    """A member a saved group names, dropped and then appended again, is compared by
    the group again; the board is recalculated each time."""
    benchmark, tasks, _ = await _scored(session)
    unrun = await _unrun_member(session, benchmark, len(tasks))
    await drain_score_queue(session)
    await session.commit()
    group_id = await _group_naming(client, session, benchmark, unrun)
    owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    kept = [task.task_id for task in tasks]
    await set_member_order(
        session, owner, benchmark.benchmark_id, kept, [*kept, unrun.task_id]
    )
    await session.commit()
    await rebuild_all_marked(worker_sessions(session))
    assert (await _read(client, benchmark, group_id)).status_code == 200
    assert not await _compares(client, benchmark, group_id, unrun)
    await append_owned_tasks(
        session, owner, benchmark.benchmark_id, [(unrun.task_id, unrun.digest)]
    )
    await session.commit()
    await rebuild_all_marked(worker_sessions(session))
    assert (await _read(client, benchmark, group_id)).status_code == 200
    assert await _compares(client, benchmark, group_id, unrun)


async def _nothing(*_args) -> analyze_stats.Computed:
    """A step a test leaves out: nothing to lock and nothing to store."""
    return analyze_stats.Computed(analyze_stats._nothing, analyze_stats._nothing)


async def test_a_refresh_named_for_one_benchmark_loads_that_benchmark_alone(
    session, users, monkeypatch
):
    """A rebuild is named by its benchmark's id, so it reads its own benchmark row, not
    every benchmark holding the family."""
    first, tasks, _ = await _scored(session)
    for index in range(3):
        other = CustomBenchmark(
            owner_id=OWNER,
            name=f"copy-{index}-{uuid4().hex[:6]}",
            domain_keys=["software_computing"],
            capability_keys=["coding_software_maintenance"],
            taxonomy_version="v1",
        )
        session.add(other)
        await session.flush()
        session.add(
            CustomBenchmarkTask(
                benchmark_id=other.benchmark_id,
                ordinal=0,
                task_id=tasks[0].task_id,
                task_digest=tasks[0].digest,
            )
        )
    await session.flush()
    loaded = []

    def on_load(target, _context) -> None:
        """Record each benchmark row read from the database."""
        loaded.append(target.benchmark_id)

    async def record(_session, benchmark, *_args) -> analyze_stats.Computed:
        """Record the build instead of making it."""
        loaded.append(benchmark.benchmark_id)
        return await _nothing()

    monkeypatch.setattr(analyze_stats, "_refresh_group", record)
    monkeypatch.setattr(analyze_stats, "_refresh_judge", _nothing)
    for target in (first, other):
        await analyze_stats.mark_boards(
            session,
            (
                await analyze_stats._benchmark_boards(
                    session,
                    {target.benchmark_id: None},
                    {(tasks[0].org, tasks[0].name)},
                )
            )[target.benchmark_id],
        )
    await session.flush()
    # The commits of the rebuild project any queued family, which loads every holder.
    await drain_score_queue(session, rebuild=False)
    session.expunge_all()
    sa.event.listen(CustomBenchmark, "load", on_load)
    try:
        await analyze_stats.rebuild_benchmark(
            worker_sessions(session), first.benchmark_id
        )
    finally:
        sa.event.remove(CustomBenchmark, "load", on_load)
    assert set(loaded) == {first.benchmark_id}


async def test_the_judge_rows_trials_are_only_those_of_boards_it_pairs(session, users):
    """A board the judge pairing draws no value from adds none of its trials or runs to
    the judge row, so a run only that board counts refuses no other board's reader."""
    benchmark, _ = await _benchmark(session, 1)
    recall = {"c0": 0.9, "c1": 0.5, "c2": 0.1}
    judged = {"c0": 0.8, "c1": 0.55, "c2": 0.2}
    identities = IDENTITIES
    documents = {
        "key": _judge_document(
            identities, _graded("ge-a", "recall", recall), {"ge-a": "ge-a"}
        ),
        "judge": _judge_document(
            identities,
            _graded("ge-a-llm-judge", "review", judged),
            {"ge-a-llm-judge": "ge-a"},
        ),
        # A board whose tasks name no case: the pairing reads nothing from it.
        "other": _judge_document(
            identities, [("c0", "loose", "reward", 1.0, 1)], {"loose": None}
        ),
    }
    trials = {name: [uuid4()] for name in documents}
    runs = {name: [uuid4()] for name in documents}
    for name, document in documents.items():
        await _stored_board(
            session,
            document,
            benchmark_id=benchmark.benchmark_id,
            group_id=LEGACY_GROUP_ID,
            partition_id=name,
            revision=None,
            trial_ids=trials[name],
            run_group_ids=runs[name],
        )
    await (await analyze_stats._refresh_judge(session, benchmark)).run(session)
    judge = await session.get(AnalyzeJudgeStats, benchmark.benchmark_id)
    assert set(judge.trial_ids) == {*trials["key"], *trials["judge"]}
    assert set(judge.run_group_ids) == {*runs["key"], *runs["judge"]}


async def test_two_boards_tying_on_a_judge_cell_resolve_it_the_same_way(session, users):
    """Two boards counting as many trials for one grader's cell tie; the pairing takes
    the first in group and partition order, not whichever row was read first."""
    benchmark, _ = await _benchmark(session, 1)
    identities = IDENTITIES
    judged = {"c0": 0.8, "c1": 0.55, "c2": 0.2}

    def key(recall):
        """A recall grader's board with these rewards, one trial per cell."""
        return _judge_document(
            identities, _graded("ge-a", "recall", recall), {"ge-a": "ge-a"}
        )

    # Inserted out of partition order, so a read with no ORDER BY meets "key-z" first.
    documents = {
        "key-z": key({"c0": 0.1, "c1": 0.5, "c2": 0.9}),
        "judge": _judge_document(
            identities,
            _graded("ge-a-llm-judge", "review", judged),
            {"ge-a-llm-judge": "ge-a"},
        ),
        "key-a": key({"c0": 0.9, "c1": 0.5, "c2": 0.1}),
    }
    trials = {name: [uuid4()] for name in documents}
    for name, document in documents.items():
        await _stored_board(
            session,
            document,
            benchmark_id=benchmark.benchmark_id,
            group_id=LEGACY_GROUP_ID,
            partition_id=name,
            revision=None,
            trial_ids=trials[name],
            run_group_ids=[uuid4()],
        )
    await (await analyze_stats._refresh_judge(session, benchmark)).run(session)
    judge = await session.get(AnalyzeJudgeStats, benchmark.benchmark_id)
    assert set(judge.trial_ids) == {*trials["key-a"], *trials["judge"]}


def test_the_analyze_route_declares_its_response_envelope(api_app):
    """The stored documents stay registry-keyed mappings; the envelope is typed."""
    schema = api_app.openapi()
    ok = schema["paths"]["/custom-benchmarks/{benchmark_id}/analyze"]["get"][
        "responses"
    ]["200"]
    ref = ok["content"]["application/json"]["schema"]["$ref"].rsplit("/", 1)[-1]
    assert set(schema["components"]["schemas"][ref]["properties"]) == {
        "board_id",
        "judge_board_id",
        "computed_at",
        "scores_updating",
        "scores_stale",
        "board",
        "judge",
    }


async def test_board_statistics_leave_the_event_loop_free(session, users, monkeypatch):
    """Recalculating a board takes seconds of numpy work, which runs off the event
    loop so the API keeps serving other requests meanwhile."""
    benchmark, _, _ = await _scored(session)
    await drain_score_queue(session)
    real, calls = analyze_stats.group_statistics, []

    def slow(*args):
        """The real statistics, after a blocking pause as long as a large group's."""
        calls.append(1)
        time.sleep(0.3)
        return real(*args)

    monkeypatch.setattr(analyze_stats, "group_statistics", slow)
    gaps, done = [], asyncio.Event()

    async def tick():
        """Record how long the loop goes between 10 ms sleeps."""
        last = time.monotonic()
        while not done.is_set():
            await asyncio.sleep(0.01)
            now = time.monotonic()
            gaps.append(now - last)
            last = now

    # Earlier tests' garbage is collected and frozen first: in a shared pytest process a
    # full collection of it took 0.37 s (1.08M objects) and landed in the window.
    gc.collect()
    gc.freeze()
    try:
        ticker = asyncio.create_task(tick())
        await build_benchmark_boards(session, benchmark)
        done.set()
        await ticker
    finally:
        gc.unfreeze()
    assert calls and max(gaps) < 0.2


async def test_two_refreshes_of_one_benchmarks_judge_pairing_take_turns(
    isolated_engine, monkeypatch
):
    """Two groups of one benchmark finishing together both re-pair its judge row; the
    second waits for the first's commit instead of failing on the same key."""
    owner = Principal(user_id="judge-race-owner", role=Role.CONTRIBUTOR)
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id=owner.user_id, role=Role.CONTRIBUTOR, display_name="J"))
        await seed.flush()
        benchmark = await create_custom_benchmark(
            seed,
            owner,
            BenchmarkFields(
                name="judge race",
                description="",
                domain_keys=("software_computing",),
                capability_keys=("coding_software_maintenance",),
                environment_keys=(),
                tags=(),
            ),
        )
        await seed.commit()
    # Only the pairing's inputs are stood in; the delete, insert and commits are real.
    monkeypatch.setattr(analyze_stats, "_judge_values", lambda _: ([1], set()))
    monkeypatch.setattr(analyze_stats, "judge_agreement", lambda *_: {"n": 1})
    async with factory() as first, factory() as second:
        await (await analyze_stats._refresh_judge(first, benchmark)).run(first)

        async def refresh_second():
            """The other group's commit re-pairing the same benchmark."""
            await (await analyze_stats._refresh_judge(second, benchmark)).run(second)
            await second.commit()

        racing = asyncio.create_task(refresh_second())
        await asyncio.sleep(0.3)
        await first.commit()
        await asyncio.wait_for(racing, 10)
    async with factory() as check:
        rows = await check.scalars(
            sa.select(AnalyzeJudgeStats).where(
                AnalyzeJudgeStats.benchmark_id == benchmark.benchmark_id
            )
        )
        assert len(list(rows)) == 1


async def test_the_board_read_selects_none_of_the_stored_page_columns(
    client, session, users
):
    """The board draws from the document, so a read never loads the stored page, its
    row orders or the groups-summary entry beside it."""
    benchmark, _, _ = await seed_comparison_evidence(session)
    await drain_score_queue(session)
    settings = await _settings(client, benchmark)
    group = comparison_document(settings)
    assert (await _save(client, benchmark, settings, group)).status_code == 200
    # The test client's commit runs a marked board's rebuild, which is not the read.
    await drain_score_queue(session)
    with statement_log(session) as statements:
        board = await _read(client, benchmark, group_id=group["group_id"])
    assert board.status_code == 200, board.text
    assert [s for s in statements if "FROM analyze_group_stats" in s]
    loaded = r"analyze_group_stats\.(page|page_orders|group_summary)\b"
    assert not [s for s in statements if re.search(loaded, s)]


@pytest.fixture
def starts(monkeypatch):
    """The (kind, owner) pairs the process asked to rebuild, in order."""
    from ge_api.services import analyze_rebuild

    asked: list[tuple[str, UUID]] = []

    async def starter(kind, owner_id, _run_finished) -> None:
        """Record the start instead of calling Temporal."""
        asked.append((kind, owner_id))

    monkeypatch.setattr(analyze_rebuild, "_starter", starter)
    return asked


async def _mark_all(session, benchmark, why="data"):
    """Mark every board of the benchmark and commit, as a job end would."""
    boards = [r.board_id for r in await _boards(session, benchmark)]
    await analyze_parts.mark_boards(session, boards, why)
    await session.flush()
    return boards


async def test_reading_a_marked_board_starts_nothing_and_answers_at_once(
    client, session, users, starts
):
    """The mark is the demand: a read that sees it serves the stored board, flagged as
    updating, and asks for no rebuild."""
    from ge_api.services import analyze_rebuild

    benchmark, _, _ = await _scored(session)
    await drain_score_queue(session)
    session.info["score_projector"] = False
    await _mark_all(session, benchmark)
    session.sync_session.info.pop(analyze_rebuild.REBUILD_KEY, None)
    first = await _read(client, benchmark)
    assert first.status_code == 200 and first.json()["scores_updating"] is True
    await asyncio.sleep(0)
    assert starts == []
    assert not session.sync_session.info.get(analyze_rebuild.REBUILD_KEY)


async def test_a_viewer_failing_the_read_rule_starts_nothing(
    client, session, users, starts
):
    """The start follows the read rule, so a refused viewer cannot cause a rebuild."""
    benchmark, _, _ = await _scored(session)
    await drain_score_queue(session)
    session.info["score_projector"] = False
    await _mark_all(session, benchmark)
    assert (await _read(client, benchmark, user=STRANGER)).status_code == 404
    await asyncio.sleep(0)
    assert starts == []


async def test_the_start_pass_starts_an_owner_whose_start_was_lost(
    session, users, starts
):
    """A writer marks the board, but its process dies before the start; the mark stays
    owed, so the next process's start pass starts the owner, and none once built."""
    from ge_api.services import analyze_rebuild

    benchmark, _, _ = await _scored(session)
    await drain_score_queue(session)
    session.info["score_projector"] = False
    await _mark_all(session, benchmark)
    assert starts == []

    asked = await analyze_rebuild.ask_owed_rebuilds(worker_sessions(session))
    await asyncio.sleep(0)
    assert (asked, starts) == (1, [("benchmark", benchmark.benchmark_id)])

    await rebuild_all_marked(worker_sessions(session))
    assert await analyze_rebuild.ask_owed_rebuilds(worker_sessions(session)) == 0


async def test_the_start_pass_runs_once_the_start_up_projection_ends_even_failed(
    session, users, starts
):
    """A process runs its start pass in the background, after the projection whose marks
    it must see; a projection that fails still lets the pass run."""
    from ge_api.db.background import drain_beside
    from ge_api.services import analyze_rebuild

    benchmark, _, _ = await _scored(session)
    await drain_score_queue(session)
    session.info["score_projector"] = False
    await _mark_all(session, benchmark)
    projected = asyncio.Event()

    async def projection() -> None:
        """Stand in for a start-up projection that fails once released."""
        await projected.wait()
        raise RuntimeError("projection failed")

    leftovers = asyncio.create_task(projection())
    analyze_rebuild.ask_owed_beside(worker_sessions(session), leftovers)
    # A pass that did not wait would end well inside 0.5 s; the shield keeps the
    # timeout from cancelling it.
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(asyncio.shield(drain_beside()), 0.5)
    assert starts == []
    projected.set()
    await drain_beside()  # the pass
    await drain_beside()  # the start it asked for
    assert starts == [("benchmark", benchmark.benchmark_id)]


async def test_the_start_pass_starts_a_setup_only_owner_whose_start_was_lost(
    session, users, starts
):
    """A dirty model setup whose owner has no marked board is found by its own path in
    `marked_owners`; the start pass starts that owner, and after the build no one."""
    from test_analyze_board_public import _dataset

    from ge_api.db.tables import AnalyzeBoardPart, LeaderboardModelSettings
    from ge_api.services import analyze_parts, analyze_rebuild

    dataset, _, _ = await _dataset(session, tasks=1)
    # The tasks mark the dataset's header; build it so only the setup is owed.
    await session.commit()
    await rebuild_all_marked(worker_sessions(session))
    session.add(
        LeaderboardModelSettings(
            dataset_id=dataset,
            kind="custom",
            created_by=OWNER,
            definition={"task_ids": [], "task_families": {}},
            dirty=True,
        )
    )
    await session.commit()
    await asyncio.sleep(0)
    # The commit's own start never reached Temporal.
    starts.clear()
    marked = await session.scalar(
        sa.select(sa.func.count()).where(AnalyzeBoardPart.part == analyze_parts.MARK)
    )
    assert marked == 0

    asked = await analyze_rebuild.ask_owed_rebuilds(worker_sessions(session))
    await asyncio.sleep(0)
    assert (asked, starts) == (1, [("dataset", dataset)])

    await rebuild_all_marked(worker_sessions(session))
    assert await analyze_rebuild.ask_owed_rebuilds(worker_sessions(session)) == 0


async def test_an_unmarked_board_starts_nothing(client, session, users, starts):
    """Reading a current board asks for no rebuild."""
    benchmark, _, _ = await _scored(session)
    await drain_score_queue(session)
    response = await _read(client, benchmark)
    await asyncio.sleep(0)
    assert response.json()["scores_updating"] is False and starts == []


@pytest.mark.usefixtures("sync_enabled")
async def test_the_permission_pass_starts_nothing_and_writes_nothing(
    client, session, users, starts
):
    """Zero's `/sync/authorize` writes no row and asks for no rebuild: a marked board
    already owes its pass, and every mark it saw is still there after it."""
    benchmark, _, _ = await _scored(session)
    await drain_score_queue(session)
    session.info["score_projector"] = False
    boards = await _mark_all(session, benchmark)
    before = await analyze_parts.marks_of(session, boards)
    token = await _sync_token(client, OWNER)
    response = await client.post(
        "/sync/authorize",
        headers={"authorization": f"Bearer {token}"},
        json={"resources": [{"kind": "analyze_board", "id": str(b)} for b in boards]},
    )
    assert response.status_code == 200, response.text
    await asyncio.sleep(0)
    assert starts == []
    assert await analyze_parts.marks_of(session, boards) == before


async def test_a_definition_marked_group_reads_live_and_the_status_says_updating(
    client, session, users, starts
):
    """A changed group keeps its old board for Analyze, labelled updating; the stored
    leaderboard page is not served, as it would be the old selection."""
    benchmark, _, _ = await _scored(session)
    await drain_score_queue(session)
    session.info["score_projector"] = False
    await _mark_all(session, benchmark, why="definition")
    status = await client.get(
        f"/custom-benchmarks/{benchmark.benchmark_id}/analyze/status",
        params={"group_id": str(LEGACY_GROUP_ID)},
        headers=as_user(OWNER),
    )
    assert status.status_code == 200 and status.json()["scores_updating"] is True
    assert status.json()["building"] is False


async def test_a_placeholder_board_reads_as_building(client, session, users, starts):
    """A saved group with only its mark has no document yet: the status says building
    and the board read is not served."""
    benchmark, _, _ = await _scored(session)
    await drain_score_queue(session)
    session.info["score_projector"] = False
    settings = await _settings(client, benchmark)
    group = comparison_document(
        settings, task_version_to=1, harness_versions={"codex": ["1.0.0"]}
    )
    assert (await _save(client, benchmark, settings, group)).status_code == 200
    status = await client.get(
        f"/custom-benchmarks/{benchmark.benchmark_id}/analyze/status",
        params={"group_id": group["group_id"]},
        headers=as_user(OWNER),
    )
    assert status.status_code == 200, status.text
    assert status.json()["building"] is True
    assert status.json()["scores_updating"] is True
    await asyncio.sleep(0)
    assert ("benchmark", benchmark.benchmark_id) in starts


def _usage_cell(config: str, task: str, key: str, mean: float) -> dict[str, object]:
    """One `CELLS` row as the board query writes it, from a single trial."""
    return {
        "config": config,
        "task": task,
        "key": key,
        "mean": mean,
        "n": 1,
        "lo": mean,
        "hi": mean,
        "sd": None,
    }


def test_a_task_whose_retry_spent_nothing_on_a_measure_still_counts_as_retried():
    """A retried attempt that recorded 0 reasoning tokens (as one on RandomBench did,
    2026-11-02) still makes its task one with a retry on that measure."""
    from ge_api.services.analyze_stats import usage_totals

    cells = [_usage_cell("a", "o/A", k, 1.0) for k in ("cost_usd", "reasoning_tokens")]
    retried = [
        {"config": "a", "task": "o/A", "key": "cost_usd", "spent": 0.5},
        {"config": "a", "task": "o/A", "key": "reasoning_tokens", "spent": 0.0},
    ]
    rounds = {r["key"]: r for r in usage_totals(cells, ["a"], retried)["rounds"]}
    assert rounds["reasoning_tokens"]["retried"] == 0
    assert rounds["reasoning_tokens"]["retried_tasks"] == 1
    assert rounds["cost_usd"]["retried_tasks"] == 1


def test_usage_totals_sum_each_run_groups_tasks_and_pair_only_shared_ones():
    """A round sums a run group's own task means; a pair sums the tasks both ran."""
    from ge_api.services.analyze_stats import usage_totals

    cells = [_usage_cell("a", t, "cost_usd", 1.0) for t in ("o/A", "o/B", "o/C")]
    cells += [_usage_cell("b", t, "cost_usd", 2.0) for t in ("o/B", "o/C", "o/D")]
    usage = usage_totals(cells, ["a", "b"])
    rounds = {
        (r["config"], r["key"]): (r["total"], r["tasks"]) for r in usage["rounds"]
    }
    assert rounds == {("a", "cost_usd"): (3.0, 3), ("b", "cost_usd"): (6.0, 3)}
    assert usage["shared"] == [
        {
            "a": "a",
            "b": "b",
            "key": "cost_usd",
            "tasks": 2,
            "a_total": 2.0,
            "b_total": 4.0,
        }
    ]


def test_usage_totals_drop_a_task_one_run_group_lacks_and_total_input_with_output():
    """A measure missing on one task drops that task from the pair's sums for both run
    groups, and total tokens is input plus output on the tasks that have both."""
    from ge_api.services.analyze_stats import usage_totals

    keys = ("input_tokens", "output_tokens")
    cells = [
        _usage_cell(c, t, k, 10.0)
        for c in ("a", "b")
        for t in ("o/A", "o/B")
        for k in keys
    ]
    cells = [
        c
        for c in cells
        if (c["config"], c["task"], c["key"]) != ("b", "o/B", "output_tokens")
    ]
    usage = usage_totals(cells, ["a", "b"])
    shared = {r["key"]: r for r in usage["shared"]}
    assert (shared["input_tokens"]["tasks"], shared["input_tokens"]["a_total"]) == (
        2,
        20.0,
    )
    assert (shared["output_tokens"]["tasks"], shared["output_tokens"]["a_total"]) == (
        1,
        10.0,
    )
    assert (shared["total_tokens"]["tasks"], shared["total_tokens"]["b_total"]) == (
        1,
        20.0,
    )
    rounds = {(r["config"], r["key"]): r for r in usage["rounds"]}
    assert rounds[("a", "total_tokens")]["total"] == 40.0
    assert rounds[("b", "total_tokens")]["tasks"] == 1
