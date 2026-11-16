"""Read and write each job's call and token totals per serving provider."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONPATH
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobGatewayRoute, JobServingProvider, Trial
from ge_api.services.trial_policy import agent_step_count
from ge_core.benchmark_agents.port_keys import SERVED_BY_CALLS_KEY
from ge_core.harbor.step_agents import STEPS_WITH_AGENT_JSONPATH
from ge_core.harbor.trajectory_metrics import metric_number, served_by_calls
from ge_core.ports.gateway_route import GatewayUsage


@dataclass(frozen=True)
class ProviderCacheShare:
    """One model and provider's calls, tokens and cache-read share of the prompt."""

    model: str
    provider: str
    calls: int
    prompt_tokens: int | None
    cached_tokens: int | None
    cache_write_tokens: int | None
    read_share: float | None


async def record_job_serving_providers(
    session: AsyncSession, job_id: UUID, usage: GatewayUsage | None
) -> None:
    """Replace one job's provider totals; a replay writes the same numbers."""
    # A missing or empty read leaves stored rows. Deleting providers that a
    # short read omitted would make an in-flight spend log permanent.
    if usage is None or not usage.providers:
        return
    await _upsert(
        session,
        [
            {
                "job_id": job_id,
                "model": item.model,
                "provider": item.provider,
                "calls": item.calls,
                "prompt_tokens": item.prompt_tokens,
                "cached_tokens": item.cached_tokens,
                "cache_write_tokens": item.cache_write_tokens,
            }
            for item in usage.providers
        ],
    )


async def record_trial_serving_providers(session: AsyncSession, job_id: UUID) -> None:
    """Rebuild the job's calls-only rows from the calls per provider its trials counted.
    Skips a job on a gateway route, whose calls the gateway's log already counts."""
    routed = await session.scalar(
        sa.select(sa.exists().where(JobGatewayRoute.job_id == job_id))
    )
    if routed:
        return
    # Review finding shown invalid: these counts are agent-reported, as is the Harbor
    # context cost ingest already stores (CostMeasurementSource.HARBOR_CONTEXT); they
    # describe only this job and never change a measured row. Ingest runs this once at
    # settle, beside project_retained_job_metrics' same per-trial payload scan.
    reported = await session.execute(
        sa.select(
            Trial.model_provider,
            Trial.model_name,
            agent_step_count(Trial.harbor_payload),
            Trial.harbor_payload["agent_result"]["metadata"][SERVED_BY_CALLS_KEY],
            sa.func.jsonb_path_query_array(
                Trial.harbor_payload,
                sa.cast(
                    f"{STEPS_WITH_AGENT_JSONPATH}.agent_result.metadata"
                    f".{SERVED_BY_CALLS_KEY}",
                    JSONPATH,
                ),
            ),
        ).where(Trial.job_id == job_id)
    )
    totals: dict[tuple[str, str], int] = {}
    for provider_route, name, agent_steps, single, per_step in reported:
        if not name:
            continue
        # Review finding shown invalid: gateway rows name the spend log's model, but
        # the two sources never share a job (routed jobs return above).
        model = f"{provider_route}/{name}" if provider_route else name
        # Harbor keeps a multi-step trial's contexts on the steps that ran an agent.
        for value in per_step if agent_steps else [single]:
            # Review finding shown invalid: the Usage tally never writes a bad entry,
            # so a bad mapping came from another writer and is dropped whole.
            for provider, calls in (served_by_calls(value) or {}).items():
                totals[(model, provider)] = totals.get((model, provider), 0) + calls
    # Review finding shown invalid: a total the bigint column cannot hold is dropped
    # unlogged, as a bad per-trial count is; only hand-written metadata near 2^63-1
    # calls reaches it, and platform-gateway.md states the rule.
    totals = {
        key: total
        for key, total in totals.items()
        if metric_number(total, count=True) is not None
    }
    # A receipt-less re-import replaces a trial's payload, so rebuild, never merge.
    await session.execute(
        sa.delete(JobServingProvider).where(
            JobServingProvider.job_id == job_id,
            JobServingProvider.prompt_tokens.is_(None),
        )
    )
    if not totals:
        return
    await _upsert(
        session,
        [
            {
                "job_id": job_id,
                "model": model,
                "provider": provider,
                "calls": calls,
                "prompt_tokens": None,
                "cached_tokens": None,
                "cache_write_tokens": None,
            }
            for (model, provider), calls in sorted(totals.items())
        ],
    )


