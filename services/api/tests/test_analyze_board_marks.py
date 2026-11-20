"""A board is marked stale by a reserved part of its own parts; the mark is no part of
the document, a rebuild never erases one set during it, and it dies with its board."""

import asyncio
import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_analyze_board import _boards, _scored
from test_custom_benchmark_rounds_api import FINISHED, OWNER, _benchmark, _trial
from test_watched_groups import _slot

from ge_api.db import background
from ge_api.db.tables import (
    AnalyzeBoardPart,
    AnalyzeGroupStats,
    JobSubmission,
    ScoreRefreshQueue,
    Task,
    Trial,
    TrialCriterionResult,
    TrialReward,
    User,
)
from ge_api.services import analyze_parts, analyze_rebuild, analyze_stats
from ge_api.services.analyze_rebuild import (
    REBUILD_KEY,
    RUN_FINISHED_KEY,
    request_rebuilds,
)
from ge_api.testing import drain_score_queue, worker_sessions
from ge_core.harbor.reward_errors import JUDGE_KINDS
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus


@contextmanager
def _statements(session) -> Iterator[list[str]]:
    """Every statement sent on *session*'s connection while the block runs."""
    seen: list[str] = []

    def record(_conn, _cursor, statement, *_rest) -> None:  # noqa: ANN001
        """Keep the statement's text."""
        seen.append(statement)

    target = session.bind.sync_connection
    event.listen(target, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        event.remove(target, "before_cursor_execute", record)


async def _stamp(session, board_id):
    """A board row's stored `computed_at`, read past the identity map."""
    return await session.scalar(
        sa.select(AnalyzeGroupStats.computed_at)
        .where(AnalyzeGroupStats.board_id == board_id)
        .execution_options(populate_existing=True)
    )


async def _row_versions(session, board_id) -> set:
    """Each stored row of a board by its row version, which a write replaces; a guarded
    upsert that finds nothing changed is sent and leaves it."""
    versions: set = set()
    for table in (
        "analyze_board_parts",
        "analyze_board_configs",
        "analyze_board_trials",
        "analyze_board_cells",
    ):
        rows = await session.execute(
            sa.text(f"SELECT xmin::text, ctid::text FROM {table} WHERE board_id = :id"),
            {"id": board_id},
        )
        versions |= {(table, *row) for row in rows}
    return versions


async def _board(session):
    """A scored benchmark's one stored board row and its assembled document."""
    benchmark, _, _ = await _scored(session)
    await drain_score_queue(session)
    [stored] = await _boards(session, benchmark)
    return benchmark, stored


async def test_a_rebuild_keeps_a_mark_set_during_it(session, users):
    """`store_parts` deletes parts a new document lacks; the mark is not one."""
    _, stored = await _board(session)
    await analyze_parts.mark_boards(session, [stored.board_id])
    await analyze_parts.store_parts(session, stored.board_id, stored.document)
    assert set(await analyze_parts.marks_of(session, [stored.board_id])) == {
        stored.board_id
    }


async def test_a_mark_is_not_part_of_the_document(session, users):
    """The document a board reads back is the one its refresh stored, mark or none."""
    _, stored = await _board(session)
    await analyze_parts.mark_boards(session, [stored.board_id])
    assert (
        await analyze_parts.read_document(session, stored.board_id) == stored.document
    )
    assert analyze_parts.assemble([(analyze_parts.MARK, {"why": "data"})]) == {}


async def test_clearing_a_mark_only_clears_the_mark_it_saw(session, users):
    """A mark set after a rebuild read it has a new digest, so the clear leaves it."""
    _, stored = await _board(session)
    await analyze_parts.mark_boards(session, [stored.board_id])
    seen = (await analyze_parts.marks_of(session, [stored.board_id]))[stored.board_id][
        0
    ]
    await analyze_parts.mark_boards(session, [stored.board_id])
    assert not await analyze_parts.clear_mark(session, stored.board_id, seen)
    now = (await analyze_parts.marks_of(session, [stored.board_id]))[stored.board_id][0]
    assert now != seen
    assert await analyze_parts.clear_mark(session, stored.board_id, now)
    assert await analyze_parts.marks_of(session, [stored.board_id]) == {}


async def test_a_score_mark_gathers_changes_and_yields_to_a_data_mark(session, users):
    """Two scored jobs' changes gather, one per task family from the second score on; a
    data mark replaces them and stays data."""
    _, stored = await _board(session)
    board = stored.board_id
    first, second = [("org", "a", ["d1"])], [("org", "b", ["d3", "d2"])]
    await analyze_parts.mark_boards(session, [board], analyze_parts.SCORE, first)
    await analyze_parts.mark_boards(session, [board], analyze_parts.SCORE, second)
    assert await analyze_parts.scored_changes(session, [board]) == {
        board: [("org", "a", []), ("org", "b", [])]
    }
    assert analyze_parts.serves_stored_page(analyze_parts.SCORE)
    await analyze_parts.mark_boards(session, [board])
    await analyze_parts.mark_boards(session, [board], analyze_parts.SCORE, first)
    assert (await analyze_parts.marks_of(session, [board]))[board][1] == "data"
    assert await analyze_parts.scored_changes(session, [board]) == {}


async def _mark(session, board) -> tuple[str, str]:
    """A board's mark as (digest, why)."""
    return (await analyze_parts.marks_of(session, [board]))[board]


async def test_scores_under_a_data_mark_outlive_its_whole_build_as_a_score_mark(
    session, users
):
    """A job scored under a data mark keeps the digest, so the whole build clears the
    data mark; what was scored stays as a score mark for a light pass."""
    _, stored = await _board(session)
    board = stored.board_id
    await analyze_parts.mark_boards(session, [board])
    seen, _ = await _mark(session, board)
    scored = [("org", "a", ["d1"])]
    await analyze_parts.mark_boards(session, [board], analyze_parts.SCORE, scored)
    assert await _mark(session, board) == (seen, "data")
    assert await analyze_parts.scored_changes(session, [board]) == {}
    assert not await analyze_parts.clear_mark(session, board, seen)
    left, why = await _mark(session, board)
    assert (why, left != seen) == ("score", True)
    assert await analyze_parts.scored_changes(session, [board]) == {board: scored}
    assert await analyze_parts.clear_mark(session, board, left)
    assert await analyze_parts.marks_of(session, [board]) == {}


async def test_a_data_mark_during_a_whole_build_still_asks_for_another(session, users):
    """Data changing while a whole build runs moves the digest: the mark stays data."""
    _, stored = await _board(session)
    board = stored.board_id
    await analyze_parts.mark_boards(session, [board])
    seen, _ = await _mark(session, board)
    scored = [("org", "a", ["d1"])]
    await analyze_parts.mark_boards(session, [board], analyze_parts.SCORE, scored)
    await analyze_parts.mark_boards(session, [board])
    assert not await analyze_parts.clear_mark(session, board, seen)
    digest, why = await _mark(session, board)
    assert (why, digest != seen) == ("data", True)
    assert await analyze_parts.scored_changes(session, [board]) == {}
    # A job scored during that second build is what its clear leaves, and no more.
    later = [("org", "b", ["d2"])]
    await analyze_parts.mark_boards(session, [board], analyze_parts.SCORE, later)
    assert not await analyze_parts.clear_mark(session, board, digest)
    assert await analyze_parts.scored_changes(session, [board]) == {board: later}


async def _stored_mark(session, board):
    """A board's mark row as (published value, unpublished changes)."""
    return (
        await session.execute(
            sa.select(AnalyzeBoardPart.content, AnalyzeBoardPart.changes).where(
                AnalyzeBoardPart.board_id == board,
                AnalyzeBoardPart.part == analyze_parts.MARK,
            )
        )
    ).one()


@pytest.mark.parametrize("under", [None, "data", "definition"])
async def test_a_marks_published_value_never_holds_its_changes(session, users, under):
    """Zero publishes a part's value to the board's readers: a mark's gathered changes,
    with their configuration digests, stay in a column the publication leaves out."""
    _, stored = await _board(session)
    board, scored = stored.board_id, [("org", "a", ["sha256:private"])]
    if under:
        await analyze_parts.mark_boards(session, [board], under)
    await analyze_parts.mark_boards(session, [board], analyze_parts.SCORE, scored)
    value, changes = await _stored_mark(session, board)
    assert value == ({"why": under} if under else {"why": "score", "held": True})
    assert changes == [["org", "a", ["sha256:private"]]]
    seen, _ = await _mark(session, board)
    if under:
        assert not await analyze_parts.clear_mark(session, board, seen)
        value, changes = await _stored_mark(session, board)
        assert value == {"why": "score"}
    assert await analyze_parts.scored_changes(session, [board]) == {board: scored}
    published = json.loads(
        (Path(__file__).parents[2] / "zero" / "publication.json").read_text()
    )
    [parts] = [
        t["columns"] for t in published["tables"] if t["table"] == "analyze_board_parts"
    ]
    assert "value" in parts and "changes" not in parts


async def test_changes_an_older_release_left_in_a_marks_value_are_still_taken(
    session, users
):
    """Between the migration and its deploy the older release still writes changes into
    the value: the next mark moves them to the column and the build reads them."""
    _, stored = await _board(session)
    board = stored.board_id
    session.add(
        AnalyzeBoardPart(
            board_id=board,
            part=analyze_parts.MARK,
            digest="2026-11-12 18:00:00+00",
            content={"why": "score", "changes": [["org", "a", ["d1"]]]},
        )
    )
    await session.flush()
    old = [("org", "a", ["d1"])]
    assert await analyze_parts.scored_changes(session, [board]) == {board: old}
    new = ("org", "b", ["d2"])
    await analyze_parts.mark_boards(session, [board], analyze_parts.SCORE, [new])
    value, changes = await _stored_mark(session, board)
    assert value == {"why": "score", "held": True}
    assert changes == [["org", "a", []], ["org", "b", []]]


async def test_a_score_mark_keeps_one_change_per_task_family(session, users):
    """A score mark lasts its run, so a later score keeps each task family once with no
    digests, as `hold_mark` does; the mark stays held and owes no pass."""
    _, stored = await _board(session)
    board = stored.board_id
    scored = [("org", "a", ["d1"]), ("org", "a", ["d2"]), ("org", "b", ["d3"])]
    await analyze_parts.mark_boards(session, [board], analyze_parts.SCORE, scored)
    value, _ = await _stored_mark(session, board)
    assert value == {"why": "score", "held": True}
    late = [("org", "a", ["d4"])]
    await analyze_parts.mark_boards(session, [board], analyze_parts.SCORE, late)
    value, changes = await _stored_mark(session, board)
    assert value == {"why": "score", "held": True}
    assert changes == [["org", "a", []], ["org", "b", []]]
    assert not await analyze_stats.marked_owners(session, [board], owed=True)


async def test_a_score_landing_before_the_hold_leaves_its_mark_held(session, users):
    """A score that landed after a pass read the mark moved its digest, so that pass
    holds nothing; the mark is held anyway, since a going run's score owes no pass."""
    _, stored = await _board(session)
    board = stored.board_id
    first = [("org", "a", ["d1"])]
    await analyze_parts.mark_boards(session, [board], analyze_parts.SCORE, first)
    [(seen, _)] = (await analyze_parts.marks_of(session, [board])).values()
    late = [("org", "b", ["d2"])]
    await analyze_parts.mark_boards(session, [board], analyze_parts.SCORE, late)
    [(moved, _)] = (await analyze_parts.marks_of(session, [board])).values()
    assert moved != seen
    await analyze_parts.hold_mark(session, board, seen)
    value, changes = await _stored_mark(session, board)
    assert value == {"why": "score", "held": True}
    assert changes == [["org", "a", []], ["org", "b", []]]
    assert not await analyze_stats.marked_owners(session, [board], owed=True)


async def test_a_definition_mark_is_never_weakened_to_a_data_mark(session, users):
    """A job end after a group save must not make the old page servable again."""
    _, stored = await _board(session)
    await analyze_parts.mark_boards(
        session, [stored.board_id], analyze_parts.DEFINITION
    )
    await analyze_parts.mark_boards(session, [stored.board_id])
    why = (await analyze_parts.marks_of(session, [stored.board_id]))[stored.board_id][1]
    assert why == analyze_parts.DEFINITION
    assert not analyze_parts.serves_stored_page(why)
    assert analyze_parts.serves_stored_page(analyze_parts.DATA)


async def test_a_placeholder_holds_only_its_mark(session, users):
    """A board with a mark and no `board` part is not built."""
    _, stored = await _board(session)
    assert await analyze_parts.built_boards(session, [stored.board_id]) == {
        stored.board_id
    }
    await session.execute(
        sa.delete(AnalyzeBoardPart).where(AnalyzeBoardPart.board_id == stored.board_id)
    )
    await analyze_parts.mark_boards(session, [stored.board_id])
    assert await analyze_parts.built_boards(session, [stored.board_id]) == set()


async def test_deleting_a_board_row_deletes_its_mark(session, users):
    """The board row's delete trigger removes every part, the mark included."""
    benchmark, stored = await _board(session)
    await analyze_parts.mark_boards(session, [stored.board_id])
    await session.execute(
        sa.delete(AnalyzeGroupStats).where(
            AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id
        )
    )
    assert await analyze_parts.marks_of(session, [stored.board_id]) == {}


def _count_group_builds(monkeypatch) -> list[int]:
    """A counter of `_refresh_group` calls, which only a rebuild makes."""
    calls: list[int] = []
    real = analyze_stats._refresh_group

    async def counted(*args, **kwargs):
        """Count, then build."""
        calls.append(1)
        return await real(*args, **kwargs)

    monkeypatch.setattr(analyze_stats, "_refresh_group", counted)
    return calls


async def _held_analyze_locks(session) -> set[int]:
    """The advisory lock keys this test's transaction holds, as `hashtext` made them."""
    rows = await session.execute(
        sa.text(
            "SELECT classid::bigint, objid::bigint FROM pg_locks"
            " WHERE locktype = 'advisory' AND pid = pg_backend_pid()"
        )
    )
    return {
        int.from_bytes(
            ((high << 32) | low).to_bytes(8, "big", signed=False), "big", signed=True
        )
        for high, low in rows
    }


async def _trialless_job(session, task, status):
    """A harbor job of the task's family with no trial, as a cancelled launch leaves."""
    job = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        submitted_by=OWNER,
        task_id=task.task_id,
        status=status,
        harbor_job_config={},
        estimated_usd=None,
    )
    session.add(job)
    await session.flush()
    return job


