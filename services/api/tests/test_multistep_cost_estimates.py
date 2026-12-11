"""Frozen prices supply a separate estimate without inventing missing usage."""

import json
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


@pytest.mark.parametrize("provider_id", ["openai", "claude-code", "google"])
async def test_review_frozen_provider_prefix_matches_bare_retained_model(provider_id):
    """A provider-scoped bare identity uses its own frozen registry-prefixed rate."""
    from ge_cli_core.models.model_providers import MODEL_PROVIDERS

    entry = MODEL_PROVIDERS[provider_id]
    name = f"{entry.harbor_model_prefix}/sample-model"
    route = SimpleNamespace(
        model=name,
        deployment_alias=None,
        upstream_model=name,
        provider=entry.credential_provider,
        input_cost_per_token=Decimal("0.001"),
        output_cost_per_token=Decimal("0.003"),
        cache_read_input_token_cost=None,
        cache_creation_input_token_cost=None,
        catalog_observed_at=None,
    )
    metrics = {"total_prompt_tokens": 100, "total_completion_tokens": 10}
    summary = summarize_trajectories([{}], [metrics])
    summary["trajectories"] = [{"model_name": "sample-model", "metrics": metrics}]
    result = await estimate_retained_cost(
        _Session(route),
        uuid4(),
        "codex",
        name,
        summary,
        provider=entry.credential_provider.value,
    )
    assert result["estimated_cost_usd"] == pytest.approx(0.13)
    assert result["estimated_trajectories"] == 1


@pytest.mark.parametrize(
    "cache_rate,expected", [(None, 0.13), ("0.001", 0.13), ("0.0005", None)]
)
async def test_review_unknown_cache_requires_attribution_when_rate_differs(
    cache_rate, expected
):
    """Unknown cache usage is harmless only when it cannot change the token rate."""
    route = SimpleNamespace(
        model="openrouter/vendor/model",
        deployment_alias=None,
        upstream_model=None,
        input_cost_per_token=Decimal("0.001"),
        output_cost_per_token=Decimal("0.003"),
        cache_read_input_token_cost=cache_rate,
        cache_creation_input_token_cost=None,
        catalog_observed_at=None,
    )
    metrics = {"total_prompt_tokens": 100, "total_completion_tokens": 10}
    summary = summarize_trajectories([{}], [metrics])
    summary["trajectories"] = [{"model_name": route.model, "metrics": metrics}]
    result = await estimate_retained_cost(
        _Session(route), uuid4(), "codex", route.model, summary
    )
    assert result["estimated_cost_usd"] == expected
    assert result["estimated_trajectories"] == (0 if expected is None else 1)
    assert result["cached_tokens_covered_trajectories"] == 0


@pytest.mark.parametrize("rejection", ["cache_write", "unknown_cache", "invalid_cache"])
async def test_review_pricing_rejection_keeps_explicit_harness_estimate(rejection):
    """A usable harness estimate survives any rejected token-price attribution."""
    route = SimpleNamespace(
        model="openrouter/vendor/model",
        deployment_alias=None,
        upstream_model=None,
        input_cost_per_token=Decimal("0.001"),
        output_cost_per_token=Decimal("0.003"),
        cache_read_input_token_cost=Decimal("0.0005"),
        cache_creation_input_token_cost=None,
        catalog_observed_at=None,
    )
    metrics = {
        "total_prompt_tokens": 100,
        "total_completion_tokens": 10,
        "total_cached_tokens": 0,
        "estimated_cost_usd": 0.25,
    }
    if rejection == "cache_write":
        metrics["extra"] = {"cache_write_input_tokens_incomplete": True}
    elif rejection == "unknown_cache":
        metrics.pop("total_cached_tokens")
    else:
        metrics["total_cached_tokens"] = 101
    valid = {
        "total_prompt_tokens": 100,
        "total_completion_tokens": 10,
        "total_cached_tokens": 0,
    }
    summary = summarize_trajectories([{}, {}], [metrics, valid])
    summary["trajectories"] = [
        {"model_name": route.model, "metrics": m} for m in (metrics, valid)
    ]
    result = await estimate_retained_cost(
        _Session(route), uuid4(), "codex", route.model, summary
    )
    assert result["estimated_cost_usd"] == pytest.approx(0.38)
    assert result["estimated_trajectories"] == 2
    assert "Harness" in result["pricing_basis"]


