"""The compute side of the score projection: `compute_family` rebuilds a family's rows
from its loaded trials, rewards and jobs, writing nothing."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
import sqlalchemy as sa
from session_reads_support import Rows
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import Trial
from ge_api.services import score_projection
from ge_api.services.metric_registry import AGENT_FAILURE
from ge_api.services.reward_policy import PREFERRED_REWARD_DIMENSION
from ge_core.harbor.attempt_outcome import NO_ANSWER, REFUSAL, SCORE_REASON_KEY
from ge_core.models.trial import RewardStatus
from ge_core.reward_map import DEFAULT_ROW, RewardMapRow

#: Small ids a failing assert prints legibly.
A, B, C, D = (UUID(int=n) for n in (1, 2, 3, 4))
NOON = datetime(2026, 1, 1, 12, tzinfo=UTC)
SCORED, ERRORED = str(RewardStatus.SCORED), str(RewardStatus.ERRORED)
#: A session the stubbed reads never touch.
_NO_SESSION: Any = object()
#: The columns `_family_statement` selects, so a fixture row carries all of them.
# Review finding (import-time call fails collection) does not hold: a changed
# signature must stop this file, whose fixtures mirror that statement's columns.
COLUMNS = tuple(
    str(column.key)
    for column in score_projection._family_statement("o", "n", None).selected_columns
)


def _row(**fields: Any) -> SimpleNamespace:
    """A loaded family row with every selected column: `fields` set, the rest None."""
    assert set(fields) <= set(COLUMNS), set(fields) - set(COLUMNS)
    values: dict[str, Any] = dict.fromkeys(COLUMNS)
    return SimpleNamespace(**{**values, **fields})


def _params(statement: Any) -> dict[str, Any]:
    """The bound parameters a statement compiles to on Postgres."""
    return statement.compile(dialect=postgresql.dialect()).params


def _arrays(statement: Any) -> set[tuple[Any, ...]]:
    """The array binds a statement carries, as tuples, whatever they are named."""
    return {
        tuple(value) for value in _params(statement).values() if isinstance(value, list)
    }


def _reward(
    dimension: str = PREFERRED_REWARD_DIMENSION,
    value: float | None = 1.0,
    status: str = SCORED,
    trial_id: UUID | None = None,
) -> SimpleNamespace:
    """One `trial_rewards` row as the reward read selects it."""
    return SimpleNamespace(
        trial_id=trial_id, dimension=dimension, value=value, status=status
    )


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
    rewards = [_reward(), _reward("side", None, ERRORED)]
    assert score_projection._grade_status(rewards) == "errored"


def test_a_grade_without_errors_takes_the_primary_dimension_status():
    """The primary dimension's status stands, whatever order the rows arrive in."""
    rewards = [_reward("side", 0.5), _reward()]
    assert score_projection._grade_status(rewards) == SCORED


def test_a_grade_without_a_primary_dimension_is_missing():
    """Side dimensions alone, or no reward rows at all, leave the grade missing."""
    assert score_projection._grade_status([_reward("side", 0.5)]) == "missing"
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


def test_a_job_scoped_family_binds_those_jobs_in_both_restrictions():
    """A scope with jobs binds that array in the lineage and in the rounds."""
    for statement in _scope_statements([A, B]):
        assert (A, B) in _arrays(statement)


def test_a_whole_family_scope_binds_no_job_array():
    """With no jobs the restrictions carry no job array, only the org and name."""
    for statement in _scope_statements(None):
        assert _arrays(statement) == set()
        assert {"org", "name"} <= set(_params(statement).values())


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
    assert {"enable_nestloop", "off", True} <= set(_params(off).values())
    assert {"enable_nestloop", "on", True} <= set(_params(restore).values())
    assert "off" not in _params(restore).values()
    assert "enable_nestloop" in _params(session.scalar.await_args.args[0]).values()


