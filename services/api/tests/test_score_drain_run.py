"""The score drain's run: its listeners and timing line, the stages `_drain` takes in
lock order, and the two paths that project before a caller's locks."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from score_drain_support import _clock, _events, _lines, _named, _queued, _session

from ge_api.db.session import SETTLED_KEY
from ge_api.services import (
    analyze_stats,
    campaign_cells,
    canonical_task_counts,
    comparison_verdicts,
    publication_ranking,
    run_ends,
)
from ge_api.services import score_projection as sp
from ge_api.services.pass_timing import DRAIN_BOARD_TIMING, DrainBoardTiming

A, B, C, S = ("acme", "a"), ("acme", "b"), ("acme", "c"), ("acme", "s")
J1, J2, RUN, ASKED_RUN, ASKED_JOB = (uuid4() for _ in range(5))
LOCK_SECONDS, PROJECT_SECONDS = 2.0, 1.5


def _row(queue_id: int, family: tuple[str, str], job: Any = None) -> SimpleNamespace:
    """A queue row of *family*, a task change when *job* is None."""
    return _queued(queue_id, job, task_org=family[0], task_name=family[1])


class _Statements:
    """The three listeners a drain registers, as the test captures and drives them."""

    def __init__(self, events: SimpleNamespace) -> None:
        """Take the (target, name, callback) calls the event recorder saw."""
        named = _named(events.listened)
        self.count = named["before_cursor_execute"][2]
        self.finished = named["after_cursor_execute"][2]
        self.failed = named["handle_error"][2]


async def test_a_drain_counts_its_statements_and_logs_one_line(monkeypatch) -> None:
    """A drain logs what its families, jobs, steps, board work and statements counted,
    the database time summed from its listeners, and no commit window yet."""
    clock, lines, events = (
        _clock(monkeypatch),
        _lines(monkeypatch),
        _events(monkeypatch),
    )
    session, ctx = _session(), [object() for _ in range(4)]

    async def run(_session: Any, _queued: Any, tally: sp._Tally) -> int:
        """Stand in for the stages: count three cursors and move the tallies."""
        seen = _Statements(events)
        seen.count(None, None, None, None, ctx[0], None)
        clock.now = 0.5
        seen.finished(None, None, None, None, ctx[0], None)
        seen.finished(None, None, None, None, ctx[3], None)
        seen.count(None, None, None, None, ctx[1], None)
        seen.count(None, None, None, None, ctx[2], None)
        clock.now = 3.0
        seen.failed(SimpleNamespace(connection=object(), execution_context=ctx[2]))
        seen.failed(
            SimpleNamespace(
                connection=session.sync_connection, execution_context=ctx[1]
            )
        )
        tally.families, tally.projected = 2, {J1, J2}
        tally.looping, tally.looped = 1.0, 5.0
        tally.laps.update(
            skip=0.001, projection=0.25, run_lock=0.5, totals=0.75, campaign=1.0
        )
        tally.laps.update(comparisons=1.25, family_lock=0.125, turn_lock=0.07)
        tally.board.laps.update(
            owner_lock=0.01, holdings=0.02, mark_select=0.03, mark_write=0.04
        )
        tally.board.owners.update({("acme", J1), ("acme", J2)})
        tally.board.setup_rows = 9
        clock.now = 8.0
        return 4

    monkeypatch.setattr(sp, "_drain", run)

    assert await sp.drain(session, [_row(1, A, J1)]) == 4

    message, *values = lines.info.call_args.args
    assert values[:13] == [2, 2, 3, 1, 250, 500, 2500, 750, 1000, 1250, 8000, 125, 70]
    assert values[13:] == [10, 20, 30, 40, 2, 9, 3000, 0]
    assert message.count("%d") == len(values)
    lines.info.assert_called_once()


async def test_a_drain_registers_and_removes_its_listeners_on_its_connection(
    monkeypatch,
) -> None:
    """The drain listens to its connection's cursors and its engine's errors for its own
    run and removes exactly those listeners, with the drain flag set only inside."""
    _clock(monkeypatch), _lines(monkeypatch)
    events, session = _events(monkeypatch), _session()
    inside: dict[str, Any] = {}

    async def run(_session: Any, _queued: Any, _tally: sp._Tally) -> int:
        """Record the listeners and the drain flag while the stages would run."""
        inside["listened"] = list(events.listened)
        inside["flag"] = session.info.get(sp.DRAINING_KEY)
        inside["board"] = DRAIN_BOARD_TIMING.get()
        return 0

    monkeypatch.setattr(sp, "_drain", run)
    outer = DrainBoardTiming(lambda: 0.0)
    token = DRAIN_BOARD_TIMING.set(outer)
    try:
        await sp.drain(session, [_row(1, A)])
        assert DRAIN_BOARD_TIMING.get() is outer
    finally:
        DRAIN_BOARD_TIMING.reset(token)

    connection, engine = session.sync_connection, session.sync_connection.engine
    named = _named(events.listened)
    assert len(events.listened) == len(named) == 3
    assert {name: call[0] for name, call in named.items()} == {
        "before_cursor_execute": connection,
        "after_cursor_execute": connection,
        "handle_error": engine,
    }
    assert _named(events.removed) == named
    assert _named(inside["listened"]) == named
    assert (inside["flag"], inside["board"]) == (True, None)
    assert sp.DRAINING_KEY not in session.info


async def test_a_drain_given_no_rows_logs_nothing(monkeypatch) -> None:
    """A call given no rows runs and unregisters its listeners but logs no line."""
    _clock(monkeypatch)
    lines, events, session = _lines(monkeypatch), _events(monkeypatch), _session()
    monkeypatch.setattr(sp, "_drain", AsyncMock(return_value=0))

    assert await sp.drain(session, []) == 0

    lines.info.assert_not_called()
    assert sorted(_named(events.listened)) == [
        "after_cursor_execute",
        "before_cursor_execute",
        "handle_error",
    ]
    assert _named(events.removed) == _named(events.listened)


async def test_a_drain_that_raises_still_logs_and_cleans_up(monkeypatch) -> None:
    """A drain that raises re-raises, logs what it counted so far with no commit
    window, and leaves no listener or drain flag behind."""
    _clock(monkeypatch)
    lines, events, session = _lines(monkeypatch), _events(monkeypatch), _session()

    async def run(_session: Any, _queued: Any, tally: sp._Tally) -> int:
        """Count one statement, then fail."""
        _Statements(events).count(None, None, None, None, object(), None)
        tally.families = 1
        raise RuntimeError("stage failed")

    monkeypatch.setattr(sp, "_drain", run)

    with pytest.raises(RuntimeError, match="stage failed"):
        await sp.drain(session, [_row(1, A)])

    assert lines.info.call_args.args[1:4] == (1, 0, 1)
    assert lines.info.call_args.args[-1] == 0
    assert _named(events.removed) == _named(events.listened)
    assert sp.DRAINING_KEY not in session.info


async def test_a_drain_that_projected_logs_with_its_commit_window(monkeypatch) -> None:
    """A drain whose projection survives stays unlogged until its transaction
    commits, and the line then carries the time from that projection to the commit."""
    clock, lines, _ = _clock(monkeypatch), _lines(monkeypatch), _events(monkeypatch)
    session = _session()

    async def run(session_: Any, _queued: Any, tally: sp._Tally) -> int:
        """Note a projection end at 3 seconds."""
        clock.now = 3.0
        sp._note_projection(session_.sync_session, tally.line)
        return 0

    monkeypatch.setattr(sp, "_drain", run)

    await sp.drain(session, [_row(1, A, J1)])
    lines.info.assert_not_called()
    clock.now = 7.5
    sp.commit_drain_timings(session.sync_session)

    assert lines.info.call_args.args[-1] == 4500
    assert lines.info.call_args.args[11] == 3000


class _Stages:
    """The stages `_drain` takes, patched and recorded in `calls` as they run."""

    def __init__(self, monkeypatch, rows: list[Any], **options: Any) -> None:
        """Patch every stage the drain imports for *rows*; *options* choose what
        fails, which families are skipped and what each family decides."""
        self.calls: list[tuple[Any, ...]] = []
        self.projections: dict[tuple[str, str], tuple[Any, list[Any], Any]] = {}
        self.rows, self.options = rows, options
        self.clock = _clock(monkeypatch)
        alive = options.get("alive", [row.queue_id for row in rows])
        self.session = _session(scalars={"score_refresh_queue.queue_id": alive})
        self.session.info.update(options.get("info", {}))
        self.tally = sp._Tally(
            board=DrainBoardTiming(self.clock), line=sp._DrainLine(self.clock)
        )
        for target, name, stage in (
            (sp, "skip_unscored", self.skip),
            (sp, "lock_families", self.lock_families),
            (sp, "lock_runs", self.lock_runs),
            (sp, "_decide", self.decide),
            (sp, "_mark_skipped", self.mark_skipped),
            (sp, "_project_and_mark", self.project),
            (sp, "_project_only", self.batch_project),
            (sp, "_mark_and_dequeue_batch", self.commit_batch),
            (run_ends, "settled_runs", self.settled_runs),
            (run_ends, "run_families", self.run_families),
            (run_ends, "ask_settled_now", self.ask),
            (analyze_stats, "lock_family_owners", self.lock_owners),
            (publication_ranking, "lock_publications", self.lock_publications),
            (campaign_cells, "follow_queued_jobs", self.follow_jobs),
            (comparison_verdicts, "follow_comparisons", self.follow_comparisons),
        ):
            monkeypatch.setattr(target, name, stage)

    @property
    def names(self) -> list[str]:
        """The stages that ran, in order."""
        return [call[0] for call in self.calls]

    def args(self, name: str) -> list[tuple[Any, ...]]:
        """The arguments of each call to the stage *name*."""
        return [call[1:] for call in self.calls if call[0] == name]

    async def skip(self, _s: Any, queued: Any, deferred: Any) -> list[Any]:
        """Drop the skipped families' rows from the *queued* list and name them."""
        self.calls.append(("skip",))
        found = self.options.get("skipped", {})
        deferred.update(found)
        gone = {queue_id for ids in found.values() for queue_id in ids}
        return [row for row in queued if row.queue_id not in gone]

    async def lock_families(self, _s: Any, families: Any) -> None:
        """Spend `LOCK_SECONDS` locking *families*, or fail as the test asks."""
        self.calls.append(("lock_families", set(families)))
        self.clock.now += LOCK_SECONDS
        if (error := self.options.get("lock_error")) is not None:
            raise error

    async def lock_runs(self, _s: Any, runs: Any) -> None:
        """Record the runs locked."""
        self.calls.append(("lock_runs", set(runs)))

    async def settled_runs(self, _s: Any, jobs: Any) -> set[Any]:
        """The one run every job finished in, none for no jobs, the asked job's own."""
        self.calls.append(("settled_runs", set(jobs)))
        return {ASKED_RUN if ASKED_JOB in jobs else RUN} if jobs else set()

    async def decide(self, _s: Any, plan: sp._Plan, _laps: Any, planned: Any) -> None:
        """Mark the boards this family is set to mark, then fail if asked to."""
        family = (plan.rows[0].task_org, plan.rows[0].task_name)
        self.calls.append(("decide", family, set(planned)))
        plan.marks = set(self.options.get("marks", {}).get(family, ()))
        if family in self.options.get("decide_fails", ()):
            raise RuntimeError(f"decide {family[1]}")

    async def run_families(self, _s: Any, runs: Any) -> set[Any]:
        """The family a settled run touches, none for no runs."""
        self.calls.append(("run_families", set(runs)))
        return {C} if runs else set()

    async def lock_owners(self, _s: Any, boards: Any) -> None:
        """Record the boards whose owners are locked."""
        self.calls.append(("lock_owners", set(boards)))

    async def lock_publications(self, _s: Any, families: Any) -> None:
        """Record the families whose publications are locked, or fail as asked."""
        self.calls.append(("lock_publications", set(families)))
        if (error := self.options.get("publication_error")) is not None:
            raise error

    async def mark_skipped(self, _s: Any, skipped: Any) -> int:
        """Count the skipped families as the test says were left unmarked."""
        self.calls.append(("mark_skipped", dict(skipped)))
        return self.options.get("unmarked", 0)

    async def project(
        self, session: Any, org: str, name: str, plan: sp._Plan, tally: Any
    ) -> None:
        """Spend `PROJECT_SECONDS` projecting the family, or fail as asked."""
        self.calls.append(("project", (org, name)))
        self.projections[(org, name)] = (session, plan.rows, tally)
        self.clock.now += PROJECT_SECONDS
        if (org, name) in self.options.get("project_fails", ()):
            raise RuntimeError(f"project {name}")

    async def batch_project(
        self, session: Any, org: str, name: str, plan: sp._Plan, tally: Any
    ) -> None:
        """Fail if asked so batch savepoint rolls back before per-family fallback."""
        if (org, name) in self.options.get("project_fails", ()):
            raise RuntimeError(f"project {name}")

    async def commit_batch(self, session: Any, batch: Any, tally: Any) -> None:
        """Record committed batch projections once the batch savepoint succeeds."""
        for (org, name), plan, _ in batch:
            self.calls.append(("project", (org, name)))
            self.projections[(org, name)] = (session, plan.rows, tally)
            self.clock.now += PROJECT_SECONDS

    async def ask(self, _s: Any) -> None:
        """Record the settled-ask flush."""
        self.calls.append(("ask_settled_now",))

    async def follow_jobs(self, _s: Any, projected: Any, *, families: Any) -> None:
        """Record the campaign follow of these jobs and families."""
        self.calls.append(("follow_jobs", set(projected), set(families)))

    async def follow_comparisons(self, _s: Any, projected: Any) -> None:
        """Record the comparison follow of these jobs."""
        self.calls.append(("follow_comparisons", set(projected)))

    async def drain(self) -> int:
        """Run `_drain` over the rows, returning its failures."""
        return await sp._drain(self.session, self.rows, self.tally)


