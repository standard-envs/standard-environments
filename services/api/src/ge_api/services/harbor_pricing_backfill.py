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

from ge_api.db.tables import Trial
from ge_api.services.cost_metrics_backfill import sync_cost_attribution
from ge_api.services.payload_patch import patch_payload
from ge_core.harbor.trajectory_metrics import (
    RETAINED_METRICS_KEY,
    with_measured_trial_cost,
)
from ge_core.models.trial import CostMeasurementSource

#: Agents whose Harbor adapter prices aggregate tokens, with that adapter's slug
#: decorations; codex prices each API call against tiered rates, so it is not here.
AGGREGATE_PRICED_AGENTS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {"antigravity-cli": PRICING_DECORATIONS, "gemini-cli": ()}
)


def fetch_runner_price_map() -> dict[str, Any]:
    """LiteLLM's published price map, the one Harbor loads at import on a Batch runner;
    GE's own imports use the bundled copy, which lacks newer models."""
    # Not pinned or digest-checked by design: every Batch run's Harbor loads this same
    # map unverified to price itself, and new rates must apply without a GE release.
    # Operators preview with --dry-run before writing.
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
    summaries_repaired: int = 0


async def _stamp_summary(session: AsyncSession, trial: Trial) -> None:
    """Record the trial's cost in its usage summary, as ingestion does, so readers
    that trust the summary see the same cost as the trial row."""
    # Review finding shown invalid: an admin repair run on demand, and no measured run
    # shows one UPDATE per stale trial costing more than a flush (Evidence 4 to 6).
    summary = trial.harbor_payload.get(RETAINED_METRICS_KEY)
    if isinstance(summary, dict) and trial.cost_usd is not None:
        stamped = with_measured_trial_cost(summary, trial.cost_usd)
        await patch_payload(session, trial, {RETAINED_METRICS_KEY: stamped})


async def _repair_stale_summaries(
    session: AsyncSession, agent_name: str, *, dry_run: bool, limit: int | None
) -> int:
    """Stamp costs this backfill wrote before it kept summaries in step; ingestion
    always stamps its own, so only those trials still read as unpriced or partial."""
    summary = Trial.harbor_payload[RETAINED_METRICS_KEY]
    stale = list(
        await session.scalars(
            sa.select(Trial)
            .where(
                Trial.agent_name == agent_name,
                Trial.cost_measurement_source == CostMeasurementSource.HARBOR_CONTEXT,
                Trial.cost_usd > 0,
                sa.func.jsonb_typeof(summary) == "object",
                sa.or_(
                    summary["known_cost_usd"].astext.is_(None),
                    summary["cost_usd_covered_trajectories"].astext.is_distinct_from(
                        summary["total_trajectories"].astext
                    ),
                ),
            )
            .order_by(Trial.ingested_at, Trial.trial_id)
            .limit(limit)
        )
    )
    if not dry_run:
        for trial in stale:
            await _stamp_summary(session, trial)
    return len(stale)


async def backfill_harbor_pricing(
    session: AsyncSession,
    *,
    agent_name: str,
    price_map: Mapping[str, Any],
    dry_run: bool = False,
    limit: int | None = None,
) -> HarborPricingBackfillReport:
    """Repair stale summaries, then give uncosted trials with tokens their Harbor
    adapter's cost (`harbor_context`), changing at most `limit` trials in all."""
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
    report = HarborPricingBackfillReport(
        summaries_repaired=await _repair_stale_summaries(
            session, agent_name, dry_run=dry_run, limit=limit
        )
    )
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
        # The limit counts changed trials (repairs first), so unpriceable rows never
        # fill the window.
        changed = report.summaries_repaired + report.would_update + report.updated
        if limit is not None and changed >= limit:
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
        await _stamp_summary(session, trial)
        await sync_cost_attribution(session, trial)
        report.updated += 1
    return report