async def _marked(session, benchmark) -> dict:
    """The marks on the benchmark's stored boards, by board id."""
    boards = await _boards(session, benchmark)
    return await analyze_parts.marks_of(session, [b.board_id for b in boards])


async def test_a_job_with_no_trials_marks_no_board(session, users, monkeypatch):
    """The incident: 258 cancelled jobs with no trial each rebuilt the whole board."""
    benchmark, tasks, _ = await _scored(session)
    await drain_score_queue(session)
    calls = _count_group_builds(monkeypatch)
    job = await _trialless_job(session, tasks[0], RunStatus.PENDING)
    job.status = RunStatus.CANCELLED
    await session.flush()
    await drain_score_queue(session, rebuild=False)
    assert await _marked(session, benchmark) == {}
    assert calls == []
    assert (
        await session.scalar(sa.select(sa.func.count(ScoreRefreshQueue.queue_id)))
    ) == 0


async def test_job_end_commits_take_no_analyze_lock_and_rebuild_nothing(
    session, users, monkeypatch
):
    """N scored changes mark one board and build nothing; one rebuild covers all."""
    benchmark, tasks, group = await _scored(session)
    await drain_score_queue(session, rebuild=False)
    [board] = await _boards(session, benchmark)
    calls = _count_group_builds(monkeypatch)
    key = await session.scalar(
        sa.text("SELECT hashtext(:k)::bigint"),
        {"k": f"analyze:{benchmark.benchmark_id}/{board.group_id}"},
    )
    for index in range(4):
        await _trial(
            session,
            group,
            tasks[0],
            model=f"model-{index}",
            reward=0.5,
            finished_at=FINISHED + timedelta(hours=index),
        )
        await drain_score_queue(session, rebuild=False)
    assert calls == []
    assert key not in await _held_analyze_locks(session)
    assert set(await _marked(session, benchmark)) == {board.board_id}
    await drain_score_queue(session)
    assert calls == [1]
    assert key in await _held_analyze_locks(session)
    assert await _marked(session, benchmark) == {}