ROWS = [_row(1, A, J1), _row(2, B), _row(3, B, J2)]


async def test_the_stages_take_their_locks_in_order_and_follow_what_projected(
    monkeypatch,
) -> None:
    """Families, run turns, run decisions, owners, publications, then each family's
    projection, the settled asks and the two follows, each stage taken once."""
    marks = {A: {A}, B: {B, C}}
    stages = _Stages(monkeypatch, ROWS, marks=marks)

    assert await stages.drain() == 0

    assert stages.names == [
        "skip",
        "lock_families",
        "settled_runs",
        "settled_runs",
        "lock_runs",
        "decide",
        "decide",
        "run_families",
        "lock_owners",
        "lock_publications",
        "project",
        "project",
        "ask_settled_now",
        "follow_jobs",
        "follow_comparisons",
    ]
    assert stages.args("lock_families") == [({A, B},)]
    assert stages.args("settled_runs") == [(set(),), ({J1, J2},)]
    assert stages.args("lock_runs") == [({RUN},)]
    assert stages.args("decide") == [(A, {RUN}), (B, {RUN})]
    assert stages.args("lock_owners") == [({A, B, C},)]
    assert stages.args("project") == [(A,), (B,)]
    assert {k: v[1] for k, v in stages.projections.items()} == {
        A: [ROWS[0]],
        B: [ROWS[1], ROWS[2]],
    }
    assert all(v[0] is stages.session for v in stages.projections.values())
    assert all(v[2] is stages.tally for v in stages.projections.values())
    assert stages.args("follow_jobs") == [({J1, J2}, {B})]
    assert stages.args("follow_comparisons") == [({J1, J2},)]
    assert stages.tally.families == 2
    assert stages.tally.projected == {J1, J2}
    assert (stages.tally.looping, stages.tally.looped) == (
        LOCK_SECONDS,
        LOCK_SECONDS + 2 * PROJECT_SECONDS,
    )
    assert DRAIN_BOARD_TIMING.get() is None


