"""A job scored in a run still going leaves a board's statistics as they were and moves
only its stored leaderboard page; the run's end builds the statistics once."""

import sqlalchemy as sa
from test_analyze_board import THREE, _boards, _scored
from test_custom_benchmark_leaderboard import _launch
from test_custom_benchmark_rounds_api import FINISHED, STRANGER, _benchmark, _trial
from test_watched_groups import _fail_retryably, _slot

from ge_api.db.tables import AnalyzeBoardPart, AnalyzeGroupStats, ScoreRefreshQueue
from ge_api.services import analyze_parts, analyze_rebuild, analyze_stats
from ge_api.services.analyze_rebuild import rebuild_all_marked
from ge_api.services.run_group_retries import schedule_automatic_run_group_retries
from ge_api.testing import drain_score_queue, statement_log, worker_sessions
from ge_core.ports.runner import RunStatus

#: The model whose run group is still filling in.
LATE = "model-d"
#: Token counts for its trials, so each stores a metric row a test can copy.
TOKENS = (1000, 400, 200)


async def _going_run(session, retrying=False):
    """Three complete run groups, so the compared set holds still, a run with one job
    still running (*retrying*: failed, awaiting its automatic retry decision), and a
    fourth model with one scored task already on the board."""
    benchmark, tasks, launch = await _scored(session, THREE)
    going, _ = await _trial(session, launch, tasks[2], model="model-g", failed=retrying)
    if retrying:
        _fail_retryably(going)
    else:
        going.status = RunStatus.RUNNING
    await _slot(session, launch, tasks[2], going)
    first, _ = await _trial(
        session, launch, tasks[0], model=LATE, reward=0.5, tokens=TOKENS
    )
    await _slot(session, launch, tasks[0], first)
    await session.flush()
    await drain_score_queue(session)
    return benchmark, tasks, launch, going


def _key(document, model):
    """The short key the board gives *model*'s run group."""
    [found] = [c["key"] for c in document["configurations"] if c["model"] == model]
    return found


async def _page(session, board):
    """The board row's stored leaderboard page."""
    return await session.scalar(
        sa.select(AnalyzeGroupStats.page).where(
            AnalyzeGroupStats.board_id == board.board_id
        )
    )


#: Statements only a statistics build sends: its cell write and its pair query.
STATISTICS = ("INSERT INTO analyze_board_cells", "FROM cells a JOIN cells b")


async def test_a_job_in_a_going_run_holds_the_statistics_and_moves_the_page(
    session, users
):
    """The board's document and its time stay as they were and no statistics query
    runs, while the stored leaderboard page takes the new score."""
    benchmark, tasks, launch, _ = await _going_run(session)
    [before] = await _boards(session, benchmark)
    page = await _page(session, before)
    job, _ = await _trial(session, launch, tasks[1], model=LATE, reward=0.25)
    await _slot(session, launch, tasks[1], job)
    await session.flush()
    with statement_log(session) as statements:
        await drain_score_queue(session)
    [after] = await _boards(session, benchmark)
    assert after.document == before.document
    assert after.computed_at == before.computed_at
    # The row's ids describe the document it holds, so they wait with it.
    assert after.trial_ids == before.trial_ids
    assert not [s for s in statements if any(mark in s for mark in STATISTICS)]
    assert await _page(session, after) != page
    # The mark stays, so the page says a run is in progress until the run ends.
    marks = await analyze_parts.marks_of(session, [after.board_id])
    assert [why for _, why in marks.values()] == ["score"]


async def test_another_owners_going_run_on_a_shared_task_holds_the_board(
    session, users
):
    """A run is found by the task families it ran, whoever launched it: a score mark
    whose own run has ended stays held while another owner's run on that task goes."""
    benchmark, tasks, launch, going = await _going_run(session)
    other = await _launch(session, benchmark, tasks, tasks)
    other.submitted_by = STRANGER
    theirs, _ = await _trial(session, other, tasks[1], model="model-h")
    theirs.status = RunStatus.RUNNING
    await _slot(session, other, tasks[1], theirs)
    job, _ = await _trial(session, launch, tasks[1], model=LATE, reward=0.25)
    await _slot(session, launch, tasks[1], job)
    await session.flush()
    await drain_score_queue(session)
    [held] = await _boards(session, benchmark)
    # The scoring run ends with no drain, so the score mark outlives it.
    going.status = RunStatus.SUCCEEDED
    await session.flush()
    with statement_log(session) as statements:
        await rebuild_all_marked(worker_sessions(session))
    assert not [s for s in statements if any(mark in s for mark in STATISTICS)]
    [still] = await _boards(session, benchmark)
    assert still.document == held.document
    theirs.status = RunStatus.SUCCEEDED
    await session.flush()
    await drain_score_queue(session)
    [whole] = await _boards(session, benchmark)
    assert whole.computed_at > held.computed_at


