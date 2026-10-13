"""Rate retained usage against frozen prices or explicitly current catalog prices."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobGatewayRoute, JobModelRoute, JobModelTarget
from ge_core.adapters.model_catalogs import ModelCatalogService
from ge_core.harbor.trajectory_metrics import (
    MAX_METRIC_COUNT,
    combine_summaries,
    metric_number,
)
from ge_core.ports.model_gateway import FreshnessRequirement, ModelCatalog

if TYPE_CHECKING:
    from ge_api.schemas import RetainedMetricsRead


def canonical_model(value: str | None) -> str | None:
    """Remove a routing prefix while preserving the provider's full model identity."""
    if value is None:
        return None
    return value.removeprefix("openrouter/")


async def estimate_retained_cost(
    session: AsyncSession,
    job_id: UUID | None,
    harness: str,
    model: str | None,
    summary: Mapping[str, Any] | None,
    catalogs: ModelCatalogService | None = None,
    catalog_cache: dict[str, ModelCatalog | None] | None = None,
    *,
    provider: str | None = None,
) -> dict[str, Any] | None:
    """Keep measurements, then frozen rates, then current advertised rates."""
    if summary is None:
        return None
    result = dict(summary)
    if job_id is None or (
        result.get("total_trajectories")
        and result.get("cost_usd_covered_trajectories")
        == result.get("total_trajectories")
    ):
        return result
    targets = list(
        await session.scalars(
            sa.select(JobModelTarget)
            .join(JobModelRoute)
            .where(
                JobModelRoute.job_id == job_id, JobModelTarget.harness_name == harness
            )
        )
    )
    route = await session.get(JobGatewayRoute, job_id)
    prices: dict[str, tuple[Any, Any, Any, Any]] = {}
    current_sources: dict[str, dict[str, Any]] = {}
    observed = {target.price_observed_at.isoformat() for target in targets}
    for target in targets:
        prices[
            canonical_model(target.harbor_model_name) or target.provider_model_id
        ] = (
            target.input_usd_per_token,
            target.output_usd_per_token,
            target.input_cache_read_usd_per_token,
            target.input_cache_write_usd_per_token,
        )
    if (
        route is not None
        and route.input_cost_per_token is not None
        and route.output_cost_per_token is not None
    ):
        if route.catalog_observed_at is not None:
            observed.add(route.catalog_observed_at.isoformat())
        price = (
            route.input_cost_per_token,
            route.output_cost_per_token,
            route.cache_read_input_token_cost,
            route.cache_creation_input_token_cost,
        )
        for name in (route.model, route.deployment_alias, route.upstream_model):
            if name is not None:
                prices[canonical_model(name) or name] = price
    if catalogs is not None:
        requested = {
            (
                trajectory.get("model_name") or model,
                trajectory.get("model_provider") or provider,
            )
            for trajectory in result.get("trajectories", [])
            if metric_number(
                trajectory.get("metrics", {}).get("total_prompt_tokens"), count=True
            )
            is not None
            and metric_number(
                trajectory.get("metrics", {}).get("total_completion_tokens"), count=True
            )
            is not None
            and metric_number(trajectory.get("metrics", {}).get("total_cost_usd"))
            is None
        }
        for name, recorded_provider in sorted(
            (
                (name, recorded_provider)
                for name, recorded_provider in requested
                if isinstance(name, str)
            ),
            key=lambda value: (value[0], value[1] or ""),
        ):
            selected = canonical_model(name) or name
            if selected in prices:
                continue
            prefix = name.partition("/")[0]
            providers = [
                provider
                for provider in catalogs.providers.values()
                if provider.id == prefix or provider.harbor_model_prefix == prefix
            ]
            direct = [entry for entry in providers if entry.id == prefix]
            providers = direct or providers
            if canonical_model(name) == name and isinstance(recorded_provider, str):
                recorded = [
                    entry
                    for entry in catalogs.providers.values()
                    if entry.id == recorded_provider
                    or entry.harbor_model_prefix == recorded_provider
                ]
                providers = recorded or providers
            if len(providers) != 1:
                continue
            provider_id = providers[0].id
            if catalog_cache is None:
                catalog_cache = {}
            if provider_id not in catalog_cache:
                try:
                    async with asyncio.timeout(5):
                        catalog_cache[provider_id] = await catalogs.catalog(
                            provider_id,
                            freshness=FreshnessRequirement.DISPLAY_ALLOW_STALE,
                        )
                except Exception:  # noqa: BLE001 -- optional pricing must not fail ingestion
                    catalog_cache[provider_id] = None
            catalog = catalog_cache[provider_id]
            if catalog is None:
                continue
            matching = [
                entry
                for entry in catalog.models
                if entry.price is not None
                and canonical_model(entry.harbor_model_name) == selected
            ]
            if len(matching) != 1:
                continue
            advertised_price = matching[0].price
            assert advertised_price is not None
            prices[selected] = (
                advertised_price.input_usd_per_token,
                advertised_price.output_usd_per_token,
                advertised_price.input_cache_read_usd_per_token,
                advertised_price.input_cache_write_usd_per_token,
            )
            current_sources[selected] = {
                "model_name": name,
                "source": catalog.endpoint,
                "freshness": catalog.freshness.value,
                "observed_at": advertised_price.observed_at.isoformat(),
                "input_usd_per_token": str(advertised_price.input_usd_per_token),
                "output_usd_per_token": str(advertised_price.output_usd_per_token),
                "cache_read_usd_per_token": str(
                    advertised_price.input_cache_read_usd_per_token
                )
                if advertised_price.input_cache_read_usd_per_token is not None
                else None,
                "cache_write_usd_per_token": str(
                    advertised_price.input_cache_write_usd_per_token
                )
                if advertised_price.input_cache_write_usd_per_token is not None
                else None,
            }
    costs: list[Decimal] = []
    estimated = False
    used_current: dict[str, dict[str, Any]] = {}
    used_harness = False
    used_frozen = False
    for trajectory in result.get("trajectories", []):
        metrics = trajectory.get("metrics", {})
        measured = metric_number(metrics.get("total_cost_usd"))
        if measured is not None:
            costs.append(Decimal(str(measured)))
            continue
        selected_key = canonical_model(trajectory.get("model_name") or model)
        # A different recorded model cannot borrow the trial model's frozen rate.
        # test_unknown_model_pricing_cannot_borrow_another_models_rate pins this.
        rates = prices.get(selected_key or "")
        prompt = metric_number(metrics.get("total_prompt_tokens"), count=True)
        completion = metric_number(metrics.get("total_completion_tokens"), count=True)
        if rates is None or prompt is None or completion is None:
            harness_estimate = metric_number(metrics.get("estimated_cost_usd"))
            if harness_estimate is not None:
                costs.append(Decimal(str(harness_estimate)))
                estimated = used_harness = True
            continue
        input_rate, output_rate, cache_rate, write_rate = rates
        cache = metric_number(metrics.get("total_cached_tokens"), count=True) or 0
        extra = metrics.get("extra")
        if isinstance(extra, Mapping) and extra.get(
            "cache_write_input_tokens_incomplete"
        ):
            continue
        write = (
            metric_number(
                extra.get("total_cache_write_input_tokens")
                if "total_cache_write_input_tokens" in extra
                else extra.get("total_cache_creation_input_tokens"),
                count=True,
            )
            if isinstance(extra, Mapping)
            else None
        )
        write = write or 0
        if cache + write > prompt:
            continue
        input_rate, output_rate = Decimal(str(input_rate)), Decimal(str(output_rate))
        amount = (
            Decimal(prompt - cache - write) * input_rate
            + Decimal(cache)
            * (Decimal(str(cache_rate)) if cache_rate is not None else input_rate)
            + Decimal(write)
            * (Decimal(str(write_rate)) if write_rate is not None else input_rate)
            + Decimal(completion) * output_rate
        )
        if not amount.is_finite() or amount < 0:
            continue
        costs.append(amount)
        estimated = True
        if selected_key in current_sources:
            used_current[selected_key] = current_sources[selected_key]
        else:
            used_frozen = True
    if estimated:
        result["estimated_cost_usd"] = metric_number(float(sum(costs)))
        result["estimated_trajectories"] = (
            len(costs) if result["estimated_cost_usd"] is not None else 0
        )
        observed_text = ", ".join(sorted(observed)) or "not recorded"
        basis = (
            f"Frozen catalog token rates (observed {observed_text})"
            if not used_current
            else "; ".join(
                f"Current advertised catalog API token rates from {source['source']} "
                f"(observed {source['observed_at']}; {source['freshness']})"
                for source in used_current.values()
            )
        )
        if used_current and used_frozen:
            basis = f"Frozen catalog token rates (observed {observed_text}); {basis}"
        if used_harness:
            harness_basis = (
                "Harness token price estimate (price observation not recorded)"
            )
            basis = (
                f"{basis}; {harness_basis}"
                if used_current or used_frozen
                else harness_basis
            )
        result["pricing_basis"] = f"{basis}; context tiers and non-token fees excluded"
        result["pricing_sources"] = list(used_current.values())
    if not estimated and result.get("known_prompt_tokens"):
        result["pricing_basis"] = (
            "No matching frozen or current advertised catalog price for retained usage"
        )
    return result