async def test_a_drain_that_holds_the_locks_first_projects_only_what_is_still_queued(
    monkeypatch,
) -> None:
    """Rows another drain already projected and dequeued while this one waited for the
    family locks are dropped before their families are planned."""
    stages = _Stages(monkeypatch, ROWS, alive=[2, 3])

    assert await stages.drain() == 0

    from ge_api.services.score_drain import DRAIN_KEY

    assert stages.args("decide") == [(B, {RUN})]
    assert stages.args("project") == [(B,)]
    assert stages.tally.projected == {J2}
    assert stages.session.info.get(DRAIN_KEY) is True


async def test_a_failed_family_lock_fails_every_row_and_plans_nothing(
    monkeypatch,
) -> None:
    """A lock that fails stamps and keeps all the rows for the next change, counts each
    family as failed, and projects nothing."""
    error = RuntimeError("lock timeout")
    stages = _Stages(monkeypatch, ROWS, lock_error=error)

    assert await stages.drain() == 2

    assert stages.session.info[sp.FAILED_KEY] == {1, 2, 3}
    assert stages.args("project") == []
    assert stages.args("decide") == []
    stages.session.scalars.assert_not_awaited()
    assert stages.args("follow_jobs") == [(set(), set())]


async def test_a_family_whose_decision_fails_marks_nothing_and_fails_its_rows(
    monkeypatch,
) -> None:
    """A family that cannot decide drops its boards from the owner lock, is not
    projected, and is stamped failed while the other family projects."""
    stages = _Stages(monkeypatch, ROWS, marks={A: {A}, B: {B}}, decide_fails=[B])

    assert await stages.drain() == 1

    assert stages.args("lock_owners") == [({A},)]
    assert stages.args("project") == [(A,)]
    assert stages.session.info[sp.FAILED_KEY] == {2, 3}
    assert stages.tally.projected == {J1}
    assert stages.args("follow_jobs") == [({J1}, set())]