async def test_a_failure_awaiting_its_automatic_retry_holds_the_board(session, users):
    """A failed job the scheduler may still retry leaves its run unsettled, so the board
    is held through it; the decision that replaces nothing ends the run and builds."""
    benchmark, tasks, launch, going = await _going_run(session, retrying=True)
    [before] = await _boards(session, benchmark)
    job, _ = await _trial(session, launch, tasks[1], model=LATE, reward=0.25)
    await _slot(session, launch, tasks[1], job)
    await session.flush()
    with statement_log(session) as statements:
        await drain_score_queue(session)
    assert not [s for s in statements if any(mark in s for mark in STATISTICS)]
    [held] = await _boards(session, benchmark)
    assert held.document == before.document
    marks = await analyze_parts.marks_of(session, [held.board_id])
    assert [why for _, why in marks.values()] == ["score"]
    result = await schedule_automatic_run_group_retries(
        session, now=FINISHED, limit=1, source_job_ids=[going.job_id]
    )
    assert result.refused == 1
    await rebuild_all_marked(worker_sessions(session))
    [whole] = await _boards(session, benchmark)
    assert whole.computed_at > held.computed_at
    assert not await analyze_parts.marks_of(session, [whole.board_id])


async def test_a_run_sharing_one_family_holds_the_board_until_that_run_ends(
    session, users
):
    """A run on another benchmark that scored one of the board's families holds it while
    its only job still going is on a task the board lacks; that run's end builds it."""
    benchmark, tasks, _ = await _scored(session, THREE)
    elsewhere, [off_board] = await _benchmark(session, 1)
    # An earlier run builds the other benchmark's board, whose first build is whole.
    earlier = await _launch(session, elsewhere, [off_board], [off_board])
    done, _ = await _trial(session, earlier, off_board, model="model-x")
    await _slot(session, earlier, off_board, done)
    await session.flush()
    await drain_score_queue(session)
    [before] = await _boards(session, benchmark)
    run = await _launch(
        session, elsewhere, [tasks[0], off_board], [tasks[0], off_board]
    )
    scored, _ = await _trial(session, run, tasks[0], model="model-h", reward=0.75)
    await _slot(session, run, tasks[0], scored)
    going, _ = await _trial(session, run, off_board, model="model-h")
    going.status = RunStatus.RUNNING
    await _slot(session, run, off_board, going)
    await session.flush()
    with statement_log(session) as statements:
        await drain_score_queue(session)
    assert not [s for s in statements if any(mark in s for mark in STATISTICS)]
    [held] = await _boards(session, benchmark)
    assert held.document == before.document
    marks = await analyze_parts.marks_of(session, [held.board_id])
    assert [why for _, why in marks.values()] == ["score"]
    going.status = RunStatus.SUCCEEDED
    await session.flush()
    await drain_score_queue(session)
    # Only a whole build clears the mark (a held pass keeps it); this private board
    # shows only its own runs, so that build may change no number and keep its time.
    assert not await analyze_parts.marks_of(session, [held.board_id])


