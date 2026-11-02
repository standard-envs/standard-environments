"""Leaderboard usage follows balanced scored evidence and preserves unknowns."""

from datetime import timedelta

import pytest
import sqlalchemy as sa
from leaderboard_groups_support import comparison_document
from test_custom_benchmark_leaderboard import _launch, _read
from test_custom_benchmark_rounds_api import (
    FINISHED,
    _benchmark,
    _replaced_slot,
    _trial,
)
from test_leaderboard_groups import _preview, _settings

from ge_api.db.tables import JobSubmission, RunGroupAttemptExecution, Trial
from ge_api.services.leaderboard_usage import agent_seconds, aggregate_usage
from ge_core.harbor.attempt_outcome import AGENT_ENVIRONMENT_ERROR, ATTEMPT_FAILURE_KEY
from ge_core.harbor.trajectory_metrics import (
    RETAINED_METRICS_KEY,
    summarize_trajectories,
)


def _window(seconds):
    """Produce the persisted Harbor phase timestamp shape."""
    return {
        "started_at": FINISHED.isoformat(),
        "finished_at": (FINISHED + timedelta(seconds=seconds)).isoformat(),
    }


@pytest.mark.parametrize("saved", [False, True])
async def test_usage_only_included_scored_attempts(client, session, users, saved):
    """Unbalanced, ungraded and foreign configuration attempts add no usage."""
    benchmark, tasks = await _benchmark(session, 2)
    group = await _launch(session, benchmark, tasks, tasks)
    for index, task in enumerate(tasks):
        _, trial = await _trial(
            session,
            group,
            task,
            cost=index + 1,
            tokens=(100, 80, 10),
            seconds=60 + index * 60,
        )
        trial.harbor_payload = {
            **trial.harbor_payload,
            "agent_execution": None,
            "step_results": [
                {"agent_execution": _window(10)},
                {"agent_execution": _window(20)},
            ],
        }
    extra = await _launch(session, benchmark, tasks, tasks)
    await _trial(
        session,
        extra,
        tasks[0],
        cost=1000,
        tokens=(100000, 0, 10000),
        finished_at=FINISHED + timedelta(days=1),
    )
    await _trial(session, extra, tasks[1], reward=None, cost=2000)
    await session.flush()
    if saved:
        settings = await _settings(client, benchmark)
        page = await _preview(
            client,
            benchmark,
            comparison_document(settings, harness_versions={"codex": ["1.0.0"]}),
        )
    else:
        page = (await _read(client, benchmark)).json()
    row = page["items"][0]
    usage = row["usage"]
    assert usage["scored_attempts"] == 2
    assert usage["input_tokens"] == 200
    assert usage["output_tokens"] == 20
    assert usage["cached_input_tokens"] == 160
    assert usage["total_tokens"] == 220
    assert usage["cost_usd"] == 3
    assert usage["cost_complete_attempts"] == 2
    assert usage["average_agent_seconds"] == 30
    assert usage["total_completion_seconds"] == 180
    assert usage["average_completion_seconds"] == 90
    assert sorted(
        e["completion_seconds"] for e in row["evidence"] if e["included"]
    ) == [60, 120]
    assert usage["agent_duration_covered_attempts"] == 2
    assert row["next_round_covered_tasks"] == 1


def test_partial_estimates_unknowns_and_recorded_zero():
    """Keep known subtotals, retry sums, estimate provenance and missing coverage."""
    summary = summarize_trajectories(
        [{}, {}],
        [
            {
                "total_prompt_tokens": 100,
                "total_completion_tokens": 10,
                "total_cached_tokens": 80,
                "total_cost_usd": 1,
            },
            {},
        ],
    )
    summary.update(estimated_cost_usd=2.5, estimated_trajectories=1)
    usage = aggregate_usage(
        [
            {
                "retained_metrics": summary,
                "source_cost_usd": 1,
                "source_agent_execution": _window(0),
            },
            {"source_input_tokens": 0, "source_output_tokens": 0, "source_cost_usd": 0},
            {},
        ]
    )
    assert usage.scored_attempts == 3
    assert usage.total_tokens == 110
    assert usage.total_tokens_covered_attempts == 1
    assert usage.cost_usd == 2.5
    assert usage.cost_is_estimated
    assert usage.cost_covered_attempts == 2
    assert usage.cost_complete_attempts == 1
    assert usage.average_agent_seconds == 0
    assert usage.agent_duration_covered_attempts == 1
    assert usage.retained_metrics.missing_trajectory_inventory
    assert aggregate_usage([{}]).cost_usd is None
    assert aggregate_usage([]).average_completion_seconds is None


