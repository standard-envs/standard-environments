"""The Analyze board's per-trial inputs the projector stores beside the registry's
metrics: a failed trial's failure class, its agent-failure measure, and a run's
retried spend, each equal to what the board derived from raw rows before."""

import sqlalchemy as sa
from custom_benchmark_rounds_api_support import _trial

from ge_api.db.tables import (
    TrialMetricValue,
    TrialOutcome,
)
from ge_api.services.board_inputs import (
    agent_failure_value,
    retry_spend,
)
from ge_core.harbor.attempt_outcome import ATTEMPT_OUTCOME_KEY


async def _failed(session, group, task, reason):
    """One failed attempt as ingest records it, its job carrying *reason*."""
    job, trial = await _trial(session, group, task, reward=None)
    trial.harbor_payload = {**trial.harbor_payload, ATTEMPT_OUTCOME_KEY: "failed"}
    job.failure_reason = reason
    await session.flush()
    return job, trial


async def _outcomes(session):
    """Stored outcomes by trial id."""
    return {o.trial_id: o for o in await session.scalars(sa.select(TrialOutcome))}


async def _values(session, key):
    """Stored metric rows of *key*, by trial id."""
    return {
        r.trial_id: r.value
        for r in await session.scalars(
            sa.select(TrialMetricValue).where(TrialMetricValue.metric_key == key)
        )
    }


def test_agent_failure_value_truth_table():
    """The measure the board counted: 0 scored, 1 agent failure, none otherwise."""
    assert agent_failure_value("scored", None) == 0.0
    assert agent_failure_value("failed", "agent") == 1.0
    assert agent_failure_value("failed", "system") is None
    assert agent_failure_value("void", None) is None
    assert agent_failure_value("unscored", None) is None


def test_retry_spend_sums_each_earlier_receipt_once_and_skips_unreadable_ones():
    """Receipts shaped as `usage_by_root` stores them: the counted one is not spend,
    two earlier ones sum, a receipt with no trial id is skipped, a bare one counts."""
    root, a, b = "r", "a", "b"
    receipts: list[dict[str, str | None]] = [
        {"receipt_trial_id": root},
        {"receipt_trial_id": a},
        {"receipt_trial_id": b},
        {"receipt_trial_id": None},
    ]
    measured = {(a, "cost_usd"): 1.0, (b, "cost_usd"): 0.5, (root, "cost_usd"): 9.0}
    assert retry_spend(receipts, root, measured) == {
        "retried_attempts": 2.0,
        "retried:cost_usd": 1.5,
    }
    assert retry_spend([{"receipt_trial_id": root}], root, measured) == {}
