"""Publishing a custom benchmark: an admin opens it to every signed-in account, and
the approval of an owner's request will call the same function."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import CustomBenchmark
from ge_api.services.benchmark_sharing import require_approved_members
from ge_api.services.custom_benchmarks import (
    CustomBenchmarkNotFound,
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
        from ge_api.services.campaigns import end_benchmark_campaigns

        benchmark.visibility = "private"
        benchmark.published_at = None
        benchmark.published_by = None
        await end_benchmark_campaigns(session, benchmark_id)
    await session.flush()
    await invalidate_all_share_authorization(session)
    return benchmark