@pytest.mark.parametrize("setting", ["on", "off"])
async def test_a_family_wide_read_restores_whatever_value_it_found(setting: str):
    """The value found before the read is the one put back, not a fixed default."""
    # Review finding (the off case adds no coverage) does not hold: each case fails a
    # restore hard-coded to the other value, and together they pin the found one.
    session = _reading([A], setting=setting)
    statement: Any = sa.select(Trial.trial_id)
    await score_projection._read_family(session, statement, family_wide=True)
    restore = session.log[-1]
    assert {"enable_nestloop", setting, True} <= set(_params(restore).values())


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
    graded = _row(trial_id=A, job_id=C, job_eligible=True, from_ungraded=False)
    parked = _row(trial_id=B, job_id=C, job_eligible=True, from_ungraded=True)
    loose = _row(trial_id=D, job_id=C, job_eligible=True, from_ungraded=None)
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
    first = _row(trial_id=A, job_id=C, job_eligible=True, from_ungraded=False)
    again = _row(trial_id=B, job_id=C, job_eligible=False, from_ungraded=False)
    other = _row(trial_id=D, job_id=D, job_eligible=None, from_ungraded=False)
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
    jobless = _row(job_id=C, job_eligible=True)
    _loading(monkeypatch, [jobless])
    eligible, ungraded, trials, jobs = await score_projection._load_family(
        _NO_SESSION, "o", "n", None
    )
    assert (eligible, ungraded, trials) == ({}, {}, [])
    assert jobs == [score_projection._LoadedJob(C, True)]


# --- _metric_values -----------------------------------------------------------


def _trial(trial_id: UUID, job_id: UUID = C, **fields: Any) -> SimpleNamespace:
    """A loaded trial with the columns the metric inputs read."""
    return SimpleNamespace(
        **{
            "trial_id": trial_id,
            "job_id": job_id,
            "agent_name": "agent",
            "n_input_tokens": 10,
            "n_cache_tokens": 2,
            "n_output_tokens": 5,
            "cost_usd": 0.5,
            "runtime_seconds": 3,
            "harbor_payload": {"p": 1},
            "artifacts_digest": "digest",
            "output_dir": "out",
            "finished_at": NOON,
            **fields,
        }
    )


def _extract(source: Any) -> dict[str, Any]:
    """Stand for the metric registry: one value that shows what the trial's inputs were,
    and one that shows whether it was handed a trace."""
    seen = {
        "agent_name": source.agent_name,
        "n_input_tokens": source.n_input_tokens,
        "n_cache_tokens": source.n_cache_tokens,
        "n_output_tokens": source.n_output_tokens,
        "cost_usd": source.cost_usd,
        "runtime_seconds": source.runtime_seconds,
        "harbor_payload": source.harbor_payload,
        "job_trial_count": source.job_trial_count,
        "rewards": [(r.dimension, r.value, r.status) for r in source.rewards],
    }
    return {
        "inputs": SimpleNamespace(value=seen, complete=True),
        "trace": SimpleNamespace(value=source.trace, complete=source.trace is not None),
    }


def _metering(
    monkeypatch: pytest.MonkeyPatch,
    counts: list[Any],
    cached: Sequence[Any] = (),
) -> Any:
    """A session answering the job-count read with *counts* and streaming the *cached*
    projections; the registry and trace helpers are stood in for."""

    async def stream(_statement: Any) -> AsyncIterator[Any]:
        """Yield each cached projection, as `stream_scalars` does."""
        for row in cached:
            yield row

    # Review finding (stubs echo their arguments) does not hold: the call wiring is
    # this file's contract, and swapping two revision inputs fails these tests.
    monkeypatch.setattr(score_projection, "extract_metrics", _extract)
    monkeypatch.setattr(
        score_projection, "revision_of", lambda *parts: ("revision", *parts)
    )
    monkeypatch.setattr(
        score_projection,
        "current_projection",
        lambda row, revision: ("current", row.trial_id, revision),
    )
    return SimpleNamespace(
        execute=AsyncMock(return_value=Rows(counts)),
        stream_scalars=AsyncMock(side_effect=stream),
    )


async def test_a_trial_without_a_cached_trace_is_measured_from_its_own_facts(
    monkeypatch: pytest.MonkeyPatch,
):
    """The registry gets the trial's tokens, cost, payload, rewards and its job's trial
    count, and no trace; its value is stored under the trial and metric key."""
    session = _metering(monkeypatch, [SimpleNamespace(job_id=C, n=4)])
    rewards = {A: [_reward(), _reward("side", None, ERRORED)]}
    values = await score_projection._metric_values(session, [_trial(A)], rewards)
    assert set(values) == {(A, "inputs"), (A, "trace")}
    assert values[(A, "inputs")] == {
        "trial_id": A,
        "metric_key": "inputs",
        "value": {
            "agent_name": "agent",
            "n_input_tokens": 10,
            "n_cache_tokens": 2,
            "n_output_tokens": 5,
            "cost_usd": 0.5,
            "runtime_seconds": 3.0,
            "harbor_payload": {"p": 1},
            "job_trial_count": 4,
            "rewards": [
                (PREFERRED_REWARD_DIMENSION, 1.0, SCORED),
                ("side", None, ERRORED),
            ],
        },
        "complete": True,
    }
    assert values[(A, "trace")]["complete"] is False


