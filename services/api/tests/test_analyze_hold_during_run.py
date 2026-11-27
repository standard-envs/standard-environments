"""A job scored in a run still going asks for no pass, so a board's statistics and its
stored leaderboard page stay as they were; the run's end asks once and builds them."""

from datetime import timedelta

import pytest
import sqlalchemy as sa
from leaderboard_groups_support import seed_board_evidence
from test_analyze_board import THREE, _boards, _scored
from test_analyze_board_marks import _trialless_job
from test_custom_benchmark_leaderboard import _launch
from test_custom_benchmark_rounds_api import (
    FINISHED,
    STRANGER,
    _benchmark,
    _trial,
)
from test_model_setup_boards import _error_on_a_version_only_the_other_group_sampled
from test_public_benchmarks import _listed, _parts, _refresh, _second_run
from test_run_ends import _fail_retryably, _slot

from ge_api.db import background
from ge_api.db.tables import (
    AnalyzeBoardPart,
    AnalyzeGroupStats,
    RunGroupJob,
    ScoreRefreshQueue,
)
from ge_api.services import (
    analyze_parts,
    analyze_rebuild,
    analyze_stats,
)
from ge_api.services.analyze_rebuild import (
    REBUILD_KEY,
    RUN_FINISHED_KEY,
    RebuildPass,
    rebuild_all_marked,
    rebuild_owner,
    start_rebuilds,
)
from ge_api.services.leaderboard_model_refresh import marked_model_group_owners
from ge_api.services.run_group_retries import schedule_automatic_run_group_retries
from ge_api.services.run_group_settlement import unsettled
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


async def _drained(session, *, rebuild=True):
    """Drain the queue as a commit does; return the owners asked for, and those asked as
    a run's end; with *rebuild*, run only the passes those asks would start."""
    info = session.sync_session.info
    info.pop(REBUILD_KEY, None)
    info.pop(RUN_FINISHED_KEY, None)
    # A commit flushes first, so a status set since the last flush queues its change.
    await session.flush()
    await drain_score_queue(session, rebuild=False)
    asked = (info.pop(REBUILD_KEY, set()), info.pop(RUN_FINISHED_KEY, set()))
    if rebuild:
        await session.flush()
        for kind, owner_id in sorted(asked[0]):
            await rebuild_owner(worker_sessions(session), kind, owner_id)
    return asked


@pytest.mark.parametrize(
    ("status", "trial"),
    [
        (RunStatus.SUCCEEDED, {"reward": 0.75}),
        (RunStatus.SUCCEEDED, {"reward": 0.0, "timeout_zero": True}),
        (RunStatus.FAILED, None),
        (RunStatus.CANCELLED, None),
    ],
    ids=["scored", "timed out", "failed with no score", "cancelled"],
)
async def test_a_going_runs_scores_ask_nothing_and_its_end_asks_once(
    session, users, status, trial
):
    """No scored job of a run asks while another of its jobs is going, its first
    included; the last job ends the run however it ends, and asks once, past the gap."""
    benchmark, tasks, _ = await _scored(session, THREE)
    await drain_score_queue(session)
    owner = ("benchmark", benchmark.benchmark_id)
    run = await _launch(session, benchmark, tasks, tasks)
    if trial is None:
        last = await _trialless_job(session, tasks[2], RunStatus.RUNNING)
        ids = dict(group_id=run.group_id, task_id=tasks[2].task_id)
        session.add(RunGroupJob(**ids, job_id=last.job_id))
    else:
        # Its trial lands while the job still runs: results land before the status.
        last, _ = await _trial(session, run, tasks[2], model=LATE, **trial)
        last.status = RunStatus.RUNNING
    await _slot(session, run, tasks[2], last)
    for task in tasks[:2]:
        job, _ = await _trial(session, run, task, model=LATE, reward=0.5)
        await _slot(session, run, task, job)
        assert await _drained(session) == (set(), set())
    last.status = status
    assert await _drained(session) == ({owner}, {owner})


