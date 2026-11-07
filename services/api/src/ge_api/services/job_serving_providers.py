"""Read and replace the serving provider totals a gateway job settled."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobServingProvider
from ge_core.ports.gateway_route import GatewayUsage


@dataclass(frozen=True)
class ProviderCacheShare:
    """One model and provider's calls, tokens and cache-read share of the prompt."""

    model: str
    provider: str
    calls: int
    prompt_tokens: int
    cached_tokens: int | None
    cache_write_tokens: int | None
    read_share: float | None


async def record_job_serving_providers(
    session: AsyncSession, job_id: UUID, usage: GatewayUsage | None
) -> None:
    """Replace one job's provider totals; a replay writes the same numbers."""
    # Review 2026-11-07: a missing or empty read leaves stored rows. Deleting
    # providers absent from a short read would make an in-flight spend log
    # permanent. The upsert replaces numbers for providers the read returned.
    if usage is None or not usage.providers:
        return
    statement = pg_insert(JobServingProvider).values(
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
        ]
    )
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
        )
    )


def _share(cached: int | None, prompt: int) -> float | None:
    """Cache-read tokens over prompt tokens, or None when the read count is unknown."""
    if cached is None or prompt <= 0:
        return None
    return cached / prompt


async def cache_share_by_provider(
    session: AsyncSession, *, job_ids: Sequence[UUID]
) -> tuple[ProviderCacheShare, ...]:
    """Calls, tokens and cache-read share for each model and provider in these jobs."""
    if not job_ids:
        return ()
    cached_known = sa.func.bool_and(JobServingProvider.cached_tokens.is_not(None))
    write_known = sa.func.bool_and(JobServingProvider.cache_write_tokens.is_not(None))
    rows = await session.execute(
        sa.select(
            JobServingProvider.model,
            JobServingProvider.provider,
            sa.func.sum(JobServingProvider.calls),
            sa.func.sum(JobServingProvider.prompt_tokens),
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
        prompt_tokens = int(prompt or 0)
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