@pytest.mark.parametrize(
    ("change", "marked"),
    [
        ("reward", True),
        ("cost", True),
        ("eligibility", True),
        ("task_visibility", True),
        ("judge_score", True),
    ],
)
async def test_every_change_a_board_can_read_marks_it(session, users, change, marked):
    """A queue row for a job holding a trial marks, whichever input moved, including
    ones no stored outcome holds (a judge score)."""
    benchmark, tasks, group = await _scored(session)
    await drain_score_queue(session)
    job, trial = await _trial(session, group, tasks[1], reward=0.3, cost=0.1)
    await drain_score_queue(session)
    assert await _marked(session, benchmark) == {}
    if change == "reward":
        await session.execute(
            sa.update(TrialReward)
            .where(TrialReward.trial_id == trial.trial_id)
            .values(value=0.9)
        )
    elif change == "cost":
        await session.execute(
            sa.update(Trial)
            .where(Trial.trial_id == trial.trial_id)
            .values(cost_usd=0.7)
        )
    elif change == "eligibility":
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == job.job_id)
            .values(purged_at=sa.func.now())
        )
    elif change == "judge_score":
        session.add(
            TrialCriterionResult(
                trial_id=trial.trial_id,
                dimension="reward",
                criterion_id="quality",
                kind=sorted(JUDGE_KINDS)[0],
                score=0.4,
                passed=True,
                status="scored",
            )
        )
        await session.flush()
        await drain_score_queue(session)
        assert await _marked(session, benchmark) == {}
        await session.execute(
            sa.update(TrialCriterionResult)
            .where(TrialCriterionResult.trial_id == trial.trial_id)
            .values(score=0.9)
        )
    elif change == "task_visibility":
        await session.execute(
            sa.update(Task)
            .where(Task.task_id == tasks[1].task_id)
            .values(visibility=TaskVisibility.PRIVATE)
        )
    queued = await session.scalar(sa.select(sa.func.count(ScoreRefreshQueue.queue_id)))
    assert queued, "the change must reach the queue for this test to mean anything"
    await drain_score_queue(session, rebuild=False)
    assert bool(await _marked(session, benchmark)) is marked


