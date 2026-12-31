"""A team trial's stored seat-score parts: what each audience's part says of a seat."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.services import trial_seat_scores as scores

#: One root's members by seat name, as `trial_team_members` holds their activity.
MEMBERS = {
    "idle": "not_used",
    "lead": "used",
    "legacy": None,
    "lost": "unknown",
    "worker": "used",
}


def test_the_activity_part_says_not_used_and_nothing_else_of_a_seat() -> None:
    """A root-only reader learns which seats did no work, and cannot tell a seat of
    unknown activity from a used one that has no score."""
    payload = scores.activity_payload(MEMBERS)
    assert payload == {
        "version": 1,
        "seats": [
            {"seat": "idle", "status": "not_used"},
            {"seat": "lead", "status": "ungraded"},
            {"seat": "legacy", "status": "ungraded"},
            {"seat": "lost", "status": "ungraded"},
            {"seat": "worker", "status": "ungraded"},
        ],
    }


def test_a_used_seats_zero_is_a_score_and_an_idle_seats_number_is_only_a_conflict() -> (
    None
):
    """0.0 reaches a used seat as a score; an idle seat's number never leaves."""
    payload = scores.counted_payload(
        MEMBERS, "ok", {"lead": (0.0, False), "idle": (0.4375, False)}
    )
    assert payload == {
        "version": 1,
        "seats": [{"seat": "idle", "conflict": True}, {"seat": "lead", "score": 0.0}],
    }
    assert "0.4375" not in json.dumps(payload)


def test_a_grader_that_calls_a_used_seat_not_used_is_a_conflict_with_no_score() -> None:
    """The marker disagrees with the run's own evidence, so no score is stored."""
    payload = scores.counted_payload(MEMBERS, "ok", {"worker": (None, True)})
    assert payload == {"version": 1, "seats": [{"seat": "worker", "conflict": True}]}


@pytest.mark.parametrize(
    ("status", "grades"),
    [
        ("ok", {}),
        ("ok", {"lost": (0.5, False), "legacy": (0.5, False)}),
        ("ok", {"idle": (None, True)}),
        ("ok", {"stranger": (0.5, False)}),
        ("unavailable", {"lead": (0.5, False)}),
        ("malformed", {"lead": (0.5, False)}),
        (None, {}),
    ],
    ids=[
        "no seat graded",
        "unknown activity",
        "both say not used",
        "a name the team lacks",
        "unavailable report",
        "malformed report",
        "no report",
    ],
)
def test_a_grade_that_changes_no_seat_stores_no_overlay(status, grades) -> None:
    """With nothing to add to the activity part there is no counted part, so its
    absence tells a reader nothing."""
    assert scores.counted_payload(MEMBERS, status, grades) is None


class Replies:
    """A session that answers each read by the first table it reads from, and keeps
    each statement it ran with its parameters."""

    def __init__(self, **tables: list[Any]) -> None:
        """Answer a read of each named table with its rows."""
        self.tables = tables
        self.ran: list[tuple[str, Any]] = []

    async def execute(self, statement: sa.ClauseElement, values: Any = None) -> Any:
        """Run one statement: a read gives its table's rows, a write gives none."""
        compiled = statement.compile(dialect=postgresql.dialect())
        sql = str(compiled)
        self.ran.append((sql, values or dict(compiled.params)))
        if not isinstance(statement, sa.Select):
            return None
        return MappedRows(self.tables.get(sql.split("FROM ")[1].split()[0], []))

    async def scalars(self, statement: Any) -> list[Any]:
        """Run one read of trials: the touched ones, then none of them is a root."""
        sql = str(statement.compile(dialect=postgresql.dialect()))
        self.ran.append((sql, None))
        return self.tables.get("touched", []) if " UNION " in sql else []

    def wrote(self, verb: str, table: str) -> list[Any]:
        """The parameters of each *verb* statement on *table*."""
        return [values for sql, values in self.ran if sql.startswith(f"{verb} {table}")]


class MappedRows(list[Any]):
    """Rows that a caller may also read as mappings."""

    def mappings(self) -> list[Any]:
        """The same rows, stored as mappings."""
        return list(self)

    def all(self) -> list[Any]:
        """Every row."""
        return list(self)


ROOT, ROOT_JOB = uuid4(), uuid4()


def _trial(trial: UUID, job: UUID, **state: bool) -> Any:
    """One trial of ROOT's scope, unpurged and uncounted unless *state* says so."""
    row = {"purged": False, "counted": False, **state}
    return SimpleNamespace(root_id=ROOT, trial_id=trial, job_id=job, **row)


def _scope(*trials: Any, markers: tuple[Any, ...] = ()) -> Any:
    """A pass's scope over ROOT alone."""
    jobs = frozenset(trial.job_id for trial in trials)
    return scores.SeatScoreScope(markers, frozenset({ROOT}), trials, jobs)