def test_complete_retained_lineage_cost_beats_single_root_cost():
    """Retry receipts are counted once instead of reverting to the final root cost."""
    summary = summarize_trajectories(
        [{}],
        [
            {
                "total_prompt_tokens": 300,
                "total_completion_tokens": 30,
                "total_cost_usd": 3,
            }
        ],
    )
    usage = aggregate_usage(
        [
            {
                "retained_metrics": summary,
                "source_cost_usd": 1,
                "source_input_tokens": 100,
            }
        ]
    )
    assert usage.cost_usd == 3
    assert usage.input_tokens == 300
    assert usage.cost_complete_attempts == 1


@pytest.mark.parametrize(
    "steps,count", [([_window(10), None], 2), ([_window(10)], 2), ([_window(-1)], 1)]
)
def test_incomplete_or_invalid_multistep_duration_is_unknown(steps, count):
    """A missing phase cannot shorten a supposedly complete attempt duration."""
    assert (
        agent_seconds({"source_step_executions": steps, "source_step_count": count})
        is None
    )


async def test_retained_metrics_project_with_trajectory_coverage(
    client, session, users
):
    """A retained partial trajectory contributes a subtotal rather than fake zeros."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    _, trial = await _trial(session, group, tasks[0])
    summary = summarize_trajectories(
        [{}, {}], [{"total_prompt_tokens": 100, "total_completion_tokens": 10}, {}]
    )
    summary.update(
        estimated_cost_usd=0.5,
        estimated_trajectories=1,
        pricing_basis="Frozen catalog token rates",
    )
    trial.harbor_payload = {**trial.harbor_payload, RETAINED_METRICS_KEY: summary}
    await session.flush()
    usage = (await _read(client, benchmark)).json()["items"][0]["usage"]
    assert usage["total_tokens"] == 110
    assert usage["total_tokens_covered_attempts"] == 0
    assert usage["cost_usd"] == 0.5
    assert usage["cost_is_estimated"]
    assert usage["cost_complete_attempts"] == 0
    assert usage["retained_metrics"]["total_trajectories"] == 2


@pytest.mark.parametrize("retained", [False, True])
async def test_retry_usage_sums_agent_receipts_and_regrade_preserves_original_timing(
    client, session, users, retained
):
    """Agent retries add spend once; later grading adds no usage or agent time."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    failed, first = await _trial(
        session, group, tasks[0], reward=None, failed=True, tokens=(100, 80, 10), cost=1
    )
    source, replacement = await _trial(
        session,
        group,
        tasks[0],
        reward=0.5,
        tokens=(200, 160, 20),
        cost=2,
        seconds=120,
        retry_of=failed,
        member=False,
    )
    replacement.harbor_payload = {
        **replacement.harbor_payload,
        "agent_execution": _window(90),
    }
    if retained:
        for trial, count, cost in ((first, 100, 1), (replacement, 200, 2)):
            trial.harbor_payload = {
                **trial.harbor_payload,
                RETAINED_METRICS_KEY: summarize_trajectories(
                    [{}],
                    [
                        {
                            "total_prompt_tokens": count,
                            "total_completion_tokens": count // 10,
                            "total_cached_tokens": count * 8 // 10,
                            "total_cost_usd": cost,
                        }
                    ],
                ),
            }
    regrade, final = await _trial(
        session,
        group,
        tasks[0],
        reward=0.8,
        tokens=(9999, 9999, 9999),
        cost=9999,
        seconds=9999,
        member=False,
        finished_at=FINISHED + timedelta(days=1),
    )
    regrade.retry_of_trial_id = replacement.trial_id
    regrade.source_agent_job_id = source.job_id
    await session.flush()
    row = (await _read(client, benchmark)).json()["items"][0]
    assert row["evidence"][0]["trial_id"] == str(final.trial_id)
    usage = row["usage"]
    assert usage["scored_attempts"] == 1
    assert usage["total_tokens"] == 330
    assert usage["cached_input_tokens"] == 240
    assert usage["cost_usd"] == 3
    assert usage["total_tokens_covered_attempts"] == 1
    assert usage["cost_complete_attempts"] == 1
    assert usage["average_agent_seconds"] == 90
    assert usage["total_completion_seconds"] == 120
    assert usage["average_completion_seconds"] == 120