async def test_a_job_with_no_count_row_counts_one_trial(
    monkeypatch: pytest.MonkeyPatch,
):
    """A job the count read does not return is measured as a job of one trial."""
    session = _metering(monkeypatch, [])
    values = await score_projection._metric_values(session, [_trial(A)], {A: []})
    assert values[(A, "inputs")]["value"]["job_trial_count"] == 1


@pytest.mark.parametrize("seconds", [-1, None])
async def test_a_negative_or_missing_runtime_is_measured_as_unknown(
    monkeypatch: pytest.MonkeyPatch, seconds: int | None
):
    """Only a runtime of zero or more reaches the registry, as a float."""
    session = _metering(monkeypatch, [])
    trial = _trial(A, runtime_seconds=seconds)
    values = await score_projection._metric_values(session, [trial], {A: []})
    assert values[(A, "inputs")]["value"]["runtime_seconds"] is None


async def test_a_zero_runtime_is_measured_as_zero_seconds(
    monkeypatch: pytest.MonkeyPatch,
):
    """Zero is a runtime; it is not read as unknown."""
    session = _metering(monkeypatch, [])
    trial = _trial(A, runtime_seconds=0)
    values = await score_projection._metric_values(session, [trial], {A: []})
    assert values[(A, "inputs")]["value"]["runtime_seconds"] == 0.0


async def test_a_cached_trace_is_measured_once_and_the_rest_without_one(
    monkeypatch: pytest.MonkeyPatch,
):
    """A trial with a cached projection is measured with its current trace, and the
    uncached pass does not measure it again over that."""
    cached = SimpleNamespace(trial_id=A)
    session = _metering(monkeypatch, [], [cached])
    trials = [_trial(A), _trial(B)]
    values = await score_projection._metric_values(session, trials, {A: [], B: []})
    revision = ("revision", "digest", "out", NOON, {"p": 1})
    assert values[(A, "trace")] == {
        "trial_id": A,
        "metric_key": "trace",
        "value": ("current", A, revision),
        "complete": True,
    }
    assert values[(B, "trace")]["value"] is None


async def test_a_cached_trace_is_read_against_its_own_trials_revision(
    monkeypatch: pytest.MonkeyPatch,
):
    """A cached projection is read at the revision of its own trial, not the first's."""
    session = _metering(monkeypatch, [], [SimpleNamespace(trial_id=B)])
    trials = [_trial(A, artifacts_digest="da"), _trial(B, artifacts_digest="db")]
    values = await score_projection._metric_values(session, trials, {A: [], B: []})
    revision = ("revision", "db", "out", NOON, {"p": 1})
    assert values[(B, "trace")]["value"] == ("current", B, revision)


async def test_the_metric_reads_ask_for_the_trials_and_jobs_given(
    monkeypatch: pytest.MonkeyPatch,
):
    """The trace stream binds the trial ids and the count read binds the job ids."""
    session = _metering(monkeypatch, [])
    trials = [_trial(A, job_id=C), _trial(B, job_id=D)]
    await score_projection._metric_values(session, trials, {A: [], B: []})
    assert (A, B) in _arrays(session.stream_scalars.await_args.args[0])
    assert {(C, D), (D, C)} & _arrays(session.execute.await_args.args[0])


# --- compute_family -----------------------------------------------------------

TASK = UUID(int=9)


def _loaded(trial_id: UUID, **fields: Any) -> SimpleNamespace:
    """A loaded family trial: a scored first-attempt run of one task, `fields` set."""
    return _row(
        **{
            "trial_id": trial_id,
            "job_id": C,
            "task_id": TASK,
            "task_digest": "task-digest",
            "task_version": 3,
            "evaluation_config_digest": "config-digest",
            "outcome_class": "scored",
            "authoritative": True,
            "counted": True,
            "cost_usd": 0.25,
            "runtime_seconds": 12.0,
            "n_output_tokens": 5,
            "finished_at": NOON,
            "submitted_at": NOON,
            "submitted_by": "submitter",
            **fields,
        }
    )


