"""Publishing a custom benchmark: an admin opens it to every signed-in account, and
the approval of an owner's request will call the same function."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    CustomBenchmark,
    LeaderboardModelSettings,
    PublicBenchmark,
)
from ge_api.services.analyze_rebuild import request_rebuilds
from ge_api.services.benchmark_sharing import require_approved_members
from ge_api.services.custom_benchmarks import (
    CustomBenchmarkConflict,
    CustomBenchmarkNotFound,
    close_listing,
    load_owned,
    require_live,
)
from ge_api.services.task_access import is_published
from ge_api.services.task_share_invalidation import invalidate_all_share_authorization
from ge_core.ports.identity import Principal


async def set_published(
    session: AsyncSession, principal: Principal, benchmark_id: UUID, *, published: bool
) -> CustomBenchmark:
    """Publish a live benchmark with no unapproved generated member, or unpublish it;
    asking for the state it already has changes nothing."""
    if not principal.is_admin:
        raise CustomBenchmarkNotFound(f"no custom benchmark {benchmark_id}")
    benchmark = await load_owned(session, principal, benchmark_id, for_update=True)
    if published == is_published(benchmark):
        return benchmark
    if published:
        require_live(benchmark)
        await require_approved_members(session, benchmark_id)
        benchmark.visibility = "public"
        benchmark.published_at = datetime.now(UTC)
        benchmark.published_by = principal.user_id
    else:
        benchmark.visibility = "private"
        benchmark.published_at = None
        benchmark.published_by = None
        await close_listing(session, benchmark_id)
    await session.flush()
    await invalidate_all_share_authorization(session)
    return benchmark


async def set_listed(
    session: AsyncSession, principal: Principal, benchmark_id: UUID, *, listed: bool
) -> CustomBenchmark:
    """List a published benchmark on the public site, or take it off; one is listed at
    a time, and pressing List again changes nothing but asks for another refresh."""
    if not principal.is_admin:
        raise CustomBenchmarkNotFound(f"no custom benchmark {benchmark_id}")
    benchmark = await load_owned(session, principal, benchmark_id, for_update=True)
    if not listed:
        await close_listing(session, benchmark_id)
        return benchmark
    current = (
        await session.execute(
            sa.select(CustomBenchmark.benchmark_id, CustomBenchmark.name).join(
                PublicBenchmark,
                PublicBenchmark.benchmark_id == CustomBenchmark.benchmark_id,
            )
        )
    ).one_or_none()
    if current is not None:
        if current.benchmark_id == benchmark_id:
            request_rebuilds(session, [("benchmark", benchmark_id)])
            return benchmark
        raise CustomBenchmarkConflict(
            f"{current.name} is on the public site; take it off first"
        )
    require_live(benchmark)
    if not is_published(benchmark):
        raise CustomBenchmarkConflict("publish this benchmark before listing it")
    settings_id = await session.scalar(
        sa.select(LeaderboardModelSettings.id).where(
            LeaderboardModelSettings.custom_benchmark_id == benchmark_id
        )
    )
    if settings_id is None:
        raise CustomBenchmarkConflict("save its model groups before listing it")
    session.add(
        PublicBenchmark(
            benchmark_id=benchmark_id,
            settings_id=settings_id,
            listed_by=principal.user_id,
        )
    )
    await session.flush()
    request_rebuilds(session, [("benchmark", benchmark_id)])
    return benchmark