@pytest.mark.parametrize(
    "launch_state", ["never started", "started", "unplaced", "grader unplaced"]
)
async def test_a_launch_that_never_started_leaves_its_replacement_usage_complete(
    client, session, users, launch_state
):
    """A replaced launch with no trial spent nothing unless an agent may have run: one
    started but never placed (no capacity) ran none, so its replacement is whole."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    await _replaced_slot(
        session, group, tasks[0], reward=0.5, tokens=(200, 160, 20), cost=2
    )
    if launch_state != "never started":
        launch = await session.scalar(
            sa.select(JobSubmission)
            .join(
                RunGroupAttemptExecution,
                RunGroupAttemptExecution.job_id == JobSubmission.job_id,
            )
            .where(RunGroupAttemptExecution.attempt_number == 0)
        )
        launch.started_at = FINISHED - timedelta(hours=1)
        if launch_state.endswith("unplaced"):
            # A grader stage without capacity ran its agent first, so it stays partial.
            launch.failure_stage = (
                "grader" if launch_state.startswith("grader") else "agent"
            )
            launch.failure_reason = "placement_no_capacity"
        await session.flush()
    usage = (await _read(client, benchmark)).json()["items"][0]["usage"]
    assert usage["scored_attempts"] == 1
    assert usage["total_tokens"] == 220
    assert usage["cost_usd"] == 2
    covered = 0 if launch_state in ("started", "grader unplaced") else 1
    assert usage["total_tokens_covered_attempts"] == covered
    assert usage["cost_complete_attempts"] == covered


def _failed_execution_payload(agent_execution):
    """A failed execution's payload as the result writer stores it, its agent window
    null when the environment failed first (production rows read 2026-11-02)."""
    return {
        "_ge_evidence_authority": "batch_attested",
        "agent_setup": _window(5),
        "agent_execution": agent_execution,
        "environment_setup": None,
        "step_results": None,
        ATTEMPT_FAILURE_KEY: {
            "phase": "agent",
            "code": AGENT_ENVIRONMENT_ERROR,
            "message": "RuntimeError: container exited before the agent started",
            "retryable": True,
        },
        RETAINED_METRICS_KEY: {
            "model_names": [],
            "trajectories": [
                {"name": "sha256-e77350107ec3a286762bd997d__5RmPAHK", "metrics": {}}
            ],
            "known_cost_usd": None,
            "estimated_cost_usd": None,
            "total_trajectories": 1,
            "observed_trajectories": 0,
            "estimated_trajectories": 0,
            "known_prompt_tokens": None,
            "known_completion_tokens": None,
            "known_cached_tokens": None,
            "prompt_tokens_covered_trajectories": 0,
            "completion_tokens_covered_trajectories": 0,
            "cached_tokens_covered_trajectories": 0,
            "cost_usd_covered_trajectories": 0,
        },
    }


@pytest.mark.parametrize("agent_started", [False, True])
async def test_a_predecessor_whose_agent_never_started_leaves_usage_complete(
    client, session, users, agent_started
):
    """A failed execution whose trial records no agent start spent no tokens, so its
    replacement's usage stays complete; one whose agent started stays unknown."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    await _replaced_slot(
        session,
        group,
        tasks[0],
        errored=True,
        reward=0.5,
        tokens=(200, 160, 20),
        cost=2,
    )
    predecessor = await session.scalar(
        sa.select(Trial)
        .join(RunGroupAttemptExecution, RunGroupAttemptExecution.job_id == Trial.job_id)
        .where(RunGroupAttemptExecution.attempt_number == 0)
    )
    predecessor.harbor_payload = _failed_execution_payload(
        _window(40) if agent_started else None
    )
    await session.flush()
    usage = (await _read(client, benchmark)).json()["items"][0]["usage"]
    assert usage["scored_attempts"] == 1
    assert usage["total_tokens"] == 220 and usage["cost_usd"] == 2
    covered = 0 if agent_started else 1
    assert usage["total_tokens_covered_attempts"] == covered
    assert usage["cost_complete_attempts"] == covered