async def test_one_of_two_overlapping_runs_ending_builds_the_statistics(session, users):
    """Each run's end builds the board: with another owner's run on the same task still
    going, the first run's end builds and clears the mark; their next score holds."""
    benchmark, tasks, launch, going = await _going_run(session)
    other = await _launch(session, benchmark, tasks, tasks)
    other.submitted_by = STRANGER
    theirs, _ = await _trial(session, other, tasks[1], model="model-h")
    theirs.status = RunStatus.RUNNING
    await _slot(session, other, tasks[1], theirs)
    job, _ = await _trial(session, launch, tasks[1], model=LATE, reward=0.25)
    await _slot(session, launch, tasks[1], job)
    await session.flush()
    await drain_score_queue(session)
    [held] = await _boards(session, benchmark)
    assert await analyze_parts.marks_of(session, [held.board_id])
    # The first run ends and its end is drained, with their run still going.
    going.status = RunStatus.SUCCEEDED
    await session.flush()
    await drain_score_queue(session)
    [built] = await _boards(session, benchmark)
    assert built.computed_at > held.computed_at
    assert not await analyze_parts.marks_of(session, [built.board_id])
    late, _ = await _trial(session, other, tasks[0], model="model-h", reward=0.75)
    await _slot(session, other, tasks[0], late)
    await session.flush()
    with statement_log(session) as statements:
        await drain_score_queue(session)
    assert not [s for s in statements if any(mark in s for mark in STATISTICS)]
    [again] = await _boards(session, benchmark)
    assert again.document == built.document
    marks = await analyze_parts.marks_of(session, [again.board_id])
    assert [why for _, why in marks.values()] == ["score"]


async def test_a_placeholders_first_score_in_a_going_run_builds_it_whole(
    session, users
):
    """A board holding only its mark has no document to keep, so its first score builds
    it whole though the run is still going."""
    benchmark, tasks, launch, _ = await _going_run(session)
    [board] = await _boards(session, benchmark)
    await session.execute(
        sa.delete(AnalyzeBoardPart).where(AnalyzeBoardPart.board_id == board.board_id)
    )
    job, _ = await _trial(session, launch, tasks[1], model=LATE, reward=0.25)
    await _slot(session, launch, tasks[1], job)
    await session.flush()
    await drain_score_queue(session)
    built = await analyze_parts.built_boards(session, [board.board_id])
    assert built == {board.board_id}


async def test_a_held_board_is_asked_for_once(session, users):
    """The pass that held a board records it on the mark, so a reader's access check
    asks for nothing more; recovery still finds it, and the next score owes a pass."""
    benchmark, tasks, launch, _ = await _going_run(session)
    job, _ = await _trial(session, launch, tasks[1], model=LATE, reward=0.25)
    await _slot(session, launch, tasks[1], job)
    await session.flush()
    await drain_score_queue(session)
    [board] = await _boards(session, benchmark)
    owners = analyze_stats.marked_owners
    assert await owners(session, [board.board_id], owed=True) == set()
    assert len(await owners(session, [board.board_id])) == 1
    scored = [("org", "a", ["d1"])]
    await analyze_parts.mark_boards(
        session, [board.board_id], analyze_parts.SCORE, scored
    )
    assert len(await owners(session, [board.board_id], owed=True)) == 1


async def test_the_batched_sweep_leaves_a_held_board_alone(session, users, monkeypatch):
    """A board a pass held for its going run owes nothing, so `analyze-rebuild-ask`
    starts nobody until the next score or the run's end marks it again."""
    asked: list[tuple[str, object]] = []

    async def starter(kind, owner_id, _run_finished) -> None:
        """Record the start instead of calling Temporal."""
        asked.append((kind, owner_id))

    monkeypatch.setattr(analyze_rebuild, "_starter", starter)
    benchmark, tasks, launch, _ = await _going_run(session)
    job, _ = await _trial(session, launch, tasks[1], model=LATE, reward=0.25)
    await _slot(session, launch, tasks[1], job)
    await session.flush()
    await drain_score_queue(session)
    [board] = await _boards(session, benchmark)
    assert len(await analyze_stats.marked_owners(session, [board.board_id])) == 1
    assert await analyze_rebuild.ask_owed_rebuilds(worker_sessions(session)) == 0
    assert asked == []


async def test_the_runs_last_job_builds_the_statistics_once(session, users):
    """The run's end marks the boards it touched, and their pass is a whole build: the
    pairs then count the task the going run added."""
    benchmark, tasks, launch, going = await _going_run(session)
    job, _ = await _trial(session, launch, tasks[1], model=LATE, reward=0.25)
    await _slot(session, launch, tasks[1], job)
    await session.flush()
    await drain_score_queue(session)
    [held] = await _boards(session, benchmark)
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

    assert shared(held.document) == 1
    assert shared(whole.document) == 2
    assert whole.computed_at > held.computed_at
    assert not await analyze_parts.marks_of(session, [whole.board_id])