def combine_trial_summaries(
    summaries: Sequence[Mapping[str, Any] | None], expected: int | None
) -> dict[str, Any] | None:
    """Keep known Trial subtotals without claiming an incomplete Job inventory."""
    values = [
        summary
        if isinstance(summary, Mapping)
        else {"missing_trajectory_inventory": True}
        for summary in summaries
    ]
    if len(summaries) != expected:
        values.append({"missing_trajectory_inventory": True})
    return combine_summaries(values)


def _retained_count(expression: Any) -> Any:
    """Validate stored count text before any numeric cast can overflow or fail."""
    numeric = sa.case(
        (expression.op("~")(r"^[0-9]{1,19}$"), sa.cast(expression, sa.Numeric()))
    )
    return sa.case((numeric <= MAX_METRIC_COUNT, numeric))


def _count_sum(expression: Any) -> Any:
    """Keep PostgreSQL's arbitrary-precision sum inside the persisted count range."""
    total = sa.func.sum(expression)
    return sa.case((total <= MAX_METRIC_COUNT, sa.cast(total, sa.BigInteger)))


def retained_metric_columns(eligible: Any) -> list[Any]:
    """Aggregate coverage from the agent trials supplying the round totals."""
    fields = (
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
    )
    estimates = sa.cast(
        eligible.c.retained_metrics["estimated_cost_usd"].astext, sa.Float
    )
    known_cost = sa.cast(eligible.c.retained_metrics["known_cost_usd"].astext, sa.Float)
    has_estimate = sa.func.count().filter(estimates.is_not(None)) > 0
    expressions = {
        "estimated_cost_usd": sa.case(
            (
                has_estimate,
                sa.func.sum(
                    sa.func.coalesce(estimates, known_cost, eligible.c.cost_usd)
                ),
            )
        ),
        "estimated_trajectories": sa.case(
            (
                has_estimate,
                _count_sum(
                    sa.case(
                        (
                            estimates.is_not(None),
                            _retained_count(
                                eligible.c.retained_metrics[
                                    "estimated_trajectories"
                                ].astext
                            ),
                        ),
                        else_=_retained_count(
                            eligible.c.retained_metrics[
                                "cost_usd_covered_trajectories"
                            ].astext
                        ),
                    )
                ),
            )
        ),
    }
    numeric_type: sa.types.TypeEngine[Any] = sa.Float()
    counts = {
        field: _retained_count(eligible.c.retained_metrics[field].astext)
        for field in fields
        if not field.endswith("usd")
    }
    for field in ("prompt_tokens", "cached_tokens", "completion_tokens"):
        coverage = f"{field}_covered_trajectories"
        counts[coverage] = sa.case(
            (counts[f"known_{field}"].is_not(None), counts[coverage])
        )
    for field in ("prompt_tokens", "cached_tokens", "completion_tokens"):
        coverage = f"{field}_covered_trajectories"
        expressions[coverage] = sa.case(
            (
                sa.func.sum(counts[f"known_{field}"]) <= MAX_METRIC_COUNT,
                _count_sum(counts[coverage]),
            ),
            else_=0,
        )
    return [
        *[
            (
                expressions[field]
                if field in expressions
                else (
                    sa.func.sum(
                        sa.cast(eligible.c.retained_metrics[field].astext, numeric_type)
                    )
                    if field.endswith("usd")
                    else _count_sum(counts[field])
                )
            ).label(f"retained_{field}")
            for field in fields
        ],
        sa.func.string_agg(
            sa.distinct(eligible.c.retained_metrics["pricing_basis"].astext), "; "
        ).label("retained_pricing_basis"),
        sa.case(
            (
                sa.func.bool_or(
                    eligible.c.retained_metrics["recorded_cost_scope"].astext == "job"
                ),
                "job",
            )
        ).label("retained_recorded_cost_scope"),
        (
            sa.or_(
                sa.func.count(counts["total_trajectories"]) < sa.func.count(),
                sa.func.sum(counts["total_trajectories"]) > MAX_METRIC_COUNT,
            )
        ).label("retained_missing_trajectory_inventory"),
    ]


def retained_metrics_from_row(row: Mapping[Any, Any]) -> RetainedMetricsRead | None:
    """Project a round's known subtotals, leaving missing trajectory evidence absent."""
    fields = {
        key.removeprefix("retained_"): value
        for key, value in row.items()
        if key.startswith("retained_")
    }
    if not fields.get("total_trajectories"):
        return None
    for key in fields:
        if key.endswith("trajectories"):
            fields[key] = int(fields[key] or 0)
    fields["pricing_basis"] = row.get("retained_pricing_basis")
    return retained_metrics_read(fields)


def retained_metrics_read(
    value: Mapping[str, Any] | None,
) -> RetainedMetricsRead | None:
    """Validate the shared public projection at the schema boundary."""
    from ge_api.schemas import RetainedMetricsRead

    return RetainedMetricsRead.model_validate(value) if value is not None else None
