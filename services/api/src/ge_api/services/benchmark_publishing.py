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
from ge_api.services.analyze_rebuild import LISTING, request_rebuilds
from ge_api.services.benchmark_sharing import require_approved_members
from ge_api.services.custom_benchmarks import (
    CustomBenchmarkConflict,
    CustomBenchmarkNotFound,
    close_listing,
    load_owned,
    publication_changed,
    require_live,
)
from ge_api.services.page_keys import close_benchmark_pages
from ge_api.services.task_access import is_published
from ge_core.ports.identity import Principal


async def set_published(
    session: AsyncSession, principal: Principal, benchmark_id: UUID, *, published: bool
) -> CustomBenchmark:
    """Publish a live benchmark with no unapproved generated member, or unpublish it;
    asking for the state it already has changes nothing."""
    if not principal.is_admin:
        raise CustomBenchmarkNotFound(f"no custom benchmark {benchmark_id}")
    benchmark = await load_owned(
        session,
        principal,
        benchmark_id,
        for_update=published,
        for_no_key_update=not published,
    )
    if published == is_published(benchmark):
        return benchmark
    from ge_api.services.canonical_task_counts import lock_benchmark_writes

    # Its trigger rewrites the members' keys, so member rows lock first (`lock_order`).
    await lock_benchmark_writes(session, benchmark_id)
    from ge_api.services.analyze_stats import mark_publication_scope_boards
    from ge_api.services.canonical_task_counts import queue_benchmark_families
    from ge_api.services.score_projection import project_then_mark

    if published:
        require_live(benchmark)
        await require_approved_members(session, benchmark_id)
        benchmark.visibility = "public"
        benchmark.published_at = datetime.now(UTC)
        benchmark.published_by = principal.user_id
        await publication_changed(session)
        await queue_benchmark_families(session, benchmark_id)
        await session.flush()
        from ge_api.services.campaign_comparison import mark_campaign_comparisons

        await project_then_mark(
            session,
            lambda: mark_publication_scope_boards(session, benchmark_id),
            owners=[benchmark_id],
        )
        await mark_campaign_comparisons(
            session, benchmarks={benchmark_id}, withdrawing=True
        )
    else:
        from ge_api.services.campaigns import end_benchmark_campaigns

        benchmark.visibility = "private"
        benchmark.published_at = None
        benchmark.published_by = None
        await close_listing(session, benchmark_id)
        await close_benchmark_pages(session, benchmark_id)
        await publication_changed(session)
        await queue_benchmark_families(session, benchmark_id)
        await session.flush()
        await end_benchmark_campaigns(session, benchmark_id, mark_boards=True)
    return benchmark


async def set_listed(
    session: AsyncSession, principal: Principal, benchmark_id: UUID, *, listed: bool
) -> CustomBenchmark:
    """List a published benchmark on the public site, or take it off; pressing List
    again changes nothing but asks for another refresh."""
    if not principal.is_admin:
        raise CustomBenchmarkNotFound(f"no custom benchmark {benchmark_id}")
    benchmark = await load_owned(session, principal, benchmark_id, for_update=True)
    if not listed:
        await close_listing(session, benchmark_id)
        return benchmark
    listing_id = await session.scalar(
        sa.select(PublicBenchmark.listing_id).where(
            PublicBenchmark.benchmark_id == benchmark_id
        )
    )
    if listing_id is not None:
        request_rebuilds(session, [(LISTING, benchmark_id)], cause="listing_publish")
        return benchmark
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
    # Review (PR 1529, persist the first refresh) still holds: the start pass and its
    # retry start a listing with no refresh time (`behind_listings`).
    request_rebuilds(session, [(LISTING, benchmark_id)], cause="listing_publish")
    return benchmark
