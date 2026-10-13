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
        _Session(route),
        uuid4(),
        "codex",
        "gateway-alias",
        _summary(),
        catalogs=object(),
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


@pytest.mark.parametrize("original_first", [False, True])
def test_group_usage_and_recorded_money_have_independent_receipt_precedence(
    original_first,
):
    """A metadata-only regrade and original cost survive either receipt order."""
    from ge_api.services.run_groups import RetainedJobProjection, _agent_metric_jobs

    group, task, source, alias = (uuid4() for _ in range(4))
    summary = summarize_trajectories(
        [{}] * 8, [{"total_prompt_tokens": 10}] * 6 + [{}, {}]
    )
    summary.update(estimated_cost_usd=0.5, estimated_trajectories=6)
    original = RetainedJobProjection(group, task, source, 0.7, None, None, None)
    retry = RetainedJobProjection(
        group,
        task,
        alias,
        None,
        None,
        None,
        None,
        retained_metrics=summary,
        source_agent_job_id=source,
    )
    [combined] = _agent_metric_jobs(
        [original, retry] if original_first else [retry, original]
    )
    assert combined.cost_usd == 0.7
    assert combined.retained_metrics is not None
    assert combined.retained_metrics["known_prompt_tokens"] == 60
    assert combined.retained_metrics["prompt_tokens_covered_trajectories"] == 6
    assert combined.retained_metrics["known_cost_usd"] == 0.7
    assert combined.retained_metrics["recorded_cost_scope"] == "job"
    assert combined.retained_metrics["estimated_cost_usd"] is None


async def test_current_advertised_catalog_fills_missing_frozen_prices():
    """Historical estimates retain the current API price and observation."""
    from datetime import UTC, datetime

    from ge_core.ports.model_gateway import ModelPrice

    price = ModelPrice(
        input_usd_per_token=Decimal("0.001"),
        output_usd_per_token=Decimal("0.003"),
        observed_at=datetime(2026, 10, 13, tzinfo=UTC),
    )

    class Catalogs:
        """A shared cached provider catalog with one exact model match."""

        providers = {
            "openrouter": SimpleNamespace(
                id="openrouter", harbor_model_prefix="openrouter"
            )
        }

        async def catalog(self, provider, *, freshness):
            """Return the catalog's current advertised price once for this model."""
            return SimpleNamespace(
                models=[
                    SimpleNamespace(
                        harbor_model_name="openrouter/vendor/model", price=price
                    )
                ],
                endpoint="https://catalog.example/api",
                freshness=SimpleNamespace(value="fresh"),
            )

    result = await estimate_retained_cost(
        _Session(None),
        uuid4(),
        "codex",
        "openrouter/vendor/model",
        _summary(),
        catalogs=Catalogs(),
    )
    assert result["estimated_cost_usd"] == pytest.approx(0.63)
    assert result["estimated_trajectories"] == 2
    assert "Current advertised catalog API" in result["pricing_basis"]
    assert result["pricing_sources"][0]["observed_at"] == "2026-10-13T00:00:00+00:00"
    assert result["pricing_sources"][0]["input_usd_per_token"] == "0.001"


async def test_complete_measured_cost_avoids_catalog_lookup():
    """A recorded provider total never invokes optional estimate pricing."""
    summary = summarize_trajectories([{}], [{"total_cost_usd": 0.25}])
    result = await estimate_retained_cost(
        _Session(None),
        uuid4(),
        "codex",
        "openrouter/vendor/model",
        summary,
        catalogs=object(),
    )
    assert result["known_cost_usd"] == 0.25
    assert result["estimated_cost_usd"] is None


async def test_missing_completion_usage_does_not_fetch_a_catalog():
    """Pricing needs both token counters; a prompt-only artifact stays unpriced."""
    summary = summarize_trajectories([{}], [{"total_prompt_tokens": 10}])
    summary["trajectories"] = [
        {
            "model_name": "openrouter/vendor/model",
            "metrics": {"total_prompt_tokens": 10},
        }
    ]
    result = await estimate_retained_cost(
        _Session(None),
        uuid4(),
        "codex",
        "openrouter/vendor/model",
        summary,
        catalogs=object(),
    )
    assert result["estimated_cost_usd"] is None


async def test_claude_cache_creation_uses_the_frozen_write_rate():
    """Harbor includes cache creation in prompt tokens and reports its extra key."""
    route = SimpleNamespace(
        model="openrouter/vendor/model",
        deployment_alias=None,
        upstream_model=None,
        input_cost_per_token=Decimal("0.001"),
        output_cost_per_token=Decimal("0.003"),
        cache_read_input_token_cost=Decimal("0.0005"),
        cache_creation_input_token_cost=Decimal("0.00125"),
        catalog_observed_at=None,
    )
    summary = _summary()
    summary["trajectories"][1]["metrics"]["extra"] = {
        "total_cache_creation_input_tokens": 30,
    }
    result = await estimate_retained_cost(
        _Session(route), uuid4(), "claude-code", route.model, summary
    )
    assert result["estimated_cost_usd"] == pytest.approx(0.6275)


def test_harness_estimated_cost_is_separate_from_measured_cost():
    """The pinned Claude converter labels its fallback total as litellm_estimate."""
    document = {
        "final_metrics": {
            "total_prompt_tokens": 100,
            "total_completion_tokens": 10,
            "total_cost_usd": 0.13,
            "extra": {"cost_source": "litellm_estimate"},
        },
        "steps": [{"source": "agent", "metrics": {"cost_usd": 0.13}}],
    }
    summary = summarize_trajectories([document])
    assert summary["known_cost_usd"] is None
    assert summary["cost_usd_covered_trajectories"] == 0
    assert summary["estimated_cost_usd"] == 0.13
    assert summary["estimated_trajectories"] == 1
    assert "Harness" in summary["pricing_basis"]


def test_mixed_inventory_keeps_measured_siblings_without_complete_coverage():
    """A legacy sibling has spend but no known trajectory denominator."""
    estimated = summarize_trajectories([{}], [{}])
    estimated.update(estimated_cost_usd=0.25, estimated_trajectories=1)
    result = combine_summaries(
        [estimated, {"known_cost_usd": 0.5, "missing_trajectory_inventory": True}]
    )
    assert result["estimated_cost_usd"] == 0.75
    assert result["estimated_trajectories"] == 1
    assert result["total_trajectories"] == 1
    assert result.get("missing_trajectory_inventory") is True


def test_missing_inventory_cannot_promote_a_known_subset_to_complete_metrics():
    """A complete known subset does not prove the missing execution's token total."""
    from ge_core.harbor.trajectory_metrics import complete_metrics

    known = summarize_trajectories(
        [{}], [{"total_prompt_tokens": 100, "total_cost_usd": 0.25}]
    )
    result = combine_summaries([known, {"missing_trajectory_inventory": True}])
    assert complete_metrics(result) == {}


def test_harness_estimate_copy_requires_every_trajectory_cost():
    """A partial price guess cannot identify a distinct aggregate cost as its copy."""
    from ge_core.harbor.trajectory_metrics import harness_estimate_total

    metrics = {"estimated_cost_usd": 0.13, "extra": {"cost_source": "litellm_estimate"}}
    summary = {
        "total_trajectories": 2,
        "trajectories": [{"metrics": metrics}, {"metrics": {}}],
    }
    assert harness_estimate_total(summary) is None
    summary["trajectories"][1]["metrics"] = {"total_cost_usd": 0.2}
    assert harness_estimate_total(summary) == pytest.approx(0.33)
    summary["missing_trajectory_inventory"] = True
    assert harness_estimate_total(summary) is None