async def test_a_purged_run_marks_its_board_and_asks_for_a_rebuild(session, users):
    """A queue row of a purged job is a removal: mark, and start once it commits."""
    benchmark, tasks, group = await _scored(session)
    await drain_score_queue(session)
    job, _ = await _trial(session, group, tasks[0], model="model-z", reward=0.1)
    await drain_score_queue(session)
    session.sync_session.info.pop(REBUILD_KEY, None)
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == job.job_id)
        .values(purged_at=sa.func.now())
    )
    await drain_score_queue(session, rebuild=False)
    assert await _marked(session, benchmark)
    assert session.sync_session.info[REBUILD_KEY] == {
        ("benchmark", benchmark.benchmark_id)
    }


async def test_a_task_visibility_change_asks_for_a_rebuild(session, users):
    """A task-row change has no job, so it marks and starts at once."""
    benchmark, tasks, _ = await _scored(session)
    await drain_score_queue(session)
    session.sync_session.info.pop(REBUILD_KEY, None)
    await session.execute(
        sa.update(Task)
        .where(Task.task_id == tasks[0].task_id)
        .values(visibility=TaskVisibility.PRIVATE)
    )
    await drain_score_queue(session, rebuild=False)
    assert ("benchmark", benchmark.benchmark_id) in session.sync_session.info[
        REBUILD_KEY
    ]