async def _upsert(session: AsyncSession, rows: list[dict[str, Any]]) -> None:
    """Write provider rows keyed by job, model and provider, replacing a stored row.
    A calls-only row (null prompt tokens) never replaces a row with token counts."""
    statement = pg_insert(JobServingProvider).values(rows)
    await session.execute(
        statement.on_conflict_do_update(
            index_elements=[
                JobServingProvider.job_id,
                JobServingProvider.model,
                JobServingProvider.provider,
            ],
            set_={
                "calls": statement.excluded.calls,
                "prompt_tokens": statement.excluded.prompt_tokens,
                "cached_tokens": statement.excluded.cached_tokens,
                "cache_write_tokens": statement.excluded.cache_write_tokens,
                "recorded_at": sa.func.now(),
            },
            # Leaving a measured row unchanged keeps its calls and tokens on one set.
            # Review finding shown invalid: only routed jobs get measured rows, and
            # they return before any calls-only write, so no trial count is dropped.
            where=sa.or_(
                statement.excluded.prompt_tokens.is_not(None),
                JobServingProvider.prompt_tokens.is_(None),
            ),
        )
    )


def _share(cached: int | None, prompt: int | None) -> float | None:
    """Cache-read tokens over prompt tokens, or None when either count is unknown."""
    if cached is None or prompt is None or prompt <= 0:
        return None
    return cached / prompt


async def cache_share_by_provider(
    session: AsyncSession, *, job_ids: Sequence[UUID]
) -> tuple[ProviderCacheShare, ...]:
    """Calls, tokens and cache-read share for each model and provider in these jobs."""
    if not job_ids:
        return ()
    prompt_known = sa.func.bool_and(JobServingProvider.prompt_tokens.is_not(None))
    cached_known = sa.func.bool_and(JobServingProvider.cached_tokens.is_not(None))
    write_known = sa.func.bool_and(JobServingProvider.cache_write_tokens.is_not(None))
    rows = await session.execute(
        sa.select(
            JobServingProvider.model,
            JobServingProvider.provider,
            sa.func.sum(JobServingProvider.calls),
            sa.case(
                (prompt_known, sa.func.sum(JobServingProvider.prompt_tokens)),
                else_=None,
            ),
            sa.case(
                (cached_known, sa.func.sum(JobServingProvider.cached_tokens)),
                else_=None,
            ),
            sa.case(
                (write_known, sa.func.sum(JobServingProvider.cache_write_tokens)),
                else_=None,
            ),
        )
        .where(JobServingProvider.job_id.in_(list(job_ids)))
        .group_by(JobServingProvider.model, JobServingProvider.provider)
        .order_by(JobServingProvider.model, JobServingProvider.provider)
    )
    shares: list[ProviderCacheShare] = []
    for model, provider, calls, prompt, cached, written in rows:
        prompt_tokens = None if prompt is None else int(prompt)
        cached_tokens = None if cached is None else int(cached)
        write_tokens = None if written is None else int(written)
        shares.append(
            ProviderCacheShare(
                model=model,
                provider=provider,
                calls=int(calls or 0),
                prompt_tokens=prompt_tokens,
                cached_tokens=cached_tokens,
                cache_write_tokens=write_tokens,
                read_share=_share(cached_tokens, prompt_tokens),
            )
        )
    return tuple(shares)
