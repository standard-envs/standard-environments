"""The compute side of the score projection: `compute_family` rebuilds a family's rows
from its loaded trials, rewards and jobs, writing nothing."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
from score_projection_support import (
    ERRORED,
    NOON,
    SCORED,
    A,
    B,
    C,
    D,
    array_binds,
    family_row,
    reward_row,
)
from session_reads_support import Rows

from ge_api.db.tables import TrialMetricProjection
from ge_api.services import score_projection, trace_metrics
from ge_api.services.metric_registry import AGENT_FAILURE
from ge_api.services.reward_policy import PREFERRED_REWARD_DIMENSION
from ge_core.harbor.attempt_outcome import (
    ATTEMPT_FAILURE_KEY,
    ATTEMPT_OUTCOME_KEY,
    NO_ANSWER,
    REFUSAL,
    SCORE_REASON_KEY,
)
from ge_core.reward_map import DEFAULT_ROW, RewardMapRow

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
        "ttft_ms": source.ttft_ms,
    }
    return {
        "inputs": SimpleNamespace(value=seen, complete=True),
        "trace": SimpleNamespace(value=source.trace, complete=source.trace is not None),
    }


def _metering(
    monkeypatch: pytest.MonkeyPatch,
    counts: list[Any],
    cached: Sequence[Any] = (),
    ttft: dict[UUID, tuple[float, float]] | None = None,
) -> Any:
    """A session answering the job-count read with *counts* and streaming the *cached*
    projections; the registry, trace helpers and TTFT reader are stood in for."""

    async def stream(_statement: Any) -> AsyncIterator[Any]:
        """Yield each cached projection, as `stream_scalars` does."""
        for row in cached:
            yield row

    # Review finding (stubs echo their arguments) does not hold: the call wiring is
    # this file's contract, and swapping two revision inputs fails these tests.
    monkeypatch.setattr(score_projection, "extract_metrics", _extract)
    monkeypatch.setattr(
        score_projection, "trial_ttft", AsyncMock(return_value=ttft or {})
    )
    monkeypatch.setattr(
        score_projection, "revision_of", lambda *parts: ("revision", *parts)
    )
    monkeypatch.setattr(
        score_projection,
        "current_projection",
        lambda row, revision, *, allow_prior: (
            ("current", row.trial_id, revision) if allow_prior else None
        ),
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
    rewards = {A: [reward_row(), reward_row("side", None, ERRORED)]}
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
            "ttft_ms": None,
        },
        "complete": True,
    }
    assert values[(A, "trace")]["complete"] is False


async def test_a_trials_placed_gateway_calls_reach_the_registry(
    monkeypatch: pytest.MonkeyPatch,
):
    """The TTFT reader is asked for the trials' jobs, and each trial gets only its own
    projected percentiles; a trial with none gets none."""
    placed: dict[UUID, tuple[float, float]] = {A: (410.0, 980.0)}
    session = _metering(monkeypatch, [], ttft=placed)
    trials = [_trial(A, job_id=C), _trial(B, job_id=D)]
    values = await score_projection._metric_values(session, trials, {A: [], B: []})
    reader: Any = score_projection.trial_ttft
    reader.assert_awaited_once_with(session, {C, D})
    mine = values[(A, "inputs")]["value"]
    assert mine["ttft_ms"] == (410.0, 980.0)
    other = values[(B, "inputs")]["value"]
    assert other["ttft_ms"] is None


async def test_ttft_percentiles_are_stored_without_projecting_them_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The registry preserves the database's percentile values for a trial."""
    monkeypatch.setattr(
        score_projection, "trial_ttft", AsyncMock(return_value={A: (410.0, 980.0)})
    )

    async def no_traces(_statement: Any) -> AsyncIterator[object]:
        """Return an empty stream of trace projections."""
        row: object
        for row in ():
            yield row

    session: Any = SimpleNamespace(
        execute=AsyncMock(return_value=Rows([])),
        stream_scalars=AsyncMock(side_effect=no_traces),
    )
    values = await score_projection._metric_values(
        session, [_trial(A), _trial(B)], {A: [], B: []}
    )
    assert values[(A, "ttft_p50_ms")]["value"] == 410.0
    assert values[(A, "ttft_p90_ms")]["value"] == 980.0
    assert (B, "ttft_p50_ms") not in values and (B, "ttft_p90_ms") not in values