async def test_a_new_version_of_a_family_on_a_board_marks_it(session, users):
    """A task insert waits for the drain, as it hides nothing, but the drain still marks
    a board that holds its family, as it did when every family-wide row marked."""
    benchmark, tasks, _ = await _scored(session)
    await drain_score_queue(session)
    assert await _marked(session, benchmark) == {}
    held = tasks[0]
    session.add(
        Task(
            org=held.org,
            name=held.name,
            version=held.version + 1,
            digest=f"sha256:{uuid4().hex}{uuid4().hex}",
            archive_digest=f"sha256:{uuid4().hex}{uuid4().hex}",
            contributor_id=held.contributor_id,
            title=held.title,
        )
    )
    await session.flush()

    await drain_score_queue(session, rebuild=False)

    assert await _marked(session, benchmark)


async def test_a_scored_change_asks_for_the_rebuild_it_marked(session, users):
    """A job end asks after its commit, so a board moves with nobody viewing it."""
    benchmark, tasks, group = await _scored(session)
    await drain_score_queue(session)
    session.sync_session.info.pop(REBUILD_KEY, None)
    await _trial(session, group, tasks[0], model="model-q", reward=0.4)
    await drain_score_queue(session, rebuild=False)
    assert await _marked(session, benchmark)
    assert session.sync_session.info[REBUILD_KEY] == {
        ("benchmark", benchmark.benchmark_id)
    }


async def test_a_job_with_no_trial_asks_for_nothing(session, users):
    """It marked nothing, so there is nothing for a pass to do."""
    _, tasks, _ = await _scored(session)
    await drain_score_queue(session)
    session.sync_session.info.pop(REBUILD_KEY, None)
    job = await _trialless_job(session, tasks[0], RunStatus.PENDING)
    job.status = RunStatus.CANCELLED
    await session.flush()
    await drain_score_queue(session, rebuild=False)
    assert REBUILD_KEY not in session.sync_session.info


async def test_only_the_runs_last_job_asks_past_the_gap(session, users):
    """A job with a sibling still going asks nothing; the last asks, past the gap."""
    benchmark, tasks, launch = await _scored(session)
    await drain_score_queue(session)
    info = session.sync_session.info
    info.pop(REBUILD_KEY, None)
    going, _ = await _trial(session, launch, tasks[0], model="model-g")
    going.status = RunStatus.RUNNING
    await _slot(session, launch, tasks[0], going)
    ended, _ = await _trial(session, launch, tasks[1], model="model-e")
    await _slot(session, launch, tasks[1], ended)
    await session.flush()
    await drain_score_queue(session, rebuild=False)
    owner = ("benchmark", benchmark.benchmark_id)
    assert REBUILD_KEY not in info
    assert RUN_FINISHED_KEY not in info
    going.status = RunStatus.SUCCEEDED
    await session.flush()
    await drain_score_queue(session, rebuild=False)
    assert info.pop(REBUILD_KEY) == {owner}
    assert info.pop(RUN_FINISHED_KEY) == {owner}


async def test_a_job_in_no_run_never_asks_past_the_gap(session, users):
    """Nothing ends with it, so a burst of such jobs still shares passes."""
    benchmark, tasks, group = await _scored(session)
    await drain_score_queue(session)
    info = session.sync_session.info
    info.pop(REBUILD_KEY, None)
    await _trial(session, group, tasks[0], model="model-q", reward=0.4)
    await drain_score_queue(session, rebuild=False)
    assert info.pop(REBUILD_KEY) == {("benchmark", benchmark.benchmark_id)}
    assert RUN_FINISHED_KEY not in info


def _starter_down_for(tried: list[tuple], failures: int):
    """A starter that records each call and fails the first *failures* of them, as an
    unreachable Temporal does."""

    async def start(kind, owner, run_finished):
        """Record the start; fail while Temporal is still down."""
        tried.append((kind, owner, run_finished))
        if len(tried) <= failures:
            raise RuntimeError("temporal is down")

    return start


async def test_a_failed_step_marks_its_boards_that_held_no_mark(isolated_engine):
    """The judge step runs on its groups' marks, which their steps cleared; when it
    fails, its boards get a mark, so the rerun after the failure runs it again."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    marked, unmarked = uuid4(), uuid4()
    async with factory() as session:
        await analyze_parts.mark_boards(session, [marked])
        await session.commit()
        marks = await analyze_parts.marks_of(session, [marked])

    async def broken(_session) -> None:
        """Fail as the pairing's statistics would."""
        raise RuntimeError("pairing failed")

    owner = ("benchmark", uuid4())
    held = [marked, unmarked]
    failed = await analyze_stats._rebuild_step(
        factory, owner, "judge", broken, held, marks
    )
    async with factory() as session:
        after = await analyze_parts.marks_of(session, held)
    assert (failed, set(after), after[marked]) == (True, set(held), marks[marked])