async def test_a_family_whose_projection_fails_is_stamped_and_not_followed(
    monkeypatch,
) -> None:
    """A projection that fails stamps its own rows failed, adds neither its jobs nor
    its family to the follows, and leaves the other family's projection alone."""
    stages = _Stages(monkeypatch, ROWS, project_fails=[B])

    assert await stages.drain() == 1

    assert stages.args("project") == [(A,), (B,)]
    assert stages.session.info[sp.FAILED_KEY] == {2, 3}
    assert stages.args("follow_jobs") == [({J1}, set())]


@pytest.mark.parametrize(
    ("unmarked", "failed", "followed"),
    [
        pytest.param(0, 0, {S, B}, id="marked-and-followed"),
        pytest.param(1, 1, {B}, id="unmarked-counts-and-is-not-followed"),
    ],
)
async def test_skipped_families_are_marked_once_and_followed_when_marked(
    monkeypatch, unmarked, failed, followed
) -> None:
    """The families the skip dequeued join the owner lock and their rows' marks, are
    followed with the job-less families, and count as failed when their mark failed."""
    skipped = {S: [9]}
    stages = _Stages(
        monkeypatch, ROWS, skipped=skipped, unmarked=unmarked, marks={A: {A}}
    )

    assert await stages.drain() == failed

    assert stages.args("mark_skipped") == [(skipped,)]
    assert stages.args("lock_owners") == [({A, S},)]
    assert stages.args("follow_jobs") == [({J1, J2}, followed)]
    assert stages.names.index("lock_owners") < stages.names.index("mark_skipped")