def _ranked(trial_id: UUID, **fields: Any) -> SimpleNamespace:
    """The round facts a trial ranked with: a non-imported run, `fields` set."""
    return _row(
        **{
            "trial_id": trial_id,
            "root_trial_id": trial_id,
            "contributor_user_id": "contributor",
            "order_started_at": NOON,
            "root_agent_job_id": D,
            "root_finished_at": NOON,
            "is_imported": False,
            "attempt_count": 1,
            "retained_metrics": None,
            **fields,
        }
    )


async def _compute(
    monkeypatch: pytest.MonkeyPatch,
    trials: Sequence[Any],
    *,
    eligible: dict[UUID, Any] | None = None,
    ungraded: dict[UUID, Any] | None = None,
    jobs: Sequence[Any] = (),
    rewards: Sequence[Any] = (),
    rule: RewardMapRow = DEFAULT_ROW,
    usage: dict[UUID, Any] | None = None,
    measured: dict[Any, Any] | None = None,
) -> SimpleNamespace:
    """Run `compute_family` over a loaded family, its two reads and its reward rule
    stood in for, returning the projection and the stand-ins."""
    loaded = (eligible or {}, ungraded or {}, list(trials), list(jobs))
    monkeypatch.setattr(
        score_projection, "_load_family", AsyncMock(return_value=loaded)
    )
    metrics = AsyncMock(return_value=measured or {})
    monkeypatch.setattr(score_projection, "_metric_values", metrics)
    rules = AsyncMock(side_effect=lambda _session, ids: {i: rule for i in ids})
    monkeypatch.setattr(score_projection, "reward_rows", rules)
    spent = AsyncMock(return_value=usage or {})
    monkeypatch.setattr(score_projection, "usage_by_root", spent)
    session: Any = SimpleNamespace(execute=AsyncMock(return_value=Rows(rewards)))
    projection = await score_projection.compute_family(session, "org", "name")
    return SimpleNamespace(
        projection=projection,
        session=session,
        metrics=metrics,
        rules=rules,
        usage=spent,
    )


async def test_a_family_with_no_trials_computes_nothing_and_reads_no_rewards(
    monkeypatch: pytest.MonkeyPatch,
):
    """With no trial there is no reward read and no row of any kind."""
    run = await _compute(monkeypatch, [])
    run.session.execute.assert_not_awaited()
    projection = run.projection
    assert (projection.outcomes, projection.grades) == ({}, {})
    assert (projection.jobs, projection.metric_values) == ({}, {})


async def test_a_scored_eligible_trial_projects_its_ids_flags_score_and_run_facts(
    monkeypatch: pytest.MonkeyPatch,
):
    """An eligible scored trial's outcome carries its own ids, its ranked root and
    contributor, the score its reward projects to, and the retained metrics."""
    retained = {"total_trajectories": 7, "pricing_basis": "list"}
    trial = _loaded(A, harbor_payload=None)
    ranked = _ranked(A, root_trial_id=B, is_imported=True, attempt_count=2)
    ranked.retained_metrics = retained
    run = await _compute(
        monkeypatch,
        [trial],
        eligible={A: ranked},
        rewards=[_reward(trial_id=A)],
    )
    outcome = run.projection.outcomes[A]
    keys = [
        "total_trajectories",
        "observed_trajectories",
        "estimated_trajectories",
        "estimated_cost_usd",
        "known_prompt_tokens",
        "prompt_tokens_covered_trajectories",
        "known_cached_tokens",
        "cached_tokens_covered_trajectories",
        "known_completion_tokens",
        "completion_tokens_covered_trajectories",
        "known_cost_usd",
        "cost_usd_covered_trajectories",
        "pricing_basis",
        "recorded_cost_scope",
        "missing_trajectory_inventory",
    ]
    expected = {f"retained_{key}": retained.get(key) for key in keys}
    assert {k: v for k, v in outcome.items() if k.startswith("retained_")} == expected
    assert outcome["retained_total_trajectories"] == 7
    assert outcome["retained_pricing_basis"] == "list"
    assert outcome["retained_known_cost_usd"] is None
    assert {k: v for k, v in outcome.items() if not k.startswith("retained_")} == {
        "trial_id": A,
        "job_id": C,
        "task_id": TASK,
        "task_org": "org",
        "task_name": "name",
        "task_version": 3,
        "task_digest": "task-digest",
        "root_trial_id": B,
        "authoritative": True,
        "eligible": True,
        "ungraded": False,
        "outcome_class": "scored",
        "failure_class": None,
        "no_answer": False,
        "refusal": False,
        "score_reward": 1.0,
        "solved": True,
        "display_reward": 1.0,
        "evaluation_config_digest": "config-digest",
        "contributor_user_id": "contributor",
        "order_started_at": NOON,
        "root_agent_job_id": D,
        "root_finished_at": NOON,
        "finished_at": NOON,
        "cost_usd": 0.25,
        "runtime_seconds": 12.0,
        "is_imported": True,
        "attempt_count": 2,
        "usage": None,
    }