async def test_a_job_in_a_going_run_moves_neither_the_statistics_nor_the_page(
    session, users
):
    """A going run's job asks for no pass, so the board's document, its time and its
    stored leaderboard page all stay as they were until the run ends."""
    benchmark, tasks, launch, _ = await _going_run(session)
    [before] = await _boards(session, benchmark)
    page = await _page(session, before)
    job, _ = await _trial(session, launch, tasks[1], model=LATE, reward=0.25)
    await _slot(session, launch, tasks[1], job)
    with statement_log(session) as statements:
        assert await _drained(session) == (set(), set())
    [after] = await _boards(session, benchmark)
    assert after.document == before.document
    assert after.computed_at == before.computed_at
    # The row's ids describe the document it holds, so they wait with it.
    assert after.trial_ids == before.trial_ids
    assert not [s for s in statements if any(mark in s for mark in STATISTICS)]
    assert await _page(session, after) == page
    # The mark stays, so the page says a run is in progress until the run ends.
    marks = await analyze_parts.marks_of(session, [after.board_id])
    assert [why for _, why in marks.values()] == ["score"]


async def test_another_owners_going_run_on_a_shared_task_holds_the_board(
    session, users
):
    """A shared-family run holds a score-marked board. After the other run's end,
    the full drain builds with the still-going run's scores so far."""
    benchmark, tasks, launch, going = await _going_run(session)
    other = await _launch(session, benchmark, tasks, tasks)
    other.submitted_by = STRANGER
    theirs, _ = await _trial(session, other, tasks[1], model="model-h")
    theirs.status = RunStatus.RUNNING
    await _slot(session, other, tasks[1], theirs)
    scored, other_score = await _trial(
        session, other, tasks[0], model="model-h", reward=0.75
    )
    await _slot(session, other, tasks[0], scored)
    job, _ = await _trial(session, launch, tasks[1], model=LATE, reward=0.25)
    await _slot(session, launch, tasks[1], job)
    await session.flush()
    await drain_score_queue(session)
    [held] = await _boards(session, benchmark)
    # The scoring run ends with no drain, so the score mark outlives it.
    going.status = RunStatus.SUCCEEDED
    await session.flush()
    with statement_log(session) as statements:
        result = await rebuild_owner(
            worker_sessions(session), "benchmark", benchmark.benchmark_id
        )
    assert result == RebuildPass(again=True)
    assert not [s for s in statements if any(mark in s for mark in STATISTICS)]
    [still] = await _boards(session, benchmark)
    assert still.document == held.document
    assert other_score.trial_id not in still.trial_ids

    # An overlapping run's end builds with the other run's scores so far
    # (okf/architectures/analyze-board.md:1207 on main).
    await rebuild_all_marked(worker_sessions(session))
    [overlap] = await _boards(session, benchmark)
    assert await unsettled(session, [other.group_id], paused=False)
    assert overlap.computed_at > still.computed_at
    assert other_score.trial_id in overlap.trial_ids

    theirs.status = RunStatus.SUCCEEDED
    await session.flush()
    await drain_score_queue(session)
    [whole] = await _boards(session, benchmark)
    assert whole.computed_at > overlap.computed_at