async def test_a_drain_locks_every_publication_it_recounts_before_its_first_recount(
    monkeypatch,
) -> None:
    """Skipped and planned families lock their publications together: task by task,
    two commits holding one publication each could wait for the other's."""
    stages = _Stages(monkeypatch, ROWS, skipped={S: [9]})

    assert await stages.drain() == 0

    assert stages.args("lock_publications") == [({A, B, S},)]
    held = stages.names.index("lock_publications")
    assert stages.names.index("lock_owners") < held < stages.names.index("mark_skipped")


async def test_a_family_whose_decision_failed_keeps_its_publications_unlocked(
    monkeypatch,
) -> None:
    """A failed family recounts nothing in this commit, so its publications stay free
    for others."""
    stages = _Stages(monkeypatch, ROWS, skipped={S: [9]}, decide_fails=[B])

    assert await stages.drain() == 1

    assert stages.args("lock_publications") == [({A, S},)]


async def test_a_drain_of_one_family_leaves_its_publications_to_the_recount(
    monkeypatch,
) -> None:
    """One recount locks its publications sorted by itself, so a commit on one task,
    which most are, runs no extra statement."""
    stages = _Stages(monkeypatch, [_row(1, A, J1)])

    assert await stages.drain() == 0

    assert stages.args("project") == [(A,)]
    assert stages.args("lock_publications") == []