def test_shared_predecessor_receipts_are_counted_once_across_scored_roots():
    """Sibling replacements cannot charge their shared predecessor twice."""
    shared = {
        "receipt_trial_id": "shared",
        "source_input_tokens": 100,
        "source_output_tokens": 10,
        "source_cost_usd": 1,
    }
    first = {
        "receipt_trial_id": "first",
        "source_input_tokens": 200,
        "source_output_tokens": 20,
        "source_cost_usd": 2,
    }
    second = {
        "receipt_trial_id": "second",
        "source_input_tokens": 300,
        "source_output_tokens": 30,
        "source_cost_usd": 3,
    }
    usage = aggregate_usage(
        [{"usage_receipts": [shared, first]}, {"usage_receipts": [shared, second]}]
    )
    assert usage.scored_attempts == 2
    assert usage.total_tokens == 660
    assert usage.cost_usd == 6
    assert usage.cost_complete_attempts == 2


def test_total_tokens_preserve_known_input_or_output_without_the_other_category():
    """A missing token category leaves its known counterpart in the partial total."""
    usage = aggregate_usage(
        [
            {"source_input_tokens": 100},
            {"source_input_tokens": 200, "source_output_tokens": 20},
            {"source_output_tokens": 30},
        ]
    )
    assert usage.input_tokens == 300
    assert usage.output_tokens == 50
    assert usage.total_tokens == 350
    assert usage.total_tokens_covered_attempts == 1


def test_unknown_shared_predecessor_keeps_every_dependent_attempt_partial():
    """Unknown shared receipts keep every dependent attempt partial."""
    shared = {"receipt_trial_id": "shared"}
    first = {
        "receipt_trial_id": "first",
        "source_input_tokens": 100,
        "source_output_tokens": 10,
        "source_cost_usd": 1,
    }
    second = {
        "receipt_trial_id": "second",
        "source_input_tokens": 200,
        "source_output_tokens": 20,
        "source_cost_usd": 2,
    }
    usage = aggregate_usage(
        [{"usage_receipts": [shared, first]}, {"usage_receipts": [shared, second]}]
    )
    assert usage.total_tokens == 330
    assert usage.cost_usd == 3
    assert usage.total_tokens_covered_attempts == 0
    assert usage.input_covered_attempts == 0
    assert usage.output_covered_attempts == 0
    assert usage.cost_complete_attempts == 0


def test_per_round_usage_divides_balanced_sample_totals_by_rounds():
    """A multi-round row reports one round's usage, comparable to a 1-round row."""
    usage = aggregate_usage(
        [
            {
                "source_input_tokens": 100,
                "source_output_tokens": 10,
                "source_cost_usd": 1,
                "source_started_at": FINISHED,
                "source_finished_at": FINISHED + timedelta(seconds=60),
            },
            {
                "source_input_tokens": 300,
                "source_output_tokens": 30,
                "source_cost_usd": 3,
                "source_started_at": FINISHED,
                "source_finished_at": FINISHED + timedelta(seconds=120),
            },
        ],
        rounds=2,
    )
    assert usage.rounds == 2
    assert usage.total_tokens == 440
    assert usage.per_round is not None
    assert usage.per_round.input_tokens == 200
    assert usage.per_round.output_tokens == 20
    assert usage.per_round.cached_input_tokens is None
    assert usage.per_round.total_tokens == 220
    assert usage.per_round.cost_usd == 2
    assert usage.per_round.completion_seconds == 90
    assert aggregate_usage([{}], rounds=1).per_round.cost_usd is None
    assert aggregate_usage([]).per_round is None
