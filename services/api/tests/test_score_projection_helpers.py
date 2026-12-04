"""The score projection's helpers under `compute_family`: lineage roots, grade status,
a job's best, the family scope, and the family read and load."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
import sqlalchemy as sa
from score_projection_support import (
    ERRORED,
    SCORED,
    A,
    B,
    C,
    D,
    bound_params,
    family_row,
    reward_row,
)
from session_reads_support import Rows
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import Trial
from ge_api.services import score_projection

#: A session the stubbed reads never touch.
_NO_SESSION: Any = object()


# --- _root --------------------------------------------------------------------


def test_a_regrade_chain_walks_to_the_run_it_regrades():
    """The root of a regrade of a regrade is the first run."""
    assert score_projection._root(C, {C: B, B: A, A: None}) == A


def test_a_trial_with_no_parent_is_its_own_root():
    """A missing key and a null parent both end the walk at the trial."""
    assert score_projection._root(A, {}) == A
    assert score_projection._root(A, {A: None}) == A


def test_a_parent_outside_the_family_ends_the_walk_there():
    """A parent with no row of its own is the root; the walk goes no further."""
    assert score_projection._root(B, {B: D}) == D


def test_a_self_parent_is_its_own_root():
    """A trial recorded as its own regrade stops at itself."""
    assert score_projection._root(A, {A: A}) == A


def test_a_cycle_stops_where_it_closes():
    """In a two-trial cycle the walk ends on the other trial, from either start."""
    assert score_projection._root(A, {A: B, B: A}) == B
    assert score_projection._root(B, {A: B, B: A}) == A


# --- _grade_status ------------------------------------------------------------


def test_any_errored_dimension_makes_the_grade_errored():
    """An errored side dimension wins over a scored primary."""
    rewards = [reward_row(), reward_row("side", None, ERRORED)]
    assert score_projection._grade_status(rewards) == "errored"


def test_a_grade_without_errors_takes_the_primary_dimension_status():
    """The primary dimension's status stands, whatever order the rows arrive in."""
    rewards = [reward_row("side", 0.5), reward_row()]
    assert score_projection._grade_status(rewards) == SCORED


def test_a_grade_without_a_primary_dimension_is_missing():
    """Side dimensions alone, or no reward rows at all, leave the grade missing."""
    assert score_projection._grade_status([reward_row("side", 0.5)]) == "missing"
    assert score_projection._grade_status([]) == "missing"


# --- _job_best ----------------------------------------------------------------


def _member(trial_id: UUID, *, authoritative: bool = True, counted: bool = True):
    """A loaded trial with the two flags `_job_best` reads."""
    return SimpleNamespace(
        trial_id=trial_id, authoritative=authoritative, counted=counted
    )


def _graded(
    reward: float | None, solved: bool | None = None
) -> dict[str, float | bool | None]:
    """The two outcome fields `_job_best` reads."""
    return {"display_reward": reward, "solved": solved}


def test_a_job_with_no_graded_trial_has_no_best():
    """Ungraded and non-authoritative trials leave the job with nothing to show."""
    members = [_member(A), _member(B, authoritative=False)]
    outcomes = {A: _graded(None), B: _graded(0.9, True)}
    assert score_projection._job_best(members, outcomes) == (None, None)
    assert score_projection._job_best([], {}) == (None, None)


def test_a_job_shows_the_best_reward_of_its_authoritative_trials():
    """The highest display reward leads; a non-authoritative grade is not read."""
    members = [_member(A), _member(B), _member(C, authoritative=False)]
    outcomes = {A: _graded(0.4), B: _graded(0.7), C: _graded(0.99)}
    assert score_projection._job_best(members, outcomes)[0] == 0.7


def test_counted_trials_lead_the_best_even_when_a_voided_one_scored_higher():
    """An uncounted sibling's higher grade never leads while a counted trial has one."""
    members = [_member(A, counted=False), _member(B)]
    outcomes = {A: _graded(0.9), B: _graded(0.4)}
    assert score_projection._job_best(members, outcomes)[0] == 0.4


def test_uncounted_trials_stand_in_when_no_counted_trial_is_graded():
    """With no counted grade the best of the uncounted ones shows."""
    members = [_member(A, counted=False), _member(B, counted=False), _member(C)]
    outcomes = {A: _graded(0.3), B: _graded(0.6), C: _graded(None)}
    assert score_projection._job_best(members, outcomes)[0] == 0.6


