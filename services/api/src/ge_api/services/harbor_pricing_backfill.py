"""Price stored token counts for trials whose Harbor adapter recorded no cost."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

# isort: off
# First, so LiteLLM's no-dotenv, offline-map policy precedes LiteLLM and Harbor imports.
from ge_core.live.cost import litellm

# isort: on
import httpx
import sqlalchemy as sa
from harbor.agents.installed.antigravity_cli import PRICING_DECORATIONS
from harbor.utils.litellm_pricing import aggregate_cost_usd
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import CostAttribution, Trial
from ge_core.models.trial import CostMeasurementSource

#: Agents whose Harbor adapter prices aggregate tokens, with that adapter's slug
#: decorations; codex prices each API call against tiered rates, so it is not here.
AGGREGATE_PRICED_AGENTS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {"antigravity-cli": PRICING_DECORATIONS, "gemini-cli": ()}
)


def fetch_runner_price_map() -> dict[str, Any]:
    """LiteLLM's published price map, the one Harbor loads at import on a Batch runner;
    GE's own imports use the bundled copy, which lacks newer models."""
    response = httpx.get(litellm.model_cost_map_url, timeout=30)
    response.raise_for_status()
    return dict(response.json())


@dataclass(slots=True)
class HarborPricingBackfillReport:
    """Counts from one pricing backfill pass over an agent's uncosted trials."""

    scanned: int = 0
    would_update: int = 0
    updated: int = 0
    skipped_unpriced: int = 0


async def backfill_harbor_pricing(
    session: AsyncSession,
    *,
    agent_name: str,
    price_map: Mapping[str, Any],
    dry_run: bool = False,
    limit: int | None = None,
) -> HarborPricingBackfillReport:
    """Give up to `limit` uncosted trials with tokens their Harbor adapter's cost,
    labelled `harbor_context`; unpriced models stay empty."""
    decorations = AGGREGATE_PRICED_AGENTS[agent_name]
    statement = (
        sa.select(Trial)
        .where(
            Trial.agent_name == agent_name,
            Trial.cost_usd.is_(None),
            Trial.model_name.is_not(None),
            Trial.n_input_tokens.is_not(None),
            Trial.n_output_tokens.is_not(None),
            # Zero tokens: the agent never ran; a priced $0 would invent a measurement.
            Trial.n_input_tokens + Trial.n_output_tokens > 0,
        )
        .order_by(Trial.ingested_at, Trial.trial_id)
    )
    trials = list(await session.scalars(statement))
    report = HarborPricingBackfillReport()
    published = {**litellm.model_cost, **price_map}

    def price(trial: Trial) -> float | None:
        """The trial's cost at published rates; the swap never spans an await."""
        bundled = litellm.model_cost
        litellm.model_cost = published
        try:
            return aggregate_cost_usd(
                trial.model_name,
                trial.n_input_tokens,
                trial.n_output_tokens,
                trial.n_cache_tokens,
                decorations,
            )
        finally:
            litellm.model_cost = bundled

    for trial in trials:
        # The limit counts priced trials, so unpriceable rows never fill the window.
        if limit is not None and report.would_update + report.updated >= limit:
            break
        report.scanned += 1
        cost = price(trial)
        # A zero-rate entry is no price: ingestion nulls a $0 harbor_context cost too.
        if not cost:
            report.skipped_unpriced += 1
            continue
        if dry_run:
            report.would_update += 1
            continue
        trial.cost_usd = cost
        trial.cost_measurement_source = CostMeasurementSource.HARBOR_CONTEXT
        attribution = await session.get(CostAttribution, trial.trial_id)
        if attribution is None:
            attribution = CostAttribution(
                trial_id=trial.trial_id,
                job_id=trial.job_id,
                user_id=trial.submitted_by,
                model_name=trial.model_name,
                credential_source=trial.credential_source,
            )
            session.add(attribution)
        attribution.cost_usd = cost
        attribution.n_input_tokens = trial.n_input_tokens
        attribution.n_cache_tokens = trial.n_cache_tokens
        attribution.n_output_tokens = trial.n_output_tokens
        attribution.cost_measurement_source = CostMeasurementSource.HARBOR_CONTEXT
        report.updated += 1
    return report