async def test_a_failure_awaiting_its_automatic_retry_holds_the_board(session, users):
    """A failed job the scheduler may still retry leaves its run unsettled, so its score
    asks nothing; a retry decision with no replacement ends it, asks once and builds."""
    benchmark, tasks, launch, going = await _going_run(session, retrying=True)
    [before] = await _boards(session, benchmark)
    job, _ = await _trial(session, launch, tasks[1], model=LATE, reward=0.25)
    await _slot(session, launch, tasks[1], job)
    with statement_log(session) as statements:
        assert await _drained(session) == (set(), set())
    assert not [s for s in statements if any(mark in s for mark in STATISTICS)]
    [held] = await _boards(session, benchmark)
    assert held.document == before.document
    marks = await analyze_parts.marks_of(session, [held.board_id])
    assert [why for _, why in marks.values()] == ["score"]
    result = await schedule_automatic_run_group_retries(
        session, now=FINISHED, limit=1, source_job_ids=[going.job_id]
    )
    assert result.refused == 1
    owner = ("benchmark", benchmark.benchmark_id)
    info = session.sync_session.info
    assert (info.pop(REBUILD_KEY), info.pop(RUN_FINISHED_KEY)) == ({owner}, {owner})
    await rebuild_owner(worker_sessions(session), *owner)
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
    """Each run's end asks for its build: while another owner's run goes on, the first
    run's end builds and clears the mark, and the other's next score asks nothing."""
    benchmark, tasks, launch, going = await _going_run(session)
    owner = ("benchmark", benchmark.benchmark_id)
    other = await _launch(session, benchmark, tasks, tasks)
    other.submitted_by = STRANGER
    theirs, _ = await _trial(session, other, tasks[1], model="model-h")
    theirs.status = RunStatus.RUNNING
    await _slot(session, other, tasks[1], theirs)
    job, _ = await _trial(session, launch, tasks[1], model=LATE, reward=0.25)
    await _slot(session, launch, tasks[1], job)
    assert await _drained(session) == (set(), set())
    [held] = await _boards(session, benchmark)
    assert await analyze_parts.marks_of(session, [held.board_id])
    # The first run ends and its end is drained, with their run still going.
    going.status = RunStatus.SUCCEEDED
    assert await _drained(session) == ({owner}, {owner})
    [built] = await _boards(session, benchmark)
    assert built.computed_at > held.computed_at
    assert not await analyze_parts.marks_of(session, [built.board_id])
    late, _ = await _trial(session, other, tasks[0], model="model-h", reward=0.75)
    await _slot(session, other, tasks[0], late)
    with statement_log(session) as statements:
        assert await _drained(session) == (set(), set())
    assert not [s for s in statements if any(mark in s for mark in STATISTICS)]
    [again] = await _boards(session, benchmark)
    assert again.document == built.document
    marks = await analyze_parts.marks_of(session, [again.board_id])
    assert [why for _, why in marks.values()] == ["score"]


async def test_a_placeholders_first_score_in_a_going_run_waits_for_the_runs_end(
    session, users
):
    """A board holding only its mark has no document to keep, yet its going run's score
    asks for nothing; the run's end asks once and builds it whole."""
    benchmark, tasks, launch, going = await _going_run(session)
    [board] = await _boards(session, benchmark)
    await session.execute(
        sa.delete(AnalyzeBoardPart).where(AnalyzeBoardPart.board_id == board.board_id)
    )
    job, _ = await _trial(session, launch, tasks[1], model=LATE, reward=0.25)
    await _slot(session, launch, tasks[1], job)
    assert await _drained(session) == (set(), set())
    assert await analyze_parts.built_boards(session, [board.board_id]) == set()
    going.status = RunStatus.SUCCEEDED
    owner = ("benchmark", benchmark.benchmark_id)
    assert await _drained(session) == ({owner}, {owner})
    built = await analyze_parts.built_boards(session, [board.board_id])
    assert built == {board.board_id}


async def test_a_removal_or_a_task_change_in_a_going_run_asks_at_once(session, users):
    """A purge or a task's own change can hide what a board shows, so each asks at once
    though a run on the task is still going, and not as a run's end."""
    benchmark, tasks, launch, _ = await _going_run(session)
    owner = ("benchmark", benchmark.benchmark_id)
    failed, _ = await _trial(
        session, launch, tasks[1], model=LATE, reward=None, failed=True
    )
    await _slot(session, launch, tasks[1], failed)
    assert await _drained(session, rebuild=False) == (set(), set())
    failed.purged_at = FINISHED
    assert await _drained(session, rebuild=False) == ({owner}, set())
    task = tasks[0]
    session.add(ScoreRefreshQueue(task_org=task.org, task_name=task.name, xact_id=0))
    assert await _drained(session, rebuild=False) == ({owner}, set())