def _graded(
    *trials: UUID, stored: list[Any] | None = None, status: str = "ok"
) -> Replies:
    """A session where ROOT has one used seat and each of *trials* scored it 0.5 in a
    report of *status*."""
    return Replies(
        trial_team_members=[(ROOT, "lead", "used")],
        trial_seat_grade_reports=[(t, status, "lead", 0.5, False) for t in trials],
        trial_seat_score_parts=stored or [],
    )


async def _stored(session: Replies, scope: Any) -> dict[tuple[UUID, str], Any]:
    """The parts one store upserts, by subject and part."""
    await scores.store_seat_scores(session, scope)  # type: ignore[arg-type]
    written = session.wrote("INSERT", "INTO trial_seat_score_parts")
    return {(p["subject_trial_id"], p["part"]): p for rows in written for p in rows}


async def test_a_pass_reads_its_markers_before_any_source_and_deletes_only_those() -> (
    None
):
    """A marker that commits after the first read is not in the delete, so it keeps
    hiding a part that was worked out without its write."""
    marker = (ROOT_JOB, "counted", 7)
    session = Replies(trial_seat_score_pending=[marker])
    scope = await scores.seat_score_scope(session, {ROOT_JOB})  # type: ignore[arg-type]
    assert "FROM trial_seat_score_pending" in session.ran[0][0]
    assert scope.markers == (marker,)

    await scores.store_seat_scores(session, scope)  # type: ignore[arg-type]
    deleted = session.wrote("DELETE", "FROM trial_seat_score_pending")
    assert [list(row.values()) for row in deleted] == [[[ROOT_JOB], ["counted"], [7]]]
    matched = ", ".join(
        f"trial_seat_score_pending.{column}" for column in ("job_id", "scope", "ask_id")
    )
    assert f"WHERE ({matched}) IN" in session.ran[-1][0]


async def test_a_replacing_grade_fills_the_overlay_with_its_own_job_and_purge() -> None:
    """The overlay names both trials with each one's job and purge, and the regrade's
    page links to the root without copying a score."""
    regrade, job = uuid4(), uuid4()
    parts = await _stored(
        _graded(regrade),
        _scope(_trial(ROOT, ROOT_JOB), _trial(regrade, job, counted=True, purged=True)),
    )
    assert set(parts) == {
        (ROOT, "activity"),
        (ROOT, "counted"),
        (regrade, "root_link"),
    }
    overlay, link = parts[ROOT, "counted"], parts[regrade, "root_link"]
    assert overlay["payload"]["seats"] == [{"seat": "lead", "score": 0.5}]
    assert (overlay["root_job_id"], overlay["root_purged"]) == (ROOT_JOB, False)
    assert (overlay["grade_trial_id"], overlay["grade_job_id"]) == (regrade, job)
    assert overlay["grade_purged"] is True
    assert (link["subject_job_id"], link["subject_purged"]) == (job, True)
    assert (link["root_trial_id"], link["payload"]) == (ROOT, None)


async def test_two_counted_trials_store_no_overlay() -> None:
    """Nothing says which of two counted trials is the root's grade, so neither is."""
    first, second, job = uuid4(), uuid4(), uuid4()
    parts = await _stored(
        _graded(first, second),
        _scope(
            _trial(ROOT, ROOT_JOB),
            _trial(first, job, counted=True),
            _trial(second, job, counted=True),
        ),
    )
    assert (ROOT, "activity") in parts
    assert (ROOT, "counted") not in parts


async def test_a_root_with_no_trials_left_loses_its_parts() -> None:
    """A touched trial that is no root now has no scope rows, and keeps no part."""
    stored = [{"subject_trial_id": ROOT, "part": "activity"}]
    session = Replies(touched=[ROOT], trial_seat_score_parts=stored)
    scope = await scores.seat_score_scope(session, {ROOT_JOB})  # type: ignore[arg-type]
    assert scope.trials == ()
    assert await _stored(session, scope) == {}
    deleted = session.wrote("DELETE", "FROM trial_seat_score_parts")
    assert [list(row.values()) for row in deleted] == [[[ROOT], ["activity"]]]


def _sql(statement: sa.ClauseElement) -> str:
    """One statement on one line, as PostgreSQL reads it, with its values in place."""
    compiled = statement.compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )
    return " ".join(str(compiled).split())


#: The clause that keeps team trials alone.
HAS_TEAM = (
    "(EXISTS (SELECT * FROM trial_team_members "
    "WHERE trial_team_members.trial_id = trials.trial_id))"
)