async def test_a_trial_in_neither_ranked_set_takes_its_root_from_its_regrade_chain(
    monkeypatch: pytest.MonkeyPatch,
):
    """A trial that ranked nowhere has the root its parents lead to, its submitter as
    contributor, and no round facts."""
    child = _loaded(A, retry_of_trial_id=B)
    parent = _loaded(B)
    run = await _compute(monkeypatch, [child, parent])
    outcome = run.projection.outcomes[A]
    assert outcome["root_trial_id"] == B
    assert outcome["contributor_user_id"] == "submitter"
    assert (outcome["eligible"], outcome["ungraded"]) == (False, False)
    assert {
        outcome[key]
        for key in (
            "order_started_at",
            "root_agent_job_id",
            "root_finished_at",
            "is_imported",
            "attempt_count",
        )
    } == {None}
    assert {v for k, v in outcome.items() if k.startswith("retained_")} == {None}


@pytest.mark.parametrize(
    ("payload", "flags"),
    [
        ({SCORE_REASON_KEY: NO_ANSWER}, (True, False)),
        ({SCORE_REASON_KEY: REFUSAL}, (False, True)),
        ({SCORE_REASON_KEY: "other"}, (False, False)),
        (None, (False, False)),
    ],
)
async def test_a_trial_payload_reason_sets_its_no_answer_and_refusal_flags(
    monkeypatch: pytest.MonkeyPatch, payload: Any, flags: tuple[bool, bool]
):
    """The no-answer and refusal flags follow the payload's score reason."""
    run = await _compute(monkeypatch, [_loaded(A, harbor_payload=payload)])
    outcome = run.projection.outcomes[A]
    assert (outcome["no_answer"], outcome["refusal"]) == flags


async def test_a_failed_trial_has_the_failure_class_its_job_reason_gives(
    monkeypatch: pytest.MonkeyPatch,
):
    """Only a failed trial has a failure class; no reason is the agent's, a platform
    reason the system's."""
    failed = _loaded(A, outcome_class="failed", failure_reason=None)
    platform = _loaded(C, outcome_class="failed", failure_reason="runner_image_stale")
    run = await _compute(monkeypatch, [failed, _loaded(B), platform])
    classes = {t: o["failure_class"] for t, o in run.projection.outcomes.items()}
    assert classes == {A: "agent", B: None, C: "system"}


async def test_an_unscored_sentinel_without_agent_output_moves_to_ungraded(
    monkeypatch: pytest.MonkeyPatch,
):
    """A sentinel grade on a trial whose agent wrote nothing leaves it unscored, parked
    as ungraded instead of counted."""
    trial = _loaded(A, n_output_tokens=0, harbor_payload=None)
    run = await _compute(
        monkeypatch,
        [trial],
        eligible={A: _ranked(A, root_trial_id=B)},
        rewards=[_reward(value=-1.0, trial_id=A)],
        rule=RewardMapRow(sentinel=-1.0),
    )
    assert run.usage.await_args.args[1] == set()
    outcome = run.projection.outcomes[A]
    assert (outcome["eligible"], outcome["ungraded"]) == (False, True)
    assert (outcome["score_reward"], outcome["solved"]) == (None, None)
    assert outcome["display_reward"] is None
    assert outcome["root_trial_id"] == B
    assert run.projection.grades[A]["counted"] is False