async def test_a_setup_a_going_run_scores_stays_clean_until_the_run_ends(
    session, users
):
    """A going run's score marks a model setup's board held and leaves the setup clean,
    so no start pass finds its owner; the run's end marks it dirty and asks once."""
    (
        benchmark,
        tasks,
        run,
        context,
    ) = await _error_on_a_version_only_the_other_group_sampled(session)
    owner = ("benchmark", benchmark.benchmark_id)
    going, _ = await _trial(session, run, tasks[1], model="model-g")
    going.status = RunStatus.RUNNING
    await _slot(session, run, tasks[1], going, target=1)
    later = FINISHED + timedelta(minutes=9)
    job, _ = await _trial(
        session, run, tasks[1], model="model-a", reward=0.5, finished_at=later
    )
    await _slot(session, run, tasks[1], job)
    assert await _drained(session, rebuild=False) == (set(), set())
    await session.refresh(context.row)
    assert not context.row.dirty
    assert owner not in await marked_model_group_owners(session)
    assert await analyze_rebuild.ask_owed_rebuilds(worker_sessions(session)) == 0
    going.status = RunStatus.SUCCEEDED
    assert await _drained(session, rebuild=False) == ({owner}, {owner})
    await session.refresh(context.row)
    assert context.row.dirty
    assert owner in await marked_model_group_owners(session)


async def test_a_held_score_landing_during_a_pass_asks_for_no_further_pass(
    session, users, monkeypatch
):
    """A pass over a going run's board sees that run's next score move the held mark;
    the mark owes nothing, so the pass does not ask to run again."""
    benchmark, tasks, launch, _ = await _going_run(session)
    job, _ = await _trial(session, launch, tasks[1], model=LATE, reward=0.25)
    await _slot(session, launch, tasks[1], job)
    assert await _drained(session, rebuild=False) == (set(), set())
    late, _ = await _trial(session, launch, tasks[1], model="model-h", reward=0.75)
    await _slot(session, launch, tasks[1], late, target=1)
    read, landed = analyze_stats.scored_changes, []

    async def scored_meanwhile(inner, boards):
        """The run's next job commits just after the pass has read its marks."""
        found = await read(inner, boards)
        if not landed:
            landed.append(late.job_id)
            assert await _drained(session, rebuild=False) == (set(), set())
        return found

    monkeypatch.setattr(analyze_stats, "scored_changes", scored_meanwhile)
    sessions = worker_sessions(session)
    rebuilt = await rebuild_owner(sessions, "benchmark", benchmark.benchmark_id)
    assert landed
    assert rebuilt == RebuildPass()


async def test_a_147_task_run_starts_one_pass(session, users, monkeypatch):
    """PR 01's 147-task board: each job of a run commits alone as it finishes, and only
    the commit that ends the run starts a pass; before, each scored job started one."""
    # Review (#2149, a smaller run covers this in less time) does not hold: the spec's
    # acceptance test 8 is this 147-task run on PR 01's fixture, and the three-job
    # contract is `test_a_going_runs_scores_ask_nothing_and_its_end_asks_once`.
    started: list[tuple[str, object, bool]] = []

    async def starter(kind, owner_id, run_finished) -> None:
        """Count the start instead of calling Temporal."""
        started.append((kind, owner_id, run_finished))

    monkeypatch.setattr(analyze_rebuild, "_starter", starter)
    benchmark, tasks, _ = await seed_board_evidence(session, 3, 147)
    await rebuild_all_marked(worker_sessions(session))
    run = await _launch(session, benchmark, tasks, tasks)
    last = await _trialless_job(session, tasks[-1], RunStatus.RUNNING)
    ids = dict(group_id=run.group_id, task_id=tasks[-1].task_id)
    session.add(RunGroupJob(**ids, job_id=last.job_id))
    await _slot(session, run, tasks[-1], last)
    # Each commit starts what it asked for, as the commit hook does.
    for task in tasks[:-1]:
        job, _ = await _trial(session, run, task, model=LATE, reward=0.5)
        await _slot(session, run, task, job)
        start_rebuilds(*await _drained(session, rebuild=False))
    last.status = RunStatus.SUCCEEDED
    start_rebuilds(*await _drained(session, rebuild=False))
    await background.drain_beside()
    assert started == [("benchmark", benchmark.benchmark_id, True)]