async def test_rescoring_keeps_compatible_trace_values_until_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pending upgrades keep counts and leave first-token times to the gateway."""
    monkeypatch.setattr(
        score_projection, "trial_ttft", AsyncMock(return_value={B: (410.0, 980.0)})
    )
    trials = [_trial(key, agent_name="codex") for key in (A, B, C, D)]
    old = trace_metrics.compact_trajectory(
        {"steps": [{"source": "agent", "tool_calls": [{"function_name": "exec"}]}]}
    )
    del old["skill_reads"]
    fresh = trace_metrics.compact_trajectory({"steps": []})

    async def stream(_statement: Any) -> AsyncIterator[TrialMetricProjection]:
        """Two waiting trials, one already refreshed, and one with changed evidence."""
        for trial in trials:
            yield TrialMetricProjection(
                trial_id=trial.trial_id,
                source_revision="old"
                if trial.trial_id == D
                else trace_metrics.revision_of("digest", "out", NOON, {"p": 1}),
                extractor_version=trace_metrics.EXTRACTOR_VERSION
                if trial.trial_id == C
                else 10,
                document=fresh if trial.trial_id == C else old,
            )

    session: Any = SimpleNamespace(
        execute=AsyncMock(return_value=Rows([])),
        stream_scalars=AsyncMock(side_effect=stream),
    )
    values = await score_projection._metric_values(
        session, trials, {t.trial_id: [] for t in trials}
    )
    for key in ("tool_calls", "turns"):
        assert {
            trial_id: (row["value"], row["complete"])
            for (trial_id, metric), row in values.items()
            if metric == key
        } == {A: (1, True), B: (1, True), C: (0, True)}
    assert (A, "ttft_p50_ms") not in values and (A, "ttft_p90_ms") not in values
    assert values[(B, "ttft_p50_ms")]["value"] == 410
    assert values[(B, "ttft_p90_ms")]["value"] == 980


async def test_missing_ttft_marks_one_scope_for_placed_trials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two placed trials of the same job coalesce, and unplaced evidence stays quiet."""
    candidates = Rows(
        [
            SimpleNamespace(trial_id=A, job_id=C, task_org="org", task_name="one"),
            SimpleNamespace(trial_id=B, job_id=C, task_org="org", task_name="one"),
            SimpleNamespace(trial_id=D, job_id=D, task_org="org", task_name="two"),
        ]
    )
    reader = AsyncMock(return_value={A: (250.0, 475.0), B: (500.0, 500.0)})
    monkeypatch.setattr(score_projection, "trial_ttft", reader)
    session = Mock(info={}, execute=AsyncMock(return_value=candidates))

    @asynccontextmanager
    async def transaction() -> AsyncIterator[None]:
        """Run the startup read and enqueue in the stub's transaction."""
        yield

    @asynccontextmanager
    async def sessions() -> AsyncIterator[Any]:
        """Supply the startup pass with its test session."""
        yield session

    session.begin.side_effect = transaction
    assert await score_projection.queue_missing_ttft(Mock(side_effect=sessions)) == 1
    reader.assert_awaited_once_with(session, {C, D})
    [row] = session.add_all.call_args.args[0]
    assert (row.task_org, row.task_name, row.job_id) == ("org", "one", C)
    assert row.queued_by_insert and row.drain_only