async def test_a_cancelled_last_job_ends_the_run_and_builds_the_statistics(
    session, users
):
    """A run whose last job is cancelled ends like any other: the held board is built
    and its mark cleared, so the notice cannot outlive the run."""
    benchmark, tasks, launch, going = await _going_run(session)
    job, _ = await _trial(session, launch, tasks[1], model=LATE, reward=0.25)
    await _slot(session, launch, tasks[1], job)
    await session.flush()
    await drain_score_queue(session)
    [held] = await _boards(session, benchmark)
    assert await analyze_parts.marks_of(session, [held.board_id])
    going.status = RunStatus.CANCELLED
    await session.flush()
    await drain_score_queue(session)
    [built] = await _boards(session, benchmark)
    assert built.computed_at > held.computed_at
    key = _key(built.document, LATE)
    [row] = [
        r
        for r in built.document["configs"]
        if (r["config"], r["key"]) == (key, "reward")
    ]
    assert row["n"] == 2
    assert not await analyze_parts.marks_of(session, [built.board_id])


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


async def test_a_job_scored_while_a_whole_build_runs_is_held_too(
    session, users, monkeypatch
):
    """A whole build under a data mark clears it though a going run's job scored
    meanwhile; that job is left as a score mark, and the next pass builds nothing."""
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
    [built] = await _boards(session, benchmark)
    with statement_log(session) as statements:
        await rebuild_all_marked(worker_sessions(session))
    assert not [s for s in statements if any(mark in s for mark in STATISTICS)]
    marks = await analyze_parts.marks_of(session, [board.board_id])
    assert [why for _, why in marks.values()] == ["score"]
    [held] = await _boards(session, benchmark)
    assert held.document == built.document


async def test_a_score_mark_that_outlived_its_run_builds_the_statistics(session, users):
    """A score mark whose run has since ended, with no data mark set for it, is not
    held: the next pass builds the statistics whole and clears the mark."""
    benchmark, tasks, launch, going = await _going_run(session)
    job, _ = await _trial(session, launch, tasks[1], model=LATE, reward=0.25)
    await _slot(session, launch, tasks[1], job)
    await session.flush()
    await drain_score_queue(session)
    [held] = await _boards(session, benchmark)
    marks = await analyze_parts.marks_of(session, [held.board_id])
    assert [why for _, why in marks.values()] == ["score"]
    # The run ends with no drain, so nothing replaces the score mark with a data mark.
    going.status = RunStatus.SUCCEEDED
    await session.flush()
    with statement_log(session) as statements:
        await rebuild_all_marked(worker_sessions(session))
    assert [s for s in statements if any(mark in s for mark in STATISTICS)]
    [whole] = await _boards(session, benchmark)
    assert whole.computed_at > held.computed_at
    # That pass's commit projected the run's end, which set the data mark a drain sets.
    await rebuild_all_marked(worker_sessions(session))
    assert not await analyze_parts.marks_of(session, [whole.board_id])


async def test_run_activity_reads_more_runs_than_one_statement_binds(session, users):
    """A common task family gathers more runs than asyncpg's 32767 binds, and the
    pass that asks whether one is going must not fail on their count."""
    from uuid import uuid4

    from ge_api.services.run_group_reruns import unsettled

    assert not await unsettled(session, [uuid4() for _ in range(40_000)])


async def test_run_activity_is_asked_in_one_statement(session, users):
    """The pass asks whether a run on these tasks is going at every score, so it must
    not first list every run that ever ran them and then ask about that list."""
    from ge_api.services.run_group_reruns import run_going_on
    from ge_api.services.run_visibility import counted_trials

    _, tasks, _, _ = await _going_run(session)
    family = {(tasks[0].org, tasks[0].name)}
    pool = counted_trials(None)
    with statement_log(session) as statements:
        assert await run_going_on(session, family, pool)
    assert len(statements) == 1
    assert not await run_going_on(session, {("no-org", "no-task")}, pool)
