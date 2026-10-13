"""Rate retained usage against immutable model prices admitted for its job."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobGatewayRoute, JobModelRoute, JobModelTarget
from ge_core.harbor.trajectory_metrics import metric_number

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
) -> dict[str, Any] | None:
    """Keep explicit measurements; price missing costs from the job's frozen DB rows."""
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
    costs: list[Decimal] = []
    estimated = False
    for trajectory in result.get("trajectories", []):
        metrics = trajectory.get("metrics", {})
        measured = metric_number(metrics.get("total_cost_usd"))
        if measured is not None:
            costs.append(Decimal(str(measured)))
            continue
        selected = canonical_model(trajectory.get("model_name") or model)
        rates = prices.get(selected or "")
        prompt = metric_number(metrics.get("total_prompt_tokens"), count=True)
        completion = metric_number(metrics.get("total_completion_tokens"), count=True)
        if rates is None or prompt is None or completion is None:
            continue
        input_rate, output_rate, cache_rate, write_rate = rates
        cache = metric_number(metrics.get("total_cached_tokens"), count=True) or 0
        extra = metrics.get("extra")
        write = (
            metric_number(extra.get("total_cache_write_input_tokens"), count=True)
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
    if estimated:
        result["estimated_cost_usd"] = float(sum(costs))
        result["estimated_trajectories"] = len(costs)
        observed_text = ", ".join(sorted(observed)) or "not recorded"
        result["pricing_basis"] = (
            f"Frozen catalog token rates (observed {observed_text}); "
            "context tiers and non-token fees excluded"
        )
    if not estimated and result.get("known_prompt_tokens"):
        result["pricing_basis"] = (
            "No matching frozen catalog price for the retained usage"
        )
    return result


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
                sa.func.sum(
                    sa.case(
                        (
                            estimates.is_not(None),
                            sa.cast(
                                eligible.c.retained_metrics[
                                    "estimated_trajectories"
                                ].astext,
                                sa.BigInteger,
                            ),
                        ),
                        else_=sa.cast(
                            eligible.c.retained_metrics[
                                "cost_usd_covered_trajectories"
                            ].astext,
                            sa.BigInteger,
                        ),
                    )
                ),
            )
        ),
    }
    numeric_type: sa.types.TypeEngine[Any] = sa.Float()
    count_type: sa.types.TypeEngine[Any] = sa.BigInteger()
    return [
        *[
            (
                expressions[field]
                if field in expressions
                else sa.func.sum(
                    sa.cast(
                        eligible.c.retained_metrics[field].astext,
                        numeric_type if field.endswith("usd") else count_type,
                    )
                )
            ).label(f"retained_{field}")
            for field in fields
        ],
        sa.func.string_agg(
            sa.distinct(eligible.c.retained_metrics["pricing_basis"].astext), "; "
        ).label("retained_pricing_basis"),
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