def test_a_job_is_solved_when_any_flagged_trial_is_solved():
    """Unknown flags are skipped; one solved trial solves the job."""
    members = [_member(A), _member(B), _member(C)]
    outcomes = {A: _graded(0.1, False), B: _graded(0.2, None), C: _graded(0.3, True)}
    assert score_projection._job_best(members, outcomes)[1] is True


def test_a_job_is_unsolved_when_every_known_flag_is_false():
    """Flags that are all False, beside an unknown one, leave the job unsolved."""
    members = [_member(A), _member(B)]
    outcomes = {A: _graded(0.1, False), B: _graded(0.2, None)}
    assert score_projection._job_best(members, outcomes)[1] is False


def test_a_job_with_only_unknown_flags_has_an_unknown_solved():
    """When no graded trial knows whether it solved, the job's flag is None."""
    outcomes = {A: _graded(0.1, None)}
    assert score_projection._job_best([_member(A)], outcomes) == (0.1, None)


# --- _family_scope ------------------------------------------------------------


def _scope_statements(jobs: list[UUID] | None) -> tuple[Any, Any]:
    """The scope's two restrictions applied to the same plain trial select."""
    scope = score_projection._family_scope("org", "name", jobs)
    plain = sa.select(Trial.trial_id)
    return scope.restrict_lineage(plain), scope.restrict_rounds(plain, C)


#: The trials of one family: the task join and its org and name conditions.
FAMILY_SQL = (
    "SELECT trials.trial_id FROM trials JOIN tasks AS family_task "
    "ON family_task.task_id = trials.task_id "
    "WHERE family_task.org = %(org_1)s AND family_task.name = %(name_1)s"
)
FAMILY_BINDS = {"org_1": "org", "name_1": "name"}


def _sql(statement: Any) -> str:
    """A statement's Postgres SQL on one line."""
    return " ".join(str(statement.compile(dialect=postgresql.dialect())).split())


def test_a_job_scoped_family_keeps_only_those_jobs_in_both_restrictions():
    """The lineage and the rounds each join the family's tasks, then the job column."""
    sql = f"{FAMILY_SQL} AND trials.job_id = ANY (%(param_1)s::UUID[])"
    for statement in _scope_statements([A, B]):
        assert _sql(statement) == sql
        assert bound_params(statement) == {**FAMILY_BINDS, "param_1": [A, B]}


def test_a_whole_family_scope_filters_only_the_org_and_name():
    """With no jobs the restrictions carry the family join and no job condition."""
    for statement in _scope_statements(None):
        assert _sql(statement) == FAMILY_SQL
        assert bound_params(statement) == FAMILY_BINDS


def test_the_family_scope_ranks_every_run_in_the_family_pool():
    """The scope's round pool is the literal `family`, so no run ranks in another."""
    # Review finding (pins the implementation's literal) does not hold: that literal
    # is the pool every run ranks in, and a `'other'` pool fails this assert.
    pool = score_projection._family_scope("org", "name", None).round_pool
    assert str(pool.compile(dialect=postgresql.dialect())) == "'family'"


# --- _read_family -------------------------------------------------------------


def _reading(rows: list[Any], setting: str = "on") -> Any:
    """A session holding the setting `current_setting` reads; each executed statement
    is kept in `log`, and the family read answers `rows`."""
    log: list[Any] = []

    async def run(statement: Any) -> Rows:
        """Keep the statement and answer the family read with its rows."""
        log.append(statement)
        return Rows(rows)

    return SimpleNamespace(
        scalar=AsyncMock(return_value=setting),
        execute=AsyncMock(side_effect=run),
        log=log,
    )


async def test_a_scoped_read_runs_the_statement_once_and_leaves_settings_alone():
    """A scoped family read keeps nested loops on: no setting is read or changed."""
    session = _reading([A, B])
    statement: Any = sa.select(Trial.trial_id)
    rows = await score_projection._read_family(session, statement, family_wide=False)
    assert rows == [A, B]
    assert session.log == [statement]
    session.scalar.assert_not_awaited()