async def test_a_drain_locks_what_its_caller_recounts_with_its_own_publications(
    monkeypatch,
) -> None:
    """A version's delete recounts more families after its drain: were their locks
    apart, a commit counted in both could hold one and wait for the other."""
    info = {sp.PLAN_RECOUNTS: {B, C}}
    stages = _Stages(monkeypatch, [_row(1, A, J1)], info=info)

    assert await stages.drain() == 0

    assert stages.args("lock_publications") == [({A, B, C},)]
    assert stages.args("project") == [(A,)]


async def test_a_failed_publication_lock_still_projects_every_family(
    monkeypatch, caplog
) -> None:
    """The early lock only sets the order: when it fails, each family still projects
    and its own recount asks for its rows, and the log names the failure."""
    error = RuntimeError("lock timeout")
    stages = _Stages(monkeypatch, ROWS, publication_error=error)

    assert await stages.drain() == 0

    assert "publication lock failed families=2 type=RuntimeError" in caplog.text

    assert stages.args("project") == [(A,), (B,)]
    assert sp.FAILED_KEY not in stages.session.info


async def test_a_settled_ask_another_path_recorded_joins_this_drains_plan(
    monkeypatch,
) -> None:
    """The jobs another path asked to settle have their runs locked with this drain's
    and their families marked, so the asks at its end lock nothing new."""
    stages = _Stages(monkeypatch, ROWS, marks={A: {A}}, info={SETTLED_KEY: {ASKED_JOB}})

    assert await stages.drain() == 0

    assert stages.args("settled_runs") == [({ASKED_JOB},), ({J1, J2},)]
    assert stages.args("lock_runs") == [({RUN, ASKED_RUN},)]
    assert stages.args("run_families") == [({ASKED_RUN},)]
    assert stages.args("lock_owners") == [({A, C},)]


async def test_a_drain_locks_the_member_rows_of_its_queued_families_alone(
    monkeypatch,
) -> None:
    """The rows' jobs and a settled ask each belong to a run with other tasks: the
    drain's first lock names the queued families and asks to follow no run."""
    lock = AsyncMock(return_value=[])
    monkeypatch.setattr(canonical_task_counts, "lock_canonical_members", lock)
    stages = _Stages(monkeypatch, ROWS, info={SETTLED_KEY: {ASKED_JOB}})

    assert await stages.drain() == 0

    lock.assert_awaited_once_with(stages.session, families={A, B}, follow_runs=False)


async def test_a_caller_that_defers_the_follows_gets_the_jobs_and_families(
    monkeypatch,
) -> None:
    """When the caller deferred the follows, the drain hands it the projected jobs and
    the job-less families and runs neither follow itself."""
    deferred: tuple[set[Any], set[Any]] = (set(), set())
    stages = _Stages(monkeypatch, ROWS, info={sp.DEFER_KEY: deferred})

    assert await stages.drain() == 0

    assert deferred == ({J1, J2}, {B})
    assert stages.names[-1] == "ask_settled_now"
    assert stages.args("follow_jobs") == []
    assert stages.args("follow_comparisons") == []


async def _before_locks(
    monkeypatch, info: dict[str, Any] | None = None, **call: Any
) -> SimpleNamespace:
    """Run `project_before_locks`, recording the session's flags as each stage sees
    them; *info* seeds the session and *call* the call's own arguments."""
    seen = SimpleNamespace(calls=[], session=_session(), result=None, projected=None)
    seen.session.info.update(info or {})

    async def pending(session: Any) -> None:
        """Record the flags and, when deferring, what the drain left its caller."""
        seen.calls.append(("pending", dict(session.info)))
        if sp.DEFER_KEY in session.info:
            session.info[sp.DEFER_KEY][0].add(J1)
            session.info[sp.DEFER_KEY][1].add(A)

    async def asked(session: Any) -> None:
        """Record the flags when the settled asks run."""
        seen.calls.append(("asked", dict(session.info)))

    monkeypatch.setattr(sp, "project_pending", pending)
    monkeypatch.setattr(run_ends, "ask_settled_now", asked)
    seen.result = await sp.project_before_locks(seen.session, **call)
    return seen