async def test_an_unscored_sentinel_on_a_trial_that_never_ranked_is_not_ungraded(
    monkeypatch: pytest.MonkeyPatch,
):
    """A sentinel with no output on a trial in neither ranked set invents no ranked
    row: it is not ungraded, and its root comes from the regrade chain."""
    trial = _loaded(A, n_output_tokens=0, harbor_payload=None, retry_of_trial_id=B)
    run = await _compute(
        monkeypatch,
        [trial],
        rewards=[_reward(value=-1.0, trial_id=A)],
        rule=RewardMapRow(sentinel=-1.0),
    )
    outcome = run.projection.outcomes[A]
    assert (outcome["eligible"], outcome["ungraded"]) == (False, False)
    assert (outcome["score_reward"], outcome["root_trial_id"]) == (None, B)


@pytest.mark.parametrize(
    "payload",
    [{"agent_result": {"n_output_tokens": 3}}, None],
    ids=["payload", "tokens"],
)
async def test_a_sentinel_after_agent_output_scores_zero_and_stays_counted(
    monkeypatch: pytest.MonkeyPatch, payload: Any
):
    """The sentinel after agent output is a zero that stays counted, whether the output
    shows in the payload or in the trial's tokens."""
    tokens = 0 if payload else 5
    trial = _loaded(A, n_output_tokens=tokens, harbor_payload=payload)
    run = await _compute(
        monkeypatch,
        [trial],
        eligible={A: _ranked(A)},
        rewards=[_reward(value=-1.0, trial_id=A)],
        rule=RewardMapRow(sentinel=-1.0),
    )
    outcome = run.projection.outcomes[A]
    assert (outcome["eligible"], outcome["ungraded"]) == (True, False)
    assert (outcome["score_reward"], outcome["solved"]) == (0.0, False)
    assert outcome["display_reward"] == 0.0


async def test_the_reward_rule_read_and_reward_read_ask_for_the_family_trials(
    monkeypatch: pytest.MonkeyPatch,
):
    """The rule read gets the family's task ids and the reward read its trial ids, in
    the order the trials loaded."""
    other = UUID(int=10)
    trials = [_loaded(B), _loaded(A, task_id=other)]
    run = await _compute(monkeypatch, trials)
    assert run.rules.await_args.args[1] == {TASK, other}
    assert (B, A) in _arrays(run.session.execute.await_args.args[0])


async def test_a_rewarded_trial_stores_its_grade_with_its_run_and_count(
    monkeypatch: pytest.MonkeyPatch,
):
    """A trial with a reward row stores a grade: its own run, job, score and status,
    counted when it ranked as eligible."""
    run = await _compute(
        monkeypatch,
        [_loaded(A), _loaded(B)],
        eligible={A: _ranked(A)},
        rewards=[_reward(trial_id=A), _reward(value=0.0, trial_id=B)],
    )
    assert run.projection.grades == {
        A: {
            "grade_trial_id": A,
            "run_trial_id": A,
            "grading_job_id": C,
            "reward": 1.0,
            "status": SCORED,
            "submitted_at": NOON,
            "counted": True,
        },
        B: {
            "grade_trial_id": B,
            "run_trial_id": B,
            "grading_job_id": C,
            "reward": 0.0,
            "status": SCORED,
            "submitted_at": NOON,
            "counted": False,
        },
    }


async def test_a_regrade_without_a_reward_is_stored_as_a_missing_grade_of_its_run(
    monkeypatch: pytest.MonkeyPatch,
):
    """A regrade's trial is a grade even with no reward row: missing, its parent's run,
    and not counted; an ordinary trial with no reward has no grade."""
    regrade = _loaded(A, retry_of_trial_id=B, job_id=D)
    run = await _compute(monkeypatch, [regrade, _loaded(B), _loaded(UUID(int=5))])
    assert run.projection.grades == {
        A: {
            "grade_trial_id": A,
            "run_trial_id": B,
            "grading_job_id": D,
            "reward": None,
            "status": "missing",
            "submitted_at": NOON,
            "counted": False,
        }
    }


async def test_a_scored_dimension_with_no_value_leaves_the_score_to_the_reward(
    monkeypatch: pytest.MonkeyPatch,
):
    """A scored row with no value is not a score, so the rule falls back to reward."""
    run = await _compute(
        monkeypatch,
        [_loaded(A)],
        rewards=[_reward("accuracy", None, trial_id=A), _reward(trial_id=A)],
        rule=RewardMapRow(score="accuracy"),
    )
    assert run.projection.outcomes[A]["score_reward"] == 1.0