async def test_a_family_wide_read_turns_nested_loops_off_around_the_read():
    """Nested loops go off for the read, then back to the value found before it."""
    session = _reading([A], setting="on")
    statement: Any = sa.select(Trial.trial_id)
    rows = await score_projection._read_family(session, statement, family_wide=True)
    assert rows == [A]
    off, read, restore = session.log
    assert read is statement
    assert {"enable_nestloop", "off", True} <= set(bound_params(off).values())
    assert {"enable_nestloop", "on", True} <= set(bound_params(restore).values())
    assert "off" not in bound_params(restore).values()
    assert "enable_nestloop" in bound_params(session.scalar.await_args.args[0]).values()


@pytest.mark.parametrize("setting", ["on", "off"])
async def test_a_family_wide_read_restores_whatever_value_it_found(setting: str):
    """The value found before the read is the one put back, not a fixed default."""
    # Review finding (the off case adds no coverage) does not hold: each case fails a
    # restore hard-coded to the other value, and together they pin the found one.
    session = _reading([A], setting=setting)
    statement: Any = sa.select(Trial.trial_id)
    await score_projection._read_family(session, statement, family_wide=True)
    restore = session.log[-1]
    assert {"enable_nestloop", setting, True} <= set(bound_params(restore).values())


# --- _load_family -------------------------------------------------------------


def _loading(monkeypatch: pytest.MonkeyPatch, rows: list[Any]) -> AsyncMock:
    """Stand `_read_family` in with *rows*, returning the mock to read its call."""
    read = AsyncMock(return_value=rows)
    monkeypatch.setattr(score_projection, "_read_family", read)
    return read


async def test_a_whole_family_load_reads_family_wide_and_a_scoped_load_does_not(
    monkeypatch: pytest.MonkeyPatch,
):
    """Only a load with no job scope turns nested loops off."""
    read = _loading(monkeypatch, [])
    await score_projection._load_family(_NO_SESSION, "o", "n", None)
    await score_projection._load_family(_NO_SESSION, "o", "n", [A])
    assert [call.kwargs["family_wide"] for call in read.await_args_list] == [
        True,
        False,
    ]


async def test_a_loaded_family_splits_its_trials_by_where_they_ranked(
    monkeypatch: pytest.MonkeyPatch,
):
    """A trial read from the graded set is eligible, from the ungraded set ungraded,
    and one in neither is only a trial."""
    graded = family_row(trial_id=A, job_id=C, job_eligible=True, from_ungraded=False)
    parked = family_row(trial_id=B, job_id=C, job_eligible=True, from_ungraded=True)
    loose = family_row(trial_id=D, job_id=C, job_eligible=True, from_ungraded=None)
    _loading(monkeypatch, [graded, parked, loose])
    eligible, ungraded, trials, _ = await score_projection._load_family(
        _NO_SESSION, "o", "n", None
    )
    assert eligible == {A: graded}
    assert ungraded == {B: parked}
    assert trials == [graded, parked, loose]


async def test_a_loaded_job_appears_once_with_its_first_row_eligibility(
    monkeypatch: pytest.MonkeyPatch,
):
    """Each job is listed once, from its first row; a null eligibility is False."""
    first = family_row(trial_id=A, job_id=C, job_eligible=True, from_ungraded=False)
    again = family_row(trial_id=B, job_id=C, job_eligible=False, from_ungraded=False)
    other = family_row(trial_id=D, job_id=D, job_eligible=None, from_ungraded=False)
    _loading(monkeypatch, [first, again, other])
    *_, jobs = await score_projection._load_family(_NO_SESSION, "o", "n", None)
    assert jobs == [
        score_projection._LoadedJob(C, True),
        score_projection._LoadedJob(D, False),
    ]


async def test_a_job_with_no_trial_is_loaded_without_a_trial(
    monkeypatch: pytest.MonkeyPatch,
):
    """A jobless row adds its job and no trial, ranked or not."""
    jobless = family_row(job_id=C, job_eligible=True)
    _loading(monkeypatch, [jobless])
    eligible, ungraded, trials, jobs = await score_projection._load_family(
        _NO_SESSION, "o", "n", None
    )
    assert (eligible, ungraded, trials) == ({}, {}, [])
    assert jobs == [score_projection._LoadedJob(C, True)]