@pytest.mark.parametrize("identity", [["invalid"], {"invalid": True}, 42])
@pytest.mark.parametrize("use_catalog", [False, True])
async def test_review_malformed_optional_model_does_not_abort_pricing(
    identity, use_catalog
):
    """Malformed optional model identity cannot invalidate readable usage evidence."""

    class Catalogs:
        """No catalog provider or network lookup is available for this fixture."""

        providers = {}

    metrics = {
        "total_prompt_tokens": 100,
        "total_completion_tokens": 10,
        "estimated_cost_usd": 0.25,
    }
    summary = summarize_trajectories([{}], [metrics])
    summary["trajectories"] = [{"model_name": identity, "metrics": metrics}]
    result = await estimate_retained_cost(
        _Session(None),
        uuid4(),
        "codex",
        "unpriced",
        summary,
        catalogs=Catalogs() if use_catalog else None,
    )
    assert result["known_prompt_tokens"] == 100
    assert result["estimated_cost_usd"] == 0.25
    assert result["estimated_trajectories"] == 1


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


@pytest.mark.parametrize("original_cost,retry_cost", [(0.7, None), (0, 0.7)])
@pytest.mark.parametrize("original_first", [False, True])
def test_group_usage_and_recorded_money_have_independent_receipt_precedence(
    original_first,
    original_cost,
    retry_cost,
):
    """Positive receipts and retained usage survive either grading-retry order."""
    from ge_api.services.run_groups import RetainedJobProjection, _agent_metric_jobs

    group, task, source, alias = (uuid4() for _ in range(4))
    summary = summarize_trajectories(
        [{}] * 8, [{"total_prompt_tokens": 10}] * 6 + [{}, {}]
    )
    summary.update(estimated_cost_usd=0.5, estimated_trajectories=6)
    original = RetainedJobProjection(
        group, task, source, original_cost, None, None, None
    )
    retry = RetainedJobProjection(
        group,
        task,
        alias,
        retry_cost,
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


@pytest.mark.parametrize("path", ["trajectory", "combined", "priced"])
async def test_estimated_cost_sum_overflow_preserves_json_and_unknown_coverage(path):
    """Finite cost inputs cannot produce non-JSON totals or fictitious coverage."""
    metrics = {
        "estimated_cost_usd": 1e308,
        "total_prompt_tokens": 11,
        "total_completion_tokens": 2,
    }
    measurements = [metrics, metrics, {"total_cost_usd": 0.5}]
    if path == "combined":
        result = combine_summaries(
            [summarize_trajectories([{}], [value]) for value in measurements]
        )
    else:
        result = summarize_trajectories([{}, {}, {}], measurements)
        if path == "priced":
            result["trajectories"] = [{"metrics": value} for value in measurements]
            result = await estimate_retained_cost(
                _Session(None), uuid4(), "codex", "unpriced-model", result
            )
    assert result is not None
    assert result["estimated_cost_usd"] is None
    assert result["estimated_trajectories"] == 0
    assert result["known_cost_usd"] == 0.5
    assert result["cost_usd_covered_trajectories"] == 1
    assert result["known_prompt_tokens"] == 22
    assert result["prompt_tokens_covered_trajectories"] == 2
    assert result["known_completion_tokens"] == 4
    json.dumps(result, allow_nan=False)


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


@pytest.mark.parametrize(
    "alias", ["cache_write_input_tokens", "cache_creation_input_tokens"]
)
async def test_per_call_cache_writes_use_dynamic_price_without_alias_double_count(
    alias,
):
    """Per-call cache creation uses write rates even without sealed totals."""
    from ge_core.harbor.trajectory_metrics import trajectory_metrics

    document = {
        "steps": [
            {
                "source": "agent",
                "metrics": {
                    "prompt_tokens": 100,
                    "cached_tokens": 20,
                    "completion_tokens": 10,
                    "extra": {alias: 30, "cache_creation_input_tokens": 30},
                },
            }
        ]
    }
    metrics = trajectory_metrics(document)
    assert metrics.get("extra", {}).get("total_cache_write_input_tokens") == 30
    route = SimpleNamespace(
        model="openrouter/vendor/model",
        deployment_alias=None,
        upstream_model=None,
        input_cost_per_token=Decimal("0.001"),
        output_cost_per_token=Decimal("0.003"),
        cache_read_input_token_cost=Decimal("0.0005"),
        cache_creation_input_token_cost=Decimal("0.002"),
        catalog_observed_at=None,
    )
    summary = summarize_trajectories([document], [metrics])
    summary["trajectories"] = [{"model_name": route.model, "metrics": metrics}]
    result = await estimate_retained_cost(
        _Session(route), uuid4(), "codex", route.model, summary
    )
    assert result["estimated_cost_usd"] == pytest.approx(0.15)


async def test_partial_call_cache_writes_do_not_assume_missing_write_usage_zero():
    """An incomplete write count cannot yield a complete advertised estimate."""
    from ge_core.harbor.trajectory_metrics import trajectory_metrics

    metrics = trajectory_metrics(
        {
            "steps": [
                {
                    "source": "agent",
                    "metrics": {
                        "prompt_tokens": 100,
                        "completion_tokens": 10,
                        "extra": {"cache_write_input_tokens": 30},
                    },
                },
                {
                    "source": "agent",
                    "metrics": {"prompt_tokens": 100, "completion_tokens": 10},
                },
            ]
        }
    )
    route = SimpleNamespace(
        model="openrouter/vendor/model",
        deployment_alias=None,
        upstream_model=None,
        input_cost_per_token=Decimal("0.001"),
        output_cost_per_token=Decimal("0.003"),
        cache_read_input_token_cost=None,
        cache_creation_input_token_cost=Decimal("0.002"),
        catalog_observed_at=None,
    )
    summary = summarize_trajectories([{}], [metrics])
    summary["trajectories"] = [{"model_name": route.model, "metrics": metrics}]
    result = await estimate_retained_cost(
        _Session(route), uuid4(), "codex", route.model, summary
    )
    assert result["estimated_cost_usd"] is None


@pytest.mark.parametrize("explicit_prefix", [False, True])
async def test_current_catalog_uses_recorded_provider_for_unprefixed_model(
    explicit_prefix,
):
    """A route prefix wins; otherwise recorded provider supplies catalog scope."""
    from datetime import UTC, datetime

    from ge_core.ports.model_gateway import ModelPrice

    requested = []

    class Catalogs:
        """Two known providers prove route evidence selects the catalog."""

        providers = {
            key: SimpleNamespace(id=key, harbor_model_prefix=key)
            for key in ("openrouter", "vendor")
        }

        async def catalog(self, provider, *, freshness):
            """Capture provider choice while returning one exact canonical model."""
            requested.append(provider)
            return SimpleNamespace(
                models=[
                    SimpleNamespace(
                        harbor_model_name="openrouter/vendor/model",
                        price=ModelPrice(
                            input_usd_per_token=Decimal("0.001"),
                            output_usd_per_token=Decimal("0.003"),
                            observed_at=datetime(2026, 10, 13, tzinfo=UTC),
                        ),
                    )
                ],
                endpoint="catalog",
                freshness=freshness,
            )

    summary = _summary()
    summary["trajectories"][1]["model_name"] = (
        "openrouter/vendor/model" if explicit_prefix else "vendor/model"
    )
    summary["trajectories"][1]["model_provider"] = (
        "vendor" if explicit_prefix else "openrouter"
    )
    result = await estimate_retained_cost(
        _Session(None), uuid4(), "codex", "vendor/model", summary, catalogs=Catalogs()
    )
    assert requested == ["openrouter"]
    assert result["estimated_cost_usd"] == pytest.approx(0.63)


@pytest.mark.parametrize("values", [[10**100], [(1 << 63) - 1, 1]])
def test_retained_token_counts_reject_individual_and_summed_overflow(values):
    """The collector cannot persist a count the database cannot represent."""
    from ge_core.harbor.trajectory_metrics import trajectory_metrics

    metrics = trajectory_metrics(
        {
            "steps": [
                {"source": "agent", "metrics": {"prompt_tokens": value}}
                for value in values
            ]
        }
    )
    assert "total_prompt_tokens" not in metrics
    summary = summarize_trajectories(
        [{}] * len(values), [{"total_prompt_tokens": value} for value in values]
    )
    assert summary["known_prompt_tokens"] is None
    assert summary["prompt_tokens_covered_trajectories"] == 0


@pytest.mark.parametrize("value", ["malformed", 10**100])
def test_legacy_retained_count_keeps_money_without_invalid_token_coverage(value):
    """Legacy JSONB count corruption cannot erase a separate recorded currency value."""
    combined = combine_summaries(
        [
            {
                "total_trajectories": 1,
                "observed_trajectories": 1,
                "known_prompt_tokens": value,
                "prompt_tokens_covered_trajectories": 1,
                "known_cost_usd": 0.5,
                "cost_usd_covered_trajectories": 1,
            }
        ]
    )
    assert combined["known_prompt_tokens"] is None
    assert combined["prompt_tokens_covered_trajectories"] == 0
    assert combined["known_cost_usd"] == 0.5
    assert combined["cost_usd_covered_trajectories"] == 1


async def test_ingestion_pricing_cache_bounds_job_harness_queries():
    """Repeated trials reuse reads; different jobs and harnesses remain isolated."""
    from ge_api.services.retained_metrics import RetainedPricingCache

    class CountingSession(_Session):
        """Count database trips independently of catalog provider caching."""

        def __init__(self):
            """Start with no frozen route and empty query counts."""
            super().__init__(None)
            self.target_reads = 0
            self.route_reads = 0

        async def scalars(self, statement):
            """Count a job/harness target query, including cached empty results."""
            self.target_reads += 1
            return []

        async def get(self, table, key):
            """Count an absent gateway route lookup."""
            self.route_reads += 1
            return None

    session = CountingSession()
    cache = RetainedPricingCache()
    first, second = uuid4(), uuid4()
    for job, harness in (
        (first, "codex"),
        (first, "codex"),
        (first, "codex"),
        (first, "claude-code"),
        (second, "codex"),
    ):
        await estimate_retained_cost(
            session, job, harness, "unknown", _summary(), catalog_cache=cache
        )
    assert session.target_reads == 3
    assert session.route_reads == 2
    await estimate_retained_cost(
        session,
        first,
        "codex",
        "unknown",
        _summary(),
        catalog_cache=RetainedPricingCache(),
    )
    assert session.target_reads == 4
    assert session.route_reads == 3


@pytest.mark.parametrize("write", [None, 0, 30])
@pytest.mark.parametrize("write_rate", [None, "0.001", "0.002"])
async def test_unknown_cache_write_needs_attribution_for_different_rate(
    write, write_rate
):
    """Unknown writes are priceable only when they cannot change the token rate."""
    route = SimpleNamespace(
        model="openrouter/vendor/model",
        deployment_alias=None,
        upstream_model=None,
        input_cost_per_token=Decimal("0.001"),
        output_cost_per_token=Decimal("0.003"),
        cache_read_input_token_cost=None,
        cache_creation_input_token_cost=write_rate,
        catalog_observed_at=None,
    )
    metrics = {
        "total_prompt_tokens": 100,
        "total_cached_tokens": 0,
        "total_completion_tokens": 10,
    }
    if write is not None:
        metrics["extra"] = {"total_cache_write_input_tokens": write}
    summary = summarize_trajectories([{}], [metrics])
    summary["trajectories"] = [{"model_name": route.model, "metrics": metrics}]
    result = await estimate_retained_cost(
        _Session(route), uuid4(), "codex", route.model, summary
    )
    if write is None and write_rate == "0.002":
        assert result["estimated_cost_usd"] is None
        assert result["estimated_trajectories"] == 0
    else:
        assert result["estimated_cost_usd"] == pytest.approx(
            0.13 + (0.001 * (write or 0) if write_rate == "0.002" else 0)
        )
        assert result["estimated_trajectories"] == 1


@pytest.mark.parametrize("original_first", [False, True])
def test_group_placeholder_zero_keeps_partial_estimate(original_first):
    """A zero-cost receipt cannot erase partial estimates retained by a regrade."""
    from ge_api.services.run_groups import RetainedJobProjection, _agent_metric_jobs

    group, task, source, alias = (uuid4() for _ in range(4))
    summary = summarize_trajectories(
        [{}] * 8, [{"total_prompt_tokens": 10}] * 6 + [{}, {}]
    )
    summary.update(estimated_cost_usd=0.5, estimated_trajectories=6)
    original = RetainedJobProjection(group, task, source, 0, None, None, None)
    regrade = RetainedJobProjection(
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
        [original, regrade] if original_first else [regrade, original]
    )
    assert combined.retained_metrics["estimated_cost_usd"] == 0.5
    assert combined.retained_metrics["estimated_trajectories"] == 6
    assert combined.retained_metrics["known_cost_usd"] is None
    assert combined.retained_metrics.get("recorded_cost_scope") is None
    assert combined.retained_metrics["prompt_tokens_covered_trajectories"] == 6


@pytest.mark.parametrize("job_scope", [False, True])
def test_group_preserves_proven_recorded_zero(job_scope):
    """Complete measured zero and explicit aggregate zero remain recorded free runs."""
    from ge_api.services.run_groups import RetainedJobProjection, _agent_metric_jobs

    summary = summarize_trajectories([{}], [{"total_cost_usd": 0}])
    if job_scope:
        summary.update(recorded_cost_scope="job", missing_trajectory_inventory=True)
    row = RetainedJobProjection(
        uuid4(), uuid4(), uuid4(), 0, None, None, None, retained_metrics=summary
    )
    [combined] = _agent_metric_jobs([row])
    assert combined.retained_metrics["known_cost_usd"] == 0
    assert combined.retained_metrics["recorded_cost_scope"] == "job"
    assert combined.retained_metrics["estimated_cost_usd"] is None


@pytest.mark.parametrize("recorded_cost", [0, 0.7])
def test_group_mixed_receipts_keep_partial_estimate(recorded_cost):
    """A recorded sibling cannot turn another execution's placeholder into a receipt."""
    from ge_api.services.run_groups import (
        RetainedJobProjection,
        _agent_metric_jobs,
        _cost_usd,
    )

    measured = summarize_trajectories([{}], [{"total_cost_usd": recorded_cost}])
    partial = summarize_trajectories([{}, {}], [{"total_prompt_tokens": 10}, {}])
    partial.update(estimated_cost_usd=0.5, estimated_trajectories=1)
    jobs = [
        RetainedJobProjection(
            uuid4(), uuid4(), uuid4(), cost, None, None, None, retained_metrics=summary
        )
        for cost, summary in [(recorded_cost, measured), (0, partial)]
    ]
    normalized = _agent_metric_jobs(jobs)
    combined = combine_summaries([row.retained_metrics for row in normalized])
    assert _cost_usd(normalized) is None
    assert combined.get("recorded_cost_scope") is None
    assert combined["estimated_cost_usd"] == recorded_cost + 0.5


def test_group_placeholder_uses_complete_retained_receipt():
    """A complete measured retained receipt supersedes an old scalar placeholder."""
    from ge_api.services.run_groups import RetainedJobProjection, _agent_metric_jobs

    summary = summarize_trajectories([{}], [{"total_cost_usd": 0.7}])
    row = RetainedJobProjection(
        uuid4(), uuid4(), uuid4(), 0, None, None, None, retained_metrics=summary
    )
    [combined] = _agent_metric_jobs([row])
    assert combined.cost_usd == 0.7
    assert combined.retained_metrics["known_cost_usd"] == 0.7


@pytest.mark.parametrize("trajectories", [1, 0])
def test_group_partial_trial_subtotal_cannot_become_a_complete_total(trajectories):
    """A group reports known trial spend with the coverage the receipt has."""
    from ge_api.services.public_run_labels import cost_label
    from ge_api.services.retained_metrics import retained_metrics_read
    from ge_api.services.run_groups import (
        RetainedJobProjection,
        _agent_metric_jobs,
        _cost_usd,
    )

    row = RetainedJobProjection(
        uuid4(),
        uuid4(),
        uuid4(),
        0.75,
        None,
        None,
        None,
        partial_trial_cost=True,
        retained_metrics={
            "total_trajectories": trajectories,
            "observed_trajectories": trajectories,
            "known_cost_usd": 0.75,
            "cost_usd_covered_trajectories": trajectories,
            "missing_trajectory_inventory": True,
        },
    )
    normalized = _agent_metric_jobs([row])
    [agent] = normalized
    summary = retained_metrics_read(combine_summaries([agent.retained_metrics]))
    usage = SimpleNamespace(cost_usd=_cost_usd(normalized), retained_metrics=summary)

    assert cost_label(usage) == "$0.7500 recorded · partial"
    assert usage.cost_usd is None


def test_group_partial_only_agent_without_retained_metrics_keeps_known_subtotal():
    """Partial-only agents with no retained summary still expose their subtotal."""
    from ge_api.services.public_run_labels import cost_label
    from ge_api.services.retained_metrics import retained_metrics_read
    from ge_api.services.run_groups import (
        RetainedJobProjection,
        _agent_metric_jobs,
        _cost_usd,
    )

    row = RetainedJobProjection(
        uuid4(),
        uuid4(),
        uuid4(),
        0.75,
        None,
        None,
        None,
        partial_trial_cost=True,
        retained_metrics=None,
    )
    normalized = _agent_metric_jobs([row])
    [agent] = normalized
    fallback = agent.retained_metrics or {
        "missing_trajectory_inventory": True,
        "known_cost_usd": agent.cost_usd,
    }
    summary = retained_metrics_read(combine_summaries([fallback]))
    usage = SimpleNamespace(cost_usd=_cost_usd(normalized), retained_metrics=summary)

    assert usage.cost_usd is None
    assert cost_label(usage) == "$0.7500 recorded · partial"


def test_group_retained_jobs_query_projects_partial_trial_cost_marker():
    """The run-group SQL projection reads the stored partial marker into group cost."""
    import sqlalchemy as sa
    from sqlalchemy.dialects import postgresql

    from ge_api.services import retained_job_metrics
    from ge_api.services.public_run_labels import cost_label
    from ge_api.services.retained_metrics import retained_metrics_read
    from ge_api.services.run_groups import (
        _agent_metric_jobs,
        _cost_usd,
        _retained_job_projection,
        _retained_jobs_query,
    )
    from ge_core.harbor.trajectory_metrics import RETAINED_METRICS_KEY
    from ge_core.models.trial import CostMeasurementSource

    lineage = sa.table(
        "lineage", sa.column("group_id"), sa.column("task_id"), sa.column("job_id")
    )
    metric_jobs = sa.table(
        "metric", sa.column("group_id"), sa.column("task_id"), sa.column("job_id")
    )
    trial_summaries = sa.table("summaries", sa.column("job_id"), sa.column("metrics"))
    compiled = _retained_jobs_query(lineage, metric_jobs, trial_summaries).compile(
        dialect=postgresql.dialect()
    )
    sql = str(compiled)
    assert "AS partial_trial_cost" in sql
    assert retained_job_metrics.PARTIAL_TRIAL_COST_KEY in compiled.params.values()

    values = retained_job_metrics._partial_trial_cost_values(
        [(None, 0.75, CostMeasurementSource.HARBOR_CONTEXT)], 2
    )
    patch = values["harbor_payload"].compile(dialect=postgresql.dialect())
    (stored,) = [value for value in patch.params.values() if isinstance(value, dict)]
    row = SimpleNamespace(
        group_id=uuid4(),
        task_id=uuid4(),
        job_id=uuid4(),
        cost_usd=values["cost_usd"],
        started_at=None,
        finished_at=None,
        harbor_evals=None,
        retained_metrics=stored.get(RETAINED_METRICS_KEY),
        trial_summaries=None,
        n_total_trials=2,
        source_agent_job_id=None,
        partial_trial_cost=stored[retained_job_metrics.PARTIAL_TRIAL_COST_KEY],
    )
    projected = _retained_job_projection(row, {})
    assert projected.partial_trial_cost is True

    normalized = _agent_metric_jobs([projected])
    [agent] = normalized
    summary = retained_metrics_read(combine_summaries([agent.retained_metrics]))
    usage = SimpleNamespace(cost_usd=_cost_usd(normalized), retained_metrics=summary)
    assert usage.cost_usd is None
    assert cost_label(usage) == "$0.7500 recorded · partial"


def test_group_partial_subtotal_merges_into_costless_retry_retained_metrics():
    """Grader-only retries with tokens but no cost keep the agent's partial subtotal."""
    from ge_api.services.public_run_labels import cost_label
    from ge_api.services.retained_metrics import retained_metrics_read
    from ge_api.services.run_groups import (
        RetainedJobProjection,
        _agent_metric_jobs,
        _cost_usd,
    )

    group, task, source, retry = (uuid4() for _ in range(4))
    agent_row = RetainedJobProjection(
        group,
        task,
        source,
        0.75,
        None,
        None,
        None,
        partial_trial_cost=True,
        retained_metrics=None,
    )
    retry_tokens = summarize_trajectories(
        [{}] * 2, [{"total_prompt_tokens": 10}, {"total_prompt_tokens": 20}]
    )
    retry_row = RetainedJobProjection(
        group,
        task,
        retry,
        None,
        None,
        None,
        None,
        retained_metrics=retry_tokens,
        source_agent_job_id=source,
    )

    normalized = _agent_metric_jobs([agent_row, retry_row])
    [combined] = normalized
    summary = retained_metrics_read(combine_summaries([combined.retained_metrics]))
    usage = SimpleNamespace(cost_usd=_cost_usd(normalized), retained_metrics=summary)

    assert usage.cost_usd is None
    assert combined.retained_metrics["known_prompt_tokens"] == 30
    assert cost_label(usage) == "$0.7500 recorded · partial"


@pytest.mark.parametrize(
    "complete_first", [False, True], ids=["partial-first", "complete-first"]
)
def test_group_complete_receipt_replaces_partial_summary_in_either_order(
    complete_first: bool,
):
    """A complete receipt wins over a partial source summary in both row orders."""
    from ge_api.services.public_run_labels import cost_label
    from ge_api.services.retained_metrics import retained_metrics_read
    from ge_api.services.run_groups import (
        RetainedJobProjection,
        _agent_metric_jobs,
        _cost_usd,
    )

    group, task, source, retry = (uuid4() for _ in range(4))
    partial_metrics = summarize_trajectories(
        [{}, {}], [{"total_prompt_tokens": 10, "cost_usd": 0.25}, {}]
    )
    complete_metrics_doc = summarize_trajectories(
        [{}, {}],
        [
            {"total_prompt_tokens": 10, "cost_usd": 0.25},
            {"total_prompt_tokens": 20, "cost_usd": 0.50},
        ],
    )
    partial_row = RetainedJobProjection(
        group,
        task,
        source,
        0.25,
        None,
        None,
        None,
        partial_trial_cost=True,
        retained_metrics=partial_metrics,
    )
    complete_row = RetainedJobProjection(
        group,
        task,
        retry,
        0.75,
        None,
        None,
        None,
        partial_trial_cost=False,
        retained_metrics=complete_metrics_doc,
        source_agent_job_id=source,
    )

    rows = (
        [complete_row, partial_row] if complete_first else [partial_row, complete_row]
    )
    normalized = _agent_metric_jobs(rows)
    [combined] = normalized
    summary = retained_metrics_read(combine_summaries([combined.retained_metrics]))
    usage = SimpleNamespace(cost_usd=_cost_usd(normalized), retained_metrics=summary)

    assert usage.cost_usd == 0.75
    assert combined.retained_metrics["known_prompt_tokens"] == 30
    assert cost_label(usage) == "$0.75"
