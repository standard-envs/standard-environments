"""Leaderboard usage follows balanced scored evidence and preserves unknowns."""

import json
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from custom_benchmark_leaderboard_support import _launch, _read
from custom_benchmark_rounds_api_support import (
    FINISHED,
    _benchmark,
    _replaced_slot,
    _trial,
)
from leaderboard_groups_kept_support import _preview, _settings
from leaderboard_groups_support import comparison_document

from ge_api.db.tables import JobSubmission, RunGroupAttemptExecution, Trial
from ge_api.services.agent_receipts import (
    EARLIER_RECEIPT_TEXT,
    agent_receipt_lineage,
    counted_receipt_sql,
    split_receipts,
)
from ge_api.services.leaderboard_usage import (
    agent_seconds,
    aggregate_usage,
    counted_usage,
    usage_by_root,
)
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




def _stored(root, *receipts):
    """A root's usage as `usage_by_root` stores it (string receipt ids), reduced to its
    counted attempt as `populate_usage` does."""
    stored = {"usage_receipts": list(receipts)}
    return counted_usage(stored, UUID(root))


def _receipt(identity, tokens, cost):
    """One stored receipt entry, in the shape `usage_by_root` writes."""
    return {
        "receipt_trial_id": identity,
        "source_input_tokens": tokens,
        "source_output_tokens": tokens // 10,
        "source_cost_usd": cost,
    }


def test_roots_sharing_an_earlier_attempt_each_count_only_their_own():
    """Two scored roots retried from one shared predecessor add nothing for it."""
    one, two, shared = (str(uuid4()) for _ in range(3))
    usage = aggregate_usage(
        [
            _stored(one, _receipt(shared, 100, 1), _receipt(one, 200, 2)),
            _stored(two, _receipt(shared, 100, 1), _receipt(two, 300, 3)),
        ]
    )
    assert usage.scored_attempts == 2
    assert usage.total_tokens == 550
    assert usage.cost_usd == 5
    assert usage.cost_complete_attempts == 2
    assert usage.retried_attempts == 1


def test_an_unknown_earlier_attempt_does_not_make_the_counted_one_partial():
    """A predecessor with no recorded usage leaves the counted attempt whole."""
    one, shared = str(uuid4()), str(uuid4())
    usage = aggregate_usage(
        [_stored(one, {"receipt_trial_id": shared}, _receipt(one, 100, 1))]
    )
    assert usage.total_tokens == 110
    assert usage.cost_usd == 1
    assert usage.total_tokens_covered_attempts == 1
    assert usage.cost_complete_attempts == 1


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


