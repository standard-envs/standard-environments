"""The worker's retry of campaign follows that failed after their scores committed: one
ask per failure, each finished in its own commit by the same follow the drain runs."""

from __future__ import annotations

import asyncio
import logging

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import CampaignFollowAsk
from ge_api.services.ask_consumer import AskQueue, serve_asks
from ge_api.services.campaign_cells import follow_jobs, recount_campaigns
from ge_api.services.score_projection import project_before_locks

logger = logging.getLogger(__name__)

#: The worker wake a new ask sends, on the channel every live change uses.
FOLLOW_SUBJECT = "queue:campaign-follows"


async def finish_ask(session: AsyncSession, ask_id: int) -> None:
    """Lock one ask, follow its jobs and families, recount its campaigns as the drain
    does and delete it, in the caller's transaction; a second finisher waits, skips."""
    ask = await session.get(CampaignFollowAsk, ask_id, with_for_update=True)
    if ask is None:
        return
    await project_before_locks(session)
    # Review finding shown invalid: no *extra* is kept. It locks FOR UPDATE only for its
    # caller's later lock in that same transaction (`custom_benchmarks`), and this
    # transaction has no such caller; its recount then takes the drain's own order.
    families = set(zip(ask.family_orgs, ask.family_names, strict=True))
    moved = (
        await follow_jobs(session, ask.job_ids, families=families)
        if ask.job_ids or families
        else set()
    )
    campaigns = moved | set(ask.campaign_ids)
    if campaigns:
        await recount_campaigns(session, campaigns)
    await session.execute(
        sa.delete(CampaignFollowAsk).where(CampaignFollowAsk.ask_id == ask_id)
    )


async def drain_follow_asks(
    factory: async_sessionmaker[AsyncSession],
) -> tuple[bool, bool]:
    """Finish every ask present, each in its own commit; returns whether any was found
    and whether one failed, which stays for the retry."""
    async with factory() as session:
        ask_ids = list(
            await session.scalars(
                sa.select(CampaignFollowAsk.ask_id).order_by(CampaignFollowAsk.ask_id)
            )
        )
    failed = False
    # Review finding answered: an ask that keeps failing stays and its pass rests the
    # shared `serve_asks` backoff (at most 30 s), so a later ask can wait that long but
    # is never dropped; that rest belongs to every consumer of the loop, not this queue.
    for ask_id in ask_ids:
        try:
            async with factory() as session, session.begin():
                await finish_ask(session, ask_id)
        except Exception:  # noqa: BLE001 -- one ask must not hold up the others
            logger.exception("campaign follow ask failed ask=%s", ask_id)
            failed = True
    return bool(ask_ids), failed


async def _nothing_stale() -> None:
    """Write no asks at worker start, since every outstanding ask is already a row."""


async def campaign_follows(
    factory: async_sessionmaker[AsyncSession], stop: asyncio.Event
) -> None:
    """Serve each ask as it commits (`serve_asks`), with no gap between passes."""
    queue = AskQueue(
        "campaign follow",
        FOLLOW_SUBJECT,
        _nothing_stale,
        lambda: drain_follow_asks(factory),
    )
    await serve_asks(queue, stop)