async def test_a_pass_over_an_unchanged_board_writes_nothing(session, users):
    """A pass that finds the same numbers leaves the row, its parts and its stamp."""
    benchmark, stored = await _board(session)
    before = await _stamp(session, stored.board_id)
    versions = await _row_versions(session, stored.board_id)
    await analyze_parts.mark_boards(session, [stored.board_id])
    await session.flush()
    with _statements(session) as seen:
        await analyze_rebuild.rebuild_all_marked(worker_sessions(session))
    updates = [s for s in seen if "UPDATE analyze_group_stats" in s]
    assert not [s for s in updates if "computed_at" in s]
    assert await _marked(session, benchmark) == {}
    assert before == await _stamp(session, stored.board_id)
    assert versions == await _row_versions(session, stored.board_id)


async def test_numbering_groups_already_in_place_writes_no_row(session, users):
    """Every pass numbers the groups, so a row already in place keeps its version."""
    benchmark, stored = await _board(session)
    version = sa.text(
        "SELECT xmin::text, ctid::text FROM analyze_group_stats WHERE board_id = :id"
    ).bindparams(id=stored.board_id)
    before = (await session.execute(version)).one()
    await analyze_stats._renumber_groups(session, benchmark)
    assert before == (await session.execute(version)).one()


async def test_a_pass_that_finds_a_new_trial_moves_the_stamp(session, users):
    """The stamp means the numbers moved, so a change still moves it."""
    benchmark, tasks, group = await _scored(session)
    await drain_score_queue(session)
    [stored] = await _boards(session, benchmark)
    before = await _stamp(session, stored.board_id)
    await _trial(session, group, tasks[0], model="model-q", reward=0.4)
    await drain_score_queue(session)
    assert before < await _stamp(session, stored.board_id)


async def test_a_pass_that_only_removes_a_part_moves_the_stamp(session, users):
    """A part the numbers no longer have is a change, though no part was rewritten."""
    _, stored = await _board(session)
    gone = analyze_parts._name("stats", "gone")
    session.add(
        analyze_parts.AnalyzeBoardPart(
            board_id=stored.board_id, part=gone, digest="old", content={}
        )
    )
    await session.flush()
    before = await _stamp(session, stored.board_id)
    await analyze_parts.mark_boards(session, [stored.board_id])
    await session.flush()
    await analyze_rebuild.rebuild_all_marked(worker_sessions(session))
    assert before < await _stamp(session, stored.board_id)
    left = await session.scalars(
        sa.select(analyze_parts.AnalyzeBoardPart.part).where(
            analyze_parts.AnalyzeBoardPart.board_id == stored.board_id
        )
    )
    assert gone not in set(left)


async def test_a_job_commit_never_touches_a_stored_page(session, users):
    """Only the worker's pass reads or writes a page, so a job end stays cheap."""
    _, tasks, group = await _scored(session)
    await drain_score_queue(session)
    await _trial(session, group, tasks[0], model="model-q", reward=0.4)
    with _statements(session) as seen:
        await drain_score_queue(session, rebuild=False)
    assert seen
    touched = [
        s
        for s in seen
        if re.search(r"\banalyze_group_stats\.page\b", s)
        or re.search(r"UPDATE analyze_group_stats\b", s)
    ]
    assert touched == []


async def test_an_agent_retry_of_a_scored_job_marks_no_board(session, users):
    """A retry links to a job with trials but holds none of its own until it ends."""
    benchmark, tasks, group = await _scored(session)
    source, _ = await _trial(session, group, tasks[0], model="model-z", reward=0.1)
    await drain_score_queue(session)
    retry = await _trialless_job(session, tasks[0], RunStatus.PENDING)
    retry.retry_of_job_id = source.job_id
    await session.flush()
    await drain_score_queue(session, rebuild=False)
    assert await _marked(session, benchmark) == {}


async def _flag(session, board_id):
    """The stored `scores_updating` of a board row, read past the identity map."""
    return await session.scalar(
        sa.select(AnalyzeGroupStats.scores_updating)
        .where(AnalyzeGroupStats.board_id == board_id)
        .execution_options(populate_existing=True)
    )


async def test_the_stored_updating_flag_follows_the_mark_and_not_its_bumps(
    session, users
):
    """The flag flips as the mark appears or goes; a bump writes no page row."""
    _, stored = await _board(session)
    await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
    assert await _flag(session, stored.board_id) is False
    await analyze_parts.mark_boards(session, [stored.board_id])
    await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
    assert await _flag(session, stored.board_id) is True
    version = await session.scalar(
        sa.select(sa.text("xmin::text"))
        .select_from(AnalyzeGroupStats)
        .where(AnalyzeGroupStats.board_id == stored.board_id)
    )
    await analyze_parts.mark_boards(session, [stored.board_id])
    await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
    assert version == await session.scalar(
        sa.select(sa.text("xmin::text"))
        .select_from(AnalyzeGroupStats)
        .where(AnalyzeGroupStats.board_id == stored.board_id)
    )
    seen = (await analyze_parts.marks_of(session, [stored.board_id]))[stored.board_id]
    await analyze_parts.clear_mark(session, stored.board_id, seen[0])
    await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
    assert await _flag(session, stored.board_id) is False