def test_a_write_reaches_the_roots_of_its_trials_and_of_the_parts_stored_from_it() -> (
    None
):
    """A job's team trials, its regrades and the trials they regrade; and by the stored
    part alone, the old root of a regrade that moved or a trial that left its job."""
    asked = f"= ANY (ARRAY['{ROOT_JOB}'])"
    part = "trial_seat_score_parts"
    assert _sql(scores._touched([ROOT_JOB])).split(" UNION ") == [
        f"SELECT trials.trial_id FROM trials WHERE trials.job_id {asked} "
        f"AND {HAS_TEAM}",
        "SELECT trials.trial_id FROM trials "
        "JOIN job_submissions ON job_submissions.job_id = trials.job_id "
        f"WHERE trials.job_id {asked} "
        "AND job_submissions.retry_of_trial_id IS NOT NULL",
        "SELECT job_submissions.retry_of_trial_id FROM job_submissions "
        f"WHERE job_submissions.job_id {asked} "
        "AND job_submissions.retry_of_trial_id IS NOT NULL",
        *(
            f"SELECT {part}.root_trial_id FROM {part} WHERE {part}.{column} {asked}"
            for column in ("root_job_id", "grade_job_id", "subject_job_id")
        ),
    ]


def test_a_lineage_starts_at_a_team_root_and_counts_no_deeper_regrade(
    monkeypatch,
) -> None:
    """Every regrade below a root with a job and seats is read, and the Grades rule
    picks the counted one from the root and its direct regrades."""
    monkeypatch.setattr(
        scores, "counted_grade", lambda _trial: sa.literal_column("the_grades_rule")
    )
    assert _sql(scores._lineage([ROOT])) == (
        "WITH RECURSIVE below(trial_id, root_id) AS ("
        "SELECT trials.trial_id AS trial_id, trials.trial_id AS root_id FROM trials "
        f"WHERE trials.trial_id = ANY (ARRAY['{ROOT}']) "
        f"AND trials.job_id IS NOT NULL AND {HAS_TEAM} "
        "UNION SELECT trials_1.trial_id AS trial_id, below.root_id AS root_id "
        "FROM trials AS trials_1 JOIN job_submissions AS job_submissions_1 "
        "ON job_submissions_1.job_id = trials_1.job_id "
        "JOIN below ON below.trial_id = job_submissions_1.retry_of_trial_id) "
        "SELECT below.root_id, trials.trial_id, trials.job_id, "
        "job_submissions.purged_at IS NOT NULL AS purged, "
        "(trials.trial_id = below.root_id "
        "OR job_submissions.retry_of_trial_id = below.root_id) "
        "AND the_grades_rule AS counted "
        "FROM below JOIN trials ON trials.trial_id = below.trial_id "
        "LEFT OUTER JOIN job_submissions ON job_submissions.job_id = trials.job_id"
    )


async def test_a_regrade_brings_its_root_and_both_jobs_into_the_pass(
    monkeypatch,
) -> None:
    """The lineage is read from the root alone. A loop has no root, so it gets no rows,
    and stays in the scope only to lose the parts it had."""
    regrade, regrade_job, loop = uuid4(), uuid4(), uuid4()

    async def resolved(*_args: Any, check_source: bool) -> dict[UUID, Any]:
        """The regrade's root, and a loop."""
        assert check_source is False
        return {
            regrade: SimpleNamespace(
                trial=SimpleNamespace(trial_id=ROOT), cyclic=False
            ),
            loop: SimpleNamespace(trial=SimpleNamespace(trial_id=loop), cyclic=True),
        }

    monkeypatch.setattr(scores, "resolve_regrade_roots", resolved)
    rows = (_trial(ROOT, ROOT_JOB), _trial(regrade, regrade_job))
    session = Replies(touched=[regrade, loop], trials=list(rows))
    scope = await scores.seat_score_scope(session, {regrade_job})  # type: ignore[arg-type]
    (lineage,) = [
        values for sql, values in session.ran if sql.startswith("WITH RECURSIVE")
    ]
    assert [ROOT] in lineage.values()
    assert scope.roots == {ROOT, regrade, loop}
    assert scope.trials == rows
    assert scope.jobs == {ROOT_JOB, regrade_job}


async def test_a_purged_root_says_so_on_each_part_and_a_bad_report_scores_no_seat() -> (
    None
):
    """Zero closes a part by the purge flags stored on it, and a report that is not ok
    adds no score."""
    regrade = uuid4()
    root = _trial(ROOT, ROOT_JOB, purged=True, counted=True)
    scope = _scope(root, _trial(regrade, uuid4()))
    parts = await _stored(_graded(ROOT), scope)
    assert {name: part["root_purged"] for name, part in parts.items()} == {
        (ROOT, "activity"): True,
        (ROOT, "counted"): True,
        (regrade, "root_link"): True,
    }
    unread = await _stored(_graded(ROOT, status="unavailable"), scope)
    assert set(unread) == {(ROOT, "activity"), (regrade, "root_link")}


async def test_a_part_that_did_not_change_is_not_written_again() -> None:
    """A second pass over the same grade writes nothing, so no viewer is sent a row."""
    scope = _scope(_trial(ROOT, ROOT_JOB, counted=True))
    first = await _stored(_graded(ROOT), scope)
    assert len(first) == 2
    session = _graded(ROOT, stored=list(first.values()))
    assert await _stored(session, scope) == {}
    assert session.wrote("DELETE", "FROM trial_seat_score_parts") == []