async def test_missing_ttft_leaves_its_families_for_the_start_up_family_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no drain starter, as in the score worker, the commit that queues several
    families projects none: 513 in one commit ran 112 minutes on 2026-12-17."""
    found = [
        SimpleNamespace(trial_id=A, job_id=C, task_org="org", task_name="one"),
        SimpleNamespace(trial_id=B, job_id=D, task_org="org", task_name="two"),
    ]
    placed = AsyncMock(return_value={A: (250.0, 475.0), B: (500.0, 500.0)})
    drain = AsyncMock()
    monkeypatch.setattr(score_projection, "trial_ttft", placed)
    monkeypatch.setattr(score_projection, "can_drain", lambda: False)
    monkeypatch.setattr(score_projection, "drain", drain)
    queued: Rows = Rows()

    def add_all(rows: Any) -> None:
        """Hold the pass's rows as the commit hook reads them back."""
        for number, row in enumerate(rows):
            queued.append(
                SimpleNamespace(
                    queue_id=number,
                    task_org=row.task_org,
                    task_name=row.task_name,
                    job_id=row.job_id,
                    queued_by_insert=row.queued_by_insert,
                    drain_only=row.drain_only,
                    in_commit=True,
                )
            )

    session = Mock(
        info={},
        flush=AsyncMock(),
        execute=AsyncMock(side_effect=[Rows(found), queued]),
        scalars=AsyncMock(return_value=[C, D]),
        add_all=add_all,
    )

    @asynccontextmanager
    async def transaction() -> AsyncIterator[None]:
        """Commit as the session does, through the projection's own hook."""
        yield
        await score_projection.project_pending(session)

    @asynccontextmanager
    async def sessions() -> AsyncIterator[Any]:
        """Supply the startup pass with its test session."""
        yield session

    session.begin.side_effect = transaction
    assert await score_projection.queue_missing_ttft(Mock(side_effect=sessions)) == 2
    assert [row.task_name for row in queued] == ["one", "two"]
    drain.assert_not_awaited()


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
    assert (A, B) in array_binds(session.stream_scalars.await_args.args[0])
    assert {(C, D), (D, C)} & array_binds(session.execute.await_args.args[0])


# --- compute_family -----------------------------------------------------------

TASK = UUID(int=9)