async def test_two_commits_share_a_new_groups_placeholder(isolated_engine):
    """Two first job ends of one group race to add its placeholder; neither fails, so
    neither loses its projection."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id=OWNER, role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.flush()
        benchmark, _ = await _benchmark(seed, 1)
        await seed.commit()
    group = uuid4()
    async with factory() as first, factory() as second:
        board = await analyze_stats._group_boards(
            first, benchmark.benchmark_id, [group]
        )
        racing = asyncio.create_task(
            analyze_stats._group_boards(second, benchmark.benchmark_id, [group])
        )
        await asyncio.sleep(0.3)
        await first.commit()
        assert await racing == board


async def test_a_score_committing_as_a_whole_build_clears_is_kept(isolated_engine):
    """A job's score commits while the build's clear waits on the mark row: the clear
    reads the row again and leaves the score, where the digest alone deleted it."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id=OWNER, role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.flush()
        benchmark, _ = await _benchmark(seed, 1)
        [board] = await analyze_stats._group_boards(
            seed, benchmark.benchmark_id, [uuid4()]
        )
        await analyze_parts.mark_boards(seed, [board])
        await seed.commit()
    scored = [("org", "a", ["d1"])]
    async with factory() as build, factory() as job:
        seen, _ = await _mark(build, board)
        await analyze_parts.mark_boards(job, [board], analyze_parts.SCORE, scored)
        clearing = asyncio.create_task(analyze_parts.clear_mark(build, board, seen))
        await asyncio.sleep(0.3)
        await job.commit()
        assert not await clearing
        await build.commit()
    async with factory() as after:
        assert await analyze_parts.scored_changes(after, [board]) == {board: scored}


async def test_a_partition_no_rebuild_stored_yet_reads_as_building(session, users):
    """A page names its group's partition before the rebuild stores it: the read waits
    on the group's marked row, since a refusal would strand the page until a reload."""
    benchmark, stored = await _board(session)
    principal = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    read = analyze_stats.read_group_status
    with pytest.raises(analyze_stats.AnalyzeStatsUnavailable):
        await read(session, principal, benchmark, stored.group_id, "v2")
    await analyze_parts.mark_boards(
        session, [stored.board_id], analyze_parts.DEFINITION
    )
    status = await read(session, principal, benchmark, stored.group_id, "v2")
    assert status["board_id"] == str(stored.board_id)
    assert status["building"] is True
    named = await read(session, principal, benchmark, stored.group_id, None)
    assert named["building"] is False


async def test_a_rolled_back_savepoint_keeps_its_transactions_rebuild_asks(
    isolated_engine, monkeypatch
):
    """A released savepoint unions its causes into the outer ask, a rolled-back one
    discards its causes, run-end flag, mark and ask, and outer rollback starts none."""
    started: list[tuple[str, object, bool]] = []

    async def start(kind, owner, run_finished):
        """Record the start instead of calling Temporal."""
        started.append((kind, owner, run_finished))

    monkeypatch.setattr(analyze_rebuild, "_starter", start)
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    owner_a, owner_b = ("benchmark", uuid4()), ("benchmark", uuid4())
    board_a, board_b = uuid4(), uuid4()
    async with factory() as session:
        await analyze_parts.mark_boards(session, [board_a])
        request_rebuilds(session, [owner_a], cause="definition")
        async with session.begin_nested():
            request_rebuilds(session, [owner_a], cause="removal")
        with pytest.raises(RuntimeError):
            async with session.begin_nested():
                await analyze_parts.mark_boards(session, [board_b])
                request_rebuilds(
                    session,
                    [owner_a, owner_b],
                    run_finished=True,
                    cause="run_completion",
                )
                raise RuntimeError("this family failed")
        assert analyze_rebuild.rebuild_causes(session) == {
            owner_a: ("definition", "removal")
        }
        await session.commit()
        assert analyze_rebuild.rebuild_causes(session) == {}
    async with factory() as session:
        assert set(await analyze_parts.marks_of(session, [board_a, board_b])) == {
            board_a
        }
        await analyze_parts.mark_boards(session, [board_b])
        request_rebuilds(session, [owner_b], cause="definition")
        async with session.begin_nested():
            request_rebuilds(
                session, [owner_b], run_finished=True, cause="run_completion"
            )
        await session.rollback()
        assert analyze_rebuild.rebuild_causes(session) == {}
    await background.drain_beside()
    assert started == [(*owner_a, False)]


