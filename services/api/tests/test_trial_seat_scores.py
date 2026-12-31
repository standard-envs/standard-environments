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


ROOT, ROOT_JOB = uuid4(), uuid4()


def _trial(trial: UUID, job: UUID, **state: bool) -> Any:
    """One trial of ROOT's scope, unpurged and uncounted unless *state* says so."""
    row = {"purged": False, "counted": False, **state}
    return SimpleNamespace(root_id=ROOT, trial_id=trial, job_id=job, **row)


def _scope(*trials: Any, markers: tuple[Any, ...] = ()) -> Any:
    """A pass's scope over ROOT alone."""
    jobs = frozenset(trial.job_id for trial in trials)
    return scores.SeatScoreScope(markers, frozenset({ROOT}), trials, jobs)


def _graded(*trials: UUID, stored: list[Any] | None = None) -> Replies:
    """A session where ROOT has one used seat and each of *trials* scored it 0.5."""
    return Replies(
        trial_team_members=[(ROOT, "lead", "used")],
        trial_seat_grade_reports=[(t, "ok", "lead", 0.5, False) for t in trials],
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


@pytest.mark.parametrize("column", ["root_job_id", "grade_job_id", "subject_job_id"])
async def test_a_write_to_any_job_a_part_names_rebuilds_the_root_it_is_under(
    column,
) -> None:
    """A regrade moved to another root, or a trial that left its job, is found under the
    old root by the part stored there alone."""
    session = Replies()
    await scores.seat_score_scope(session, {ROOT_JOB})  # type: ignore[arg-type]
    (touched,) = [sql for sql, _values in session.ran if " UNION " in sql]
    roots = touched.partition("SELECT trial_seat_score_parts.root_trial_id")
    assert f"WHERE trial_seat_score_parts.{column} = ANY" in roots[2]


async def test_a_part_that_did_not_change_is_not_written_again() -> None:
    """A second pass over the same grade writes nothing, so no viewer is sent a row."""
    scope = _scope(_trial(ROOT, ROOT_JOB, counted=True))
    first = await _stored(_graded(ROOT), scope)
    assert len(first) == 2
    session = _graded(ROOT, stored=list(first.values()))
    assert await _stored(session, scope) == {}
    assert session.wrote("DELETE", "FROM trial_seat_score_parts") == []