def _loaded(trial_id: UUID, **fields: Any) -> SimpleNamespace:
    """A loaded family trial: a scored first-attempt run of one task, `fields` set."""
    return family_row(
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
    return family_row(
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
        rewards=[reward_row(trial_id=A)],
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


def _failed(trial_id: UUID, phase: str, code: str, **fields: Any) -> SimpleNamespace:
    """A failed trial as ingest stores it: its phase and code on the payload, and the
    code as its job's reason."""
    return _loaded(
        trial_id,
        outcome_class="failed",
        failure_reason=code,
        harbor_payload={
            ATTEMPT_OUTCOME_KEY: "failed",
            ATTEMPT_FAILURE_KEY: {
                "phase": phase,
                "code": code,
                "message": None,
                "retryable": True,
            },
            "agent_execution": {"started_at": "2026-12-22T00:00:00Z"},
            "step_results": None,
        },
        **fields,
    )


async def test_only_an_agents_own_failure_stores_the_agent_failure_measure(
    monkeypatch: pytest.MonkeyPatch,
):
    """A grading failure, a failed regrade, an unbuilt image and a silent agent store no
    agent-failure row; the agent's own failure keeps its 1."""
    graded = _failed(A, "verifier", "verifier_not_scored")
    regrade = _failed(B, "agent", "agent_environment_error", retry_of_trial_id=A)
    image = _failed(C, "agent", "task_image_build_failed")
    own = _failed(D, "agent", "agent_environment_error")
    silent = _failed(UUID(int=5), "agent", "agent_environment_error", n_output_tokens=0)
    run = await _compute(monkeypatch, [graded, regrade, image, own, silent])
    classes = {t: o["failure_class"] for t, o in run.projection.outcomes.items()}
    assert classes == {
        A: "grader",
        B: "grader",
        C: "system",
        D: "agent",
        UUID(int=5): "system",
    }
    stored = {
        trial: row["value"]
        for (trial, key), row in run.projection.metric_values.items()
        if key == AGENT_FAILURE
    }
    assert stored == {D: 1.0}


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
        rewards=[reward_row(value=-1.0, trial_id=A)],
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
        rewards=[reward_row(value=-1.0, trial_id=A)],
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
        rewards=[reward_row(value=-1.0, trial_id=A)],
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
    assert (B, A) in array_binds(run.session.execute.await_args.args[0])


async def test_a_rewarded_trial_stores_its_grade_with_its_run_and_count(
    monkeypatch: pytest.MonkeyPatch,
):
    """A trial with a reward row stores a grade: its own run, job, score and status,
    counted when it ranked as eligible."""
    run = await _compute(
        monkeypatch,
        [
            _loaded(
                A,
                grader_task_digest="sha256:" + "a" * 64,
                rubric_revision="rubric-v2",
            ),
            _loaded(B),
        ],
        eligible={A: _ranked(A)},
        rewards=[reward_row(trial_id=A), reward_row(value=0.0, trial_id=B)],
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
            "grader_task_digest": "sha256:" + "a" * 64,
            "rubric_revision": "rubric-v2",
        },
        B: {
            "grade_trial_id": B,
            "run_trial_id": B,
            "grading_job_id": C,
            "reward": 0.0,
            "status": SCORED,
            "submitted_at": NOON,
            "counted": False,
            "grader_task_digest": None,
            "rubric_revision": None,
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
            "grader_task_digest": None,
            "rubric_revision": None,
        }
    }


async def test_a_scored_dimension_with_no_value_leaves_the_score_to_the_reward(
    monkeypatch: pytest.MonkeyPatch,
):
    """A scored row with no value is not a score, so the rule falls back to reward."""
    run = await _compute(
        monkeypatch,
        [_loaded(A)],
        rewards=[reward_row("accuracy", None, trial_id=A), reward_row(trial_id=A)],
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
        rewards=[reward_row(trial_id=A)],
    )
    assert run.projection.outcomes[A]["authoritative"] is False


async def test_an_errored_reward_makes_an_errored_grade_with_no_score(
    monkeypatch: pytest.MonkeyPatch,
):
    """A trial whose only reward errored stores an errored grade with no reward."""
    run = await _compute(
        monkeypatch,
        [_loaded(A)],
        rewards=[reward_row(value=None, status=ERRORED, trial_id=A)],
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
            reward_row(value=0.0, trial_id=A),
            reward_row(value=1.0, trial_id=B),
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
    own = [reward_row(trial_id=A), reward_row(dimension="side", trial_id=A)]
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


@pytest.mark.parametrize("agent", ["team-harness", "codex"])
@pytest.mark.parametrize("aggregate", [0.0, None])
async def test_team_family_aggregate_outranks_dataset_dimensions(
    monkeypatch, aggregate, agent
):
    """The leaderboard and display agree even when the mapped dimension scores one."""
    rewards = [reward_row("f2p", 1.0, trial_id=A)]
    if aggregate is not None:
        rewards.append(reward_row(value=aggregate, trial_id=A))
    run = await _compute(
        monkeypatch,
        [
            _loaded(
                A,
                agent_name=agent,
                harbor_payload={
                    "agent_info": {"name": agent, "version": "0.1.0"},
                    "agent_result": {
                        "metadata": {
                            "team": {
                                "seats": {
                                    "lead": {
                                        "cli": "claude",
                                        "model": "claude-haiku-5-5",
                                    }
                                }
                            }
                        }
                    },
                },
            )
        ],
        eligible={A: _ranked(A)},
        rewards=rewards,
        rule=RewardMapRow(score="f2p", passed="f2p"),
    )
    outcome = run.projection.outcomes[A]
    assert outcome["score_reward"] == outcome["display_reward"] == aggregate
    assert outcome["solved"] is (False if aggregate is not None else None)
    assert outcome["eligible"] is (aggregate is not None)
    assert run.projection.grades[A]["counted"] is (aggregate is not None)