async def test_closing_a_session_or_savepoint_discards_uncommitted_rebuild_asks(
    isolated_engine, monkeypatch
):
    """Closing a session or savepoint without commit drops its asks, including pre-SQL
    asks, while a closed nested savepoint leaves the outer transaction's ask intact."""
    started: list[tuple[str, object, bool]] = []

    async def start(kind, owner, run_finished):
        """Record the start instead of calling Temporal."""
        started.append((kind, owner, run_finished))

    monkeypatch.setattr(analyze_rebuild, "_starter", start)
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    owner_a, owner_b, owner_c = (
        ("benchmark", uuid4()),
        ("benchmark", uuid4()),
        ("benchmark", uuid4()),
    )
    board_a = uuid4()
    async with factory() as session:
        await analyze_parts.mark_boards(session, [board_a])
        request_rebuilds(session, [owner_a], run_finished=True, cause="definition")
    assert analyze_rebuild.rebuild_causes(session) == {}
    assert not (
        {REBUILD_KEY, RUN_FINISHED_KEY, analyze_rebuild._FRAMES_KEY}
        & session.sync_session.info.keys()
    )
    await session.execute(sa.select(1))
    await session.commit()
    await background.drain_beside()
    assert started == []

    request_rebuilds(session, [owner_b], cause="removal")
    await session.close()
    assert analyze_rebuild.rebuild_causes(session) == {}
    assert not (
        {REBUILD_KEY, RUN_FINISHED_KEY, analyze_rebuild._FRAMES_KEY}
        & session.sync_session.info.keys()
    )
    await session.execute(sa.select(1))
    await session.commit()
    await background.drain_beside()
    assert started == []

    await session.execute(sa.select(1))
    assert await analyze_parts.marks_of(session, [board_a]) == {}
    request_rebuilds(session, [owner_a], cause="definition")
    await session.begin_nested()
    request_rebuilds(
        session, [owner_a, owner_c], run_finished=True, cause="run_completion"
    )
    await session.run_sync(lambda s: s.get_nested_transaction().close())
    assert analyze_rebuild.rebuild_causes(session) == {owner_a: ("definition",)}
    await session.commit()
    await session.close()
    await background.drain_beside()
    assert started == [(*owner_a, False)]


async def test_an_ask_made_before_the_first_statement_starts_at_the_commit(
    isolated_engine, monkeypatch
):
    """An ask made before any SQL owns the session's own transaction, so it survives
    the commit and starts the rebuild."""
    started: list[tuple[str, object, bool]] = []

    async def start(kind, owner, run_finished):
        """Record the start instead of calling Temporal."""
        started.append((kind, owner, run_finished))

    monkeypatch.setattr(analyze_rebuild, "_starter", start)
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    owner = ("benchmark", uuid4())
    async with factory() as session:
        request_rebuilds(session, [owner], cause="definition")
        assert session.sync_session.get_transaction() is not None
        assert REBUILD_KEY in session.sync_session.info
        await session.commit()
    await background.drain_beside()
    assert started == [(*owner, False)]


async def test_a_board_whose_owner_is_gone_keeps_its_mark(session, users, monkeypatch):
    """No rebuild ran, so the board must not read as current."""
    benchmark, stored = await _board(session)
    await analyze_parts.mark_boards(session, [stored.board_id])

    async def no_owner(*_args):
        """Answer as the principal store does for a deleted user."""
        return None

    monkeypatch.setattr(
        analyze_stats.DatabasePrincipalRepository, "read_principal", no_owner
    )
    await analyze_stats.rebuild_benchmark(
        worker_sessions(session), benchmark.benchmark_id
    )
    assert set(await analyze_parts.marks_of(session, [stored.board_id])) == {
        stored.board_id
    }


async def test_a_held_boards_status_says_a_run_is_in_progress_and_asks_no_rebuild(
    session, users, monkeypatch
):
    """A score mark reads as a run in progress, for a viewer Zero does not serve too,
    and the read starts no rebuild: only a write asks, never a going run's score."""
    benchmark, stored = await _board(session)
    principal = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    asked: list[tuple] = []
    monkeypatch.setattr(analyze_rebuild, "_starter", _starter_down_for(asked, 0))
    read = analyze_stats.read_group_status
    scored = [("org", "a", ["d1"])]
    await analyze_parts.mark_boards(
        session, [stored.board_id], analyze_parts.SCORE, scored
    )
    # A read that asked would record its owner here, which no start shows uncommitted.
    session.sync_session.info.pop(REBUILD_KEY, None)
    status = await read(session, principal, benchmark, stored.group_id, None)
    assert (status["run_in_progress"], status["scores_updating"]) == (True, True)
    [(digest, _)] = (await analyze_parts.marks_of(session, [stored.board_id])).values()
    await analyze_parts.hold_mark(session, stored.board_id, digest)
    status = await read(session, principal, benchmark, stored.group_id, None)
    assert (status["run_in_progress"], status["scores_updating"]) == (True, True)
    await background.drain_beside()
    assert (asked, REBUILD_KEY in session.sync_session.info) == ([], False)
    owed = analyze_stats.marked_owners
    assert await owed(session, [stored.board_id], owed=True) == set()
    # The next score leaves the mark held: only the run's end makes it owe a pass.
    await analyze_parts.mark_boards(
        session, [stored.board_id], analyze_parts.SCORE, scored
    )
    assert await owed(session, [stored.board_id], owed=True) == set()
    await read(session, principal, benchmark, stored.group_id, None)
    await analyze_parts.mark_boards(session, [stored.board_id])
    assert await owed(session, [stored.board_id], owed=True) == {
        ("benchmark", benchmark.benchmark_id)
    }
    status = await read(session, principal, benchmark, stored.group_id, None)
    assert status["run_in_progress"] is False
    await background.drain_beside()
    assert (asked, REBUILD_KEY in session.sync_session.info) == ([], False)