async def test_a_non_authoritative_trial_keeps_that_flag_on_its_outcome(
    monkeypatch: pytest.MonkeyPatch,
):
    """The outcome carries the trial's authoritative flag as loaded, false included."""
    run = await _compute(
        monkeypatch,
        [_loaded(A, authoritative=False)],
        rewards=[_reward(trial_id=A)],
    )
    assert run.projection.outcomes[A]["authoritative"] is False


async def test_an_errored_reward_makes_an_errored_grade_with_no_score(
    monkeypatch: pytest.MonkeyPatch,
):
    """A trial whose only reward errored stores an errored grade with no reward."""
    run = await _compute(
        monkeypatch,
        [_loaded(A)],
        rewards=[_reward(value=None, status=ERRORED, trial_id=A)],
    )
    grade = run.projection.grades[A]
    assert (grade["reward"], grade["status"]) == (None, "errored")


async def test_usage_is_read_for_each_eligible_root_and_kept_on_that_roots_outcome(
    monkeypatch: pytest.MonkeyPatch,
):
    """Usage is asked for the ranked roots of the eligible trials, and a trial carries
    the usage read for its own id, so only a root has any."""
    receipts = {
        "source_input_tokens": 100,
        "usage_receipts": [
            {
                "receipt_trial_id": str(A),
                "retained_metrics": None,
                "source_input_tokens": 100,
                "source_output_tokens": 10,
                "source_cached_input_tokens": 0,
                "source_cost_usd": 0.1,
            }
        ],
    }
    run = await _compute(
        monkeypatch,
        [_loaded(A), _loaded(B)],
        eligible={A: _ranked(A), B: _ranked(B, root_trial_id=A)},
        usage={A: receipts},
    )
    assert run.usage.await_args.args[1] == {A}
    outcomes = run.projection.outcomes
    assert (outcomes[A]["usage"], outcomes[B]["usage"]) == (receipts, None)


async def test_a_jobs_row_counts_its_trials_and_their_grades_and_shows_its_best(
    monkeypatch: pytest.MonkeyPatch,
):
    """A job row carries its trial and graded counts and its best reward and solved
    flag; a job with no trial carries zeros and no best."""
    trials = [_loaded(A), _loaded(B), _loaded(UUID(int=5), job_id=D)]
    jobs = [
        score_projection._LoadedJob(C, True),
        score_projection._LoadedJob(D, False),
        score_projection._LoadedJob(UUID(int=6), False),
    ]
    run = await _compute(
        monkeypatch,
        trials,
        jobs=jobs,
        rewards=[
            _reward(value=0.0, trial_id=A),
            _reward(value=1.0, trial_id=B),
        ],
    )

    def job(job_id: UUID, **fields: Any) -> dict[str, Any]:
        """One expected job row."""
        return {"job_id": job_id, "task_org": "org", "task_name": "name", **fields}

    assert run.projection.jobs == {
        C: job(
            C,
            eligible=True,
            best_display_reward=1.0,
            solved=True,
            trial_count=2,
            graded_count=2,
        ),
        D: job(
            D,
            eligible=False,
            best_display_reward=None,
            solved=None,
            trial_count=1,
            graded_count=0,
        ),
        UUID(int=6): job(
            UUID(int=6),
            eligible=False,
            best_display_reward=None,
            solved=None,
            trial_count=0,
            graded_count=0,
        ),
    }


async def test_metrics_are_read_by_trial_rewards_and_merged_with_the_board_inputs(
    monkeypatch: pytest.MonkeyPatch,
):
    """The metric read gets each trial's own reward rows, and its values are kept
    beside the agent-failure rows the outcomes add."""
    scored, failed = _loaded(A), _loaded(B, outcome_class="failed", failure_reason=None)
    own = [_reward(trial_id=A), _reward(dimension="side", trial_id=A)]
    run = await _compute(
        monkeypatch,
        [scored, failed],
        rewards=own,
        measured={(A, "cost"): {"value": 1.0, "complete": True}},
    )
    metrics = run.metrics.await_args.args
    assert (metrics[1], metrics[2]) == ([scored, failed], {A: own, B: []})
    values = run.projection.metric_values
    assert set(values) == {(A, "cost"), (A, AGENT_FAILURE), (B, AGENT_FAILURE)}
    assert (
        values[(A, AGENT_FAILURE)]["value"],
        values[(B, AGENT_FAILURE)]["value"],
    ) == (
        0.0,
        1.0,
    )
