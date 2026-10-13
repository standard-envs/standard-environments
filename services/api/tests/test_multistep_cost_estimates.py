"""Frozen prices supply a separate estimate without inventing missing usage."""

from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from ge_api.services.retained_metrics import estimate_retained_cost
from ge_core.harbor.trajectory_metrics import combine_summaries, summarize_trajectories


class _Session:
    """The estimator reads only persisted admitted model rates."""

    def __init__(self, route):
        """Supply one frozen own-key gateway route."""
        self.route = route

    async def scalars(self, statement):
        """No direct route targets exist in this fixture."""
        return []

    async def get(self, table, key):
        """Return the job's immutable pricing row."""
        return self.route


def _summary():
    """One measured trajectory, one priceable trajectory and one missing trajectory."""
    metrics = [
        {"total_cost_usd": 0.5},
        {
            "total_prompt_tokens": 100,
            "total_cached_tokens": 20,
            "total_completion_tokens": 10,
            "extra": {"reasoning_output_tokens": 7},
        },
        {},
    ]
    summary = summarize_trajectories([{}, {}, {}], metrics)
    summary["trajectories"] = [
        {"model_name": "openrouter/vendor/model", "metrics": m} for m in metrics
    ]
    return summary


@pytest.mark.parametrize("input_rate,expected", [("0.001", 0.62), ("0.002", 0.7)])
async def test_estimates_use_dynamic_frozen_prices_and_keep_partial_coverage(
    input_rate, expected
):
    """Frozen rates, cache discounts and recorded costs all come from data."""
    route = SimpleNamespace(
        model="gateway-alias",
        deployment_alias="login-alias",
        upstream_model="openrouter/vendor/model",
        input_cost_per_token=Decimal(input_rate),
        output_cost_per_token=Decimal("0.003"),
        cache_read_input_token_cost=Decimal("0.0005"),
        cache_creation_input_token_cost=None,
        catalog_observed_at=None,
    )
    result = await estimate_retained_cost(
        _Session(route), uuid4(), "codex", "gateway-alias", _summary()
    )
    assert result["known_cost_usd"] == 0.5
    assert result["estimated_cost_usd"] == pytest.approx(expected)
    assert result["estimated_trajectories"] == 2
    assert result["total_trajectories"] == 3
    assert "Frozen" in result["pricing_basis"]
    assert "context tiers" in result["pricing_basis"]


async def test_unknown_model_pricing_cannot_borrow_another_models_rate():
    """Exact canonical model identity prevents cross-model attribution."""
    route = SimpleNamespace(
        model="other-model",
        deployment_alias=None,
        upstream_model=None,
        input_cost_per_token=1,
        output_cost_per_token=1,
        cache_read_input_token_cost=None,
        cache_creation_input_token_cost=None,
        catalog_observed_at=None,
    )
    result = await estimate_retained_cost(
        _Session(route), uuid4(), "codex", "other-model", _summary()
    )
    assert result["estimated_cost_usd"] is None
    assert result["estimated_trajectories"] == 0


def test_combining_estimates_includes_measured_siblings_once():
    """A blended estimate includes measured-only siblings without double-counting."""
    measured = summarize_trajectories([{}], [{"total_cost_usd": 0.5}])
    estimated = summarize_trajectories([{}], [{}])
    estimated.update(estimated_cost_usd=0.25, estimated_trajectories=1)
    combined = combine_summaries([measured, estimated])
    assert combined["known_cost_usd"] == 0.5
    assert combined["estimated_cost_usd"] == 0.75
    assert combined["estimated_trajectories"] == 2


def test_grader_only_retries_do_not_duplicate_agent_cost():
    """A new agent attempt costs again; another grade of the same agent does not."""
    from ge_api.services.run_groups import (
        RetainedJobProjection,
        _agent_metric_jobs,
        _cost_usd,
    )

    source_id, retry_id, new_attempt = uuid4(), uuid4(), uuid4()
    group, task = uuid4(), uuid4()
    rows = [
        RetainedJobProjection(group, task, source_id, 0.5, None, None, None),
        RetainedJobProjection(
            group, task, retry_id, 0.5, None, None, None, source_agent_job_id=source_id
        ),
        RetainedJobProjection(group, task, new_attempt, 0.25, None, None, None),
    ]
    assert _cost_usd(_agent_metric_jobs(rows)) == 0.75