async def test_projecting_before_locks_sets_its_flags_only_for_the_pass(
    monkeypatch,
) -> None:
    """The pass marks itself settling with the owners the caller will lock and the
    deferral slot, projects then asks, and leaves none of those flags behind."""
    owners = [uuid4(), uuid4()]
    seen = await _before_locks(monkeypatch, owners=owners, defer=True)

    during = {
        sp.SETTLING_KEY: True,
        sp.PLAN_OWNERS: set(owners),
        sp.DEFER_KEY: ({J1}, {A}),
    }
    assert seen.calls == [("pending", during), ("asked", during)]
    assert seen.result == ({J1}, {A})
    assert seen.session.info == {}


async def test_projecting_before_locks_hands_the_drain_what_the_caller_recounts(
    monkeypatch,
) -> None:
    """The families the caller recounts afterwards reach the drain, and only it."""
    seen = await _before_locks(monkeypatch, recounts=[A, B])

    assert seen.calls[0][1][sp.PLAN_RECOUNTS] == {A, B}
    assert seen.session.info == {}


async def test_projecting_before_locks_without_a_deferral_returns_nothing_to_follow(
    monkeypatch,
) -> None:
    """With no deferral asked the drain's follows run inside it, and the call returns
    two empty sets."""
    seen = await _before_locks(monkeypatch)

    assert seen.calls[0][1] == {sp.SETTLING_KEY: True, sp.PLAN_OWNERS: set()}
    assert seen.result == (set(), set())


@pytest.mark.parametrize("flag", [sp.DRAINING_KEY, sp.SETTLING_KEY])
async def test_projecting_before_locks_inside_a_drain_or_a_pass_does_nothing(
    monkeypatch, flag
) -> None:
    """A drain or an outer pass already settles everything this one would: the call
    projects nothing, asks nothing and leaves the session's flags as they were."""
    seen = await _before_locks(monkeypatch, {flag: True}, defer=True)

    assert seen.calls == []
    assert seen.result == (set(), set())
    assert seen.session.info == {flag: True}


async def test_a_failed_projection_before_locks_still_clears_the_flags(
    monkeypatch,
) -> None:
    """A projection that raises reaches the caller with the session's flags cleared."""
    session = _session()
    monkeypatch.setattr(sp, "project_pending", AsyncMock(side_effect=RuntimeError("x")))

    with pytest.raises(RuntimeError, match="x"):
        await sp.project_before_locks(session, [uuid4()], defer=True)

    assert session.info == {}


async def test_the_mark_comes_between_the_projection_and_the_campaign_follows(
    monkeypatch,
) -> None:
    """Projection runs with its follows deferred, then the caller's mark, then the
    campaign follow for what projected, then the comparison follow."""
    session, owners = _session(), [uuid4()]
    calls: list[tuple[Any, ...]] = []

    async def project(session_: Any, owners_: Any, *, defer: bool, recounts: Any):
        """Record the projection and hand back the jobs and families to follow."""
        calls.append(("project", session_, owners_, defer, recounts))
        return {J1}, {A}

    async def mark() -> None:
        """Record the caller's mark."""
        calls.append(("mark",))

    async def jobs(session_: Any, projected: Any, *, families: Any) -> None:
        """Record the campaign follow."""
        calls.append(("jobs", session_, projected, families))

    async def comparisons(session_: Any, projected: Any) -> None:
        """Record the comparison follow."""
        calls.append(("comparisons", session_, projected))

    monkeypatch.setattr(sp, "project_before_locks", project)
    monkeypatch.setattr(campaign_cells, "follow_queued_jobs", jobs)
    monkeypatch.setattr(comparison_verdicts, "follow_comparisons", comparisons)

    await sp.project_then_mark(session, mark, owners, {B})

    assert calls == [
        ("project", session, owners, True, {B}),
        ("mark",),
        ("jobs", session, {J1}, {A}),
        ("comparisons", session, {J1}),
    ]
