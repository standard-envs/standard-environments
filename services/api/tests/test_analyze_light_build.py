"""A job scored in a run still going recalculates only what it changed on a board: its
run group's figures move, the tests that compare run groups wait for the run's end."""

import math
from datetime import timedelta

from test_analyze_board import THREE, _boards, _copied, _metric_rows, _scored
from test_custom_benchmark_rounds_api import FINISHED, _trial
from test_watched_groups import _slot

from ge_api.db.tables import ScoreRefreshQueue
from ge_api.services import analyze_parts, analyze_stats
from ge_api.services.analyze_rebuild import rebuild_all_marked
from ge_api.testing import drain_score_queue, statement_log, worker_sessions
from ge_core.ports.runner import RunStatus

#: The model whose run group is still filling in.
LATE = "model-d"
#: Token counts for its trials, so each stores a metric row a test can copy.
TOKENS = (1000, 400, 200)


async def _going_run(session):
    """Three complete run groups, so the compared set holds still, a run with one job
    still running, and a fourth model with one scored task already on the board."""
    benchmark, tasks, launch = await _scored(session, THREE)
    going, _ = await _trial(session, launch, tasks[2], model="model-g")
    going.status = RunStatus.RUNNING
    await _slot(session, launch, tasks[2], going)
    first, _ = await _trial(
        session, launch, tasks[0], model=LATE, reward=0.5, tokens=TOKENS
    )
    await _slot(session, launch, tasks[0], first)
    await session.flush()
    await drain_score_queue(session)
    return benchmark, tasks, launch, going