async def _passes(session):
    """Drain as a commit does and run what it asks as the worker does, a benchmark's
    listing after its pass (`_ask_listings`); returns the owners asked for."""
    asked, _ = await _drained(session, rebuild=False)
    for kind, owner_id in sorted(asked):
        await rebuild_owner(worker_sessions(session), kind, owner_id)
        if kind == "benchmark":
            # The stored flag's triggers fire at commit, which a test session never
            # reaches (`_settle` in test_public_benchmarks).
            await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
            await session.execute(sa.text("SET CONSTRAINTS ALL DEFERRED"))
            await rebuild_owner(
                worker_sessions(session), analyze_rebuild.LISTING, owner_id
            )
    return asked


async def test_a_going_runs_scores_reach_the_listing_at_its_end(session, users):
    """A listing refreshes after each pass a commit asks for, and a going run's scores
    ask none: its leaderboard row holds until the run's end moves it."""
    listing, benchmark, tasks, _ = await _listed(session)
    await _refresh(session, listing)
    run, jobs = await _second_run(session, benchmark, tasks)
    for task, (job, _) in zip(tasks, jobs, strict=True):
        await _slot(session, run, task, job)
    # Its trial lands while the job still runs: results land before the status.
    last = jobs[-1][0]
    last.status = RunStatus.RUNNING
    assert await _passes(session) == set()
    assert (await _parts(session, listing))["leaderboard"]["rows"][0]["rounds"] == 1
    last.status = RunStatus.SUCCEEDED
    assert await _passes(session) == {("benchmark", benchmark.benchmark_id)}
    assert (await _parts(session, listing))["leaderboard"]["rows"][0]["rounds"] == 2


async def test_a_score_mark_is_held_from_its_write(session, users):
    """A going run's score mark owes no pass from its write, with no pass between, and
    nor does the next score; recovery still finds it, and a data mark owes a pass."""
    benchmark, tasks, launch, _ = await _going_run(session)
    job, _ = await _trial(session, launch, tasks[1], model=LATE, reward=0.25)
    await _slot(session, launch, tasks[1], job)
    assert await _drained(session, rebuild=False) == (set(), set())
    [board] = await _boards(session, benchmark)
    owners = analyze_stats.marked_owners
    assert await owners(session, [board.board_id], owed=True) == set()
    assert len(await owners(session, [board.board_id])) == 1
    scored = [("org", "a", ["d1"])]
    await analyze_parts.mark_boards(
        session, [board.board_id], analyze_parts.SCORE, scored
    )
    assert await owners(session, [board.board_id], owed=True) == set()
    await analyze_parts.mark_boards(session, [board.board_id])
    assert len(await owners(session, [board.board_id], owed=True)) == 1


async def test_the_start_pass_leaves_a_going_runs_board_alone(
    session, users, monkeypatch
):
    """A going run's score owes nothing from its write, so a process's start pass starts
    nobody, with no pass between, until the run's end marks the board again."""
    asked: list[tuple[str, object]] = []

    async def starter(kind, owner_id, _run_finished) -> None:
        """Record the start instead of calling Temporal."""
        asked.append((kind, owner_id))

    monkeypatch.setattr(analyze_rebuild, "_starter", starter)
    benchmark, tasks, launch, going = await _going_run(session)
    job, _ = await _trial(session, launch, tasks[1], model=LATE, reward=0.25)
    await _slot(session, launch, tasks[1], job)
    assert await _drained(session, rebuild=False) == (set(), set())
    [board] = await _boards(session, benchmark)
    assert len(await analyze_stats.marked_owners(session, [board.board_id])) == 1
    assert await analyze_rebuild.ask_owed_rebuilds(worker_sessions(session)) == 0
    assert asked == []
    going.status = RunStatus.SUCCEEDED
    owner = ("benchmark", benchmark.benchmark_id)
    assert await _drained(session, rebuild=False) == ({owner}, {owner})
    assert await analyze_rebuild.ask_owed_rebuilds(worker_sessions(session)) == 1
    assert asked == [owner]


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

    from ge_api.services.run_group_settlement import unsettled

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