def _same(a, b):
    """Whether two document values are equal, floats to nine places: Postgres sums a
    standard deviation in row order, so two whole builds differ in the last bit."""
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_same(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(map(_same, a, b))
    if isinstance(a, float) and isinstance(b, float):
        return math.isclose(a, b, rel_tol=1e-9, abs_tol=1e-12)
    return a == b


def _key(document, model):
    """The short key the board gives *model*'s run group."""
    [found] = [c["key"] for c in document["configurations"] if c["model"] == model]
    return found


def _reward(document, key):
    """The run group's reward row among the board's configuration rows."""
    [row] = [
        r for r in document["configs"] if r["config"] == key and r["key"] == "reward"
    ]
    return row


async def test_a_job_in_a_going_run_moves_its_run_group_and_no_comparison(
    session, users
):
    """Its run group's mean, cells and entry move; pairs and tests stay as they were,
    and no query reads the board's trials whole."""
    benchmark, tasks, launch, _ = await _going_run(session)
    [before] = await _boards(session, benchmark)
    key = _key(before.document, LATE)
    job, _ = await _trial(session, launch, tasks[1], model=LATE, reward=0.25)
    await _slot(session, launch, tasks[1], job)
    await session.flush()
    with statement_log(session) as statements:
        await drain_score_queue(session)
    [after] = await _boards(session, benchmark)
    assert _reward(before.document, key)["n"] == 1
    assert _reward(after.document, key)["n"] == 2
    assert _reward(after.document, key)["mean"] == 0.375
    task = f"{tasks[1].org}/{tasks[1].name}"
    assert {c["key"] for c in after.document["cells"] if c["task"] == task} >= {
        "reward"
    }
    assert [
        c for c in after.document["cells"] if (c["config"], c["task"]) == (key, task)
    ]
    [entry] = [c for c in after.document["configurations"] if c["key"] == key]
    assert len(entry["trial_ids"]) == 2
    assert after.document["pairs"] == before.document["pairs"]
    assert after.document["stats"] == before.document["stats"]
    assert after.document["sectors"] == before.document["sectors"]
    # The whole build's pair query never ran, and no query read every group's trials.
    assert not [s for s in statements if "FROM cells a JOIN cells b" in s]
    assert [s for s in statements if "FROM analyze_board_cells c JOIN names" in s]
    assert not await analyze_parts.marks_of(session, [after.board_id])


async def test_the_runs_last_job_compares_the_run_groups_again(session, users):
    """The run's end marks the boards it touched, and their pass is a whole build: the
    pairs then count the task the going run added."""
    benchmark, tasks, launch, going = await _going_run(session)
    job, _ = await _trial(session, launch, tasks[1], model=LATE, reward=0.25)
    await _slot(session, launch, tasks[1], job)
    await session.flush()
    await drain_score_queue(session)
    [light] = await _boards(session, benchmark)
    going.status = RunStatus.SUCCEEDED
    await session.flush()
    await drain_score_queue(session)
    [whole] = await _boards(session, benchmark)
    key = _key(whole.document, LATE)

    def shared(document):
        """How many tasks the board pairs the third model's reward on, at most."""
        return max(
            (
                p["shared"]
                for p in document["pairs"]
                if p["key"] == "reward" and key in (p["a"], p["b"])
            ),
            default=0,
        )

    assert shared(light.document) == 1
    assert shared(whole.document) == 2


async def test_a_runs_last_job_beside_the_tasks_own_change_ends_the_run(
    session, users, monkeypatch
):
    """A batch holding a task's own change and its run's last job marks the run's
    other families too, so boards without that task still compare again."""
    _, tasks, _, going = await _going_run(session)
    marked: list[set[tuple[str, str]]] = []
    original = analyze_stats.mark_family_boards

    async def spy(active, families, *args, **kwargs):
        """Record the families a drain marks, then mark them."""
        marked.append(set(families))
        return await original(active, families, *args, **kwargs)

    monkeypatch.setattr(analyze_stats, "mark_family_boards", spy)
    going.status = RunStatus.SUCCEEDED
    last = tasks[2]
    session.add(ScoreRefreshQueue(task_org=last.org, task_name=last.name, xact_id=0))
    await session.flush()
    await drain_score_queue(session, rebuild=False)

    assert (tasks[0].org, tasks[0].name) in set().union(*marked)


async def test_a_light_build_gives_the_whole_builds_descriptive_sections(
    session, users
):
    """What a light build recalculates equals what a whole build of the same trials
    gives, section by section."""
    benchmark, tasks, launch, _ = await _going_run(session)
    job, _ = await _trial(session, launch, tasks[1], model=LATE, reward=0.25)
    await _slot(session, launch, tasks[1], job)
    await session.flush()
    with statement_log(session) as statements:
        await drain_score_queue(session)
    assert [s for s in statements if "FROM analyze_board_cells c JOIN names" in s]
    [light] = await _boards(session, benchmark)
    await analyze_parts.mark_boards(session, [light.board_id])
    await rebuild_all_marked(worker_sessions(session))
    [whole] = await _boards(session, benchmark)
    for section in (
        "cells",
        "configs",
        "repeats",
        "outcomes",
        "frontier",
        "usage",
        "tasks",
        "task_field",
        "tool_names",
        "metrics",
        "compared",
        "configurations",
    ):
        assert _same(light.document[section], whole.document[section]), section


async def test_a_measure_the_job_brings_onto_the_board_builds_it_whole(session, users):
    """A grader's measure is kept once one run group has it on two tasks, and then for
    every group: the job that takes it there rebuilds the other groups' cells too."""
    benchmark, tasks, launch, _ = await _going_run(session)
    [first, *_] = await _metric_rows(session, "model-a", "input_tokens")
    [late] = await _metric_rows(session, LATE, "input_tokens")
    session.add_all(
        [_copied(first, "reward:late", 0.5), _copied(late, "reward:late", 0.5)]
    )
    await session.flush()
    [board] = await _boards(session, benchmark)
    await analyze_parts.mark_boards(session, [board.board_id])
    await rebuild_all_marked(worker_sessions(session))
    [before] = await _boards(session, benchmark)
    assert not [c for c in before.document["cells"] if c["key"] == "reward:late"]
    job, _ = await _trial(
        session,
        launch,
        tasks[1],
        model=LATE,
        reward=0.25,
        tokens=TOKENS,
        finished_at=FINISHED + timedelta(minutes=5),
    )
    await _slot(session, launch, tasks[1], job)
    await session.flush()
    await drain_score_queue(session, rebuild=False)
    [_, second] = await _metric_rows(session, LATE, "input_tokens")
    session.add(_copied(second, "reward:late", 0.5))
    await session.flush()
    assert await analyze_parts.scored_changes(session, [board.board_id])
    await rebuild_all_marked(worker_sessions(session))
    [after] = await _boards(session, benchmark)
    assert len([c for c in after.document["cells"] if c["key"] == "reward:late"]) == 3


async def test_a_job_scored_while_a_whole_build_runs_gets_a_light_pass(
    session, users, monkeypatch
):
    """A whole build under a data mark clears it though a going run's job scored
    meanwhile; that job is left as a score mark and the next pass is a light one."""
    benchmark, tasks, launch, _ = await _going_run(session)
    [board] = await _boards(session, benchmark)
    await analyze_parts.mark_boards(session, [board.board_id])
    job, _ = await _trial(session, launch, tasks[1], model=LATE, reward=0.25)
    await _slot(session, launch, tasks[1], job)
    await session.flush()
    read, landed = analyze_stats.scored_changes, []

    async def scored_meanwhile(inner, boards):
        """The job's commit lands just after the build has read its marks."""
        found = await read(inner, boards)
        if not landed:
            landed.append(job.job_id)
            await drain_score_queue(session, rebuild=False)
        return found

    monkeypatch.setattr(analyze_stats, "scored_changes", scored_meanwhile)
    await rebuild_all_marked(worker_sessions(session))
    marks = await analyze_parts.marks_of(session, [board.board_id])
    assert [why for _, why in marks.values()] == ["score"]
    with statement_log(session) as statements:
        await rebuild_all_marked(worker_sessions(session))
    assert [s for s in statements if "FROM analyze_board_cells c JOIN names" in s]
    assert await analyze_parts.marks_of(session, [board.board_id]) == {}
    [light] = await _boards(session, benchmark)
    await analyze_parts.mark_boards(session, [light.board_id])
    await rebuild_all_marked(worker_sessions(session))
    [whole] = await _boards(session, benchmark)
    for section in ("cells", "configs", "outcomes", "usage", "tasks"):
        assert _same(light.document[section], whole.document[section]), section
