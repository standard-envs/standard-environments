"""Expire campaign reservations and unbound claims at their stored deadlines."""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Mapping
from datetime import datetime, timedelta
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.clock import database_now
from ge_api.db.tables import Campaign, CampaignTask
from ge_api.services.ask_consumer import (
    FIRST_BACKOFF_SECONDS,
    LAST_BACKOFF_SECONDS,
    rest,
)
from ge_api.services.campaign_cells import (
    LIVE_STATUSES,
    follow_new_versions,
    open_cell,
    recount_campaigns,
)
from ge_api.services.campaigns import adopt_scored
from ge_api.services.lock_order import lock_campaigns, note_key_shares
from ge_api.services.worker_wakes import wait_for_change, worker_wakes

logger = logging.getLogger(__name__)

EXPIRY_SUBJECT = "queue:campaign-expiry"
#: The existing time allowed for a claim to bind or a start to activate.
ABANDONED_AFTER = timedelta(minutes=15)


def _pending_claim() -> sa.ColumnElement[bool]:
    """An unbound tile with a deadline, including an ended campaign's tile."""
    return sa.and_(
        CampaignTask.group_id.is_(None),
        CampaignTask.state != "open",
        CampaignTask.claimed_at.is_not(None),
    )


def _pending_start() -> sa.ColumnElement[bool]:
    """A campaign reservation whose launch has not committed."""
    return Campaign.status == "starting"


async def _expire_start(
    session: AsyncSession, campaign_id: UUID, created_at: datetime, cutoff: datetime
) -> None:
    """Delete the matching reservation after waiting out a concurrent activation."""
    await lock_campaigns(session, [campaign_id], ending=True)
    await session.execute(
        sa.delete(Campaign).where(
            Campaign.campaign_id == campaign_id,
            _pending_start(),
            Campaign.created_at == created_at,
            Campaign.created_at <= cutoff,
        )
    )


async def _expire_claims(
    session: AsyncSession,
    campaign_id: UUID,
    stamps: Mapping[UUID, tuple[str | None, datetime]],
    now: datetime,
    *,
    settle: bool = True,
) -> None:
    """Lock a campaign before its tiles and reopen only the observed generations."""
    status = await session.scalar(
        sa.select(Campaign.status)
        .where(Campaign.campaign_id == campaign_id)
        .with_for_update(read=True, key_share=True)
    )
    if status is None:
        return
    note_key_shares(session, [campaign_id])
    rows = await session.execute(
        sa.select(
            CampaignTask.task_id,
            CampaignTask.join_key,
            CampaignTask.claimed_at,
            CampaignTask.ordinal,
        )
        .where(
            CampaignTask.campaign_id == campaign_id,
            CampaignTask.task_id.in_(stamps),
            _pending_claim(),
            CampaignTask.claimed_at <= now - ABANDONED_AFTER,
        )
        .order_by(CampaignTask.ordinal)
        .with_for_update()
    )
    # _claim samples claimed_at before its upsert can wait on the tile lock.
    # A later commit can pass the old cutoff, so expiry must match the generation.
    expired = {
        task_id: ordinal
        for task_id, key, claimed_at, ordinal in rows
        if stamps[task_id] == (key, claimed_at)
    }
    if not expired:
        return
    await session.execute(
        sa.update(CampaignTask)
        .where(
            CampaignTask.campaign_id == campaign_id, CampaignTask.task_id.in_(expired)
        )
        .values(**open_cell(now))
    )
    await follow_new_versions(session, [(campaign_id, task_id) for task_id in expired])
    adopted = (
        await adopt_scored(session, {campaign_id}, ordinals=list(expired.values()))
        if status in LIVE_STATUSES
        else set()
    )
    # Expiry writes campaign and tile rows only. It queues no scores or settlement
    # jobs for recount to lock after the campaign key share.
    await recount_campaigns(
        session, {campaign_id}, settle=settle, comparison_changed=adopted
    )


async def expire_due_campaigns(
    session: AsyncSession, now: datetime, *, settle: bool = True
) -> None:
    """Expire due deadlines one campaign per commit; the sweep defers settlement."""
    cutoff = now - ABANDONED_AFTER
    starts = await session.execute(
        sa.select(Campaign.campaign_id, Campaign.created_at)
        .where(_pending_start(), Campaign.created_at <= cutoff)
        .order_by(Campaign.campaign_id)
    )
    for campaign_id, created_at in starts:
        await _expire_start(session, campaign_id, created_at, cutoff)
        await session.commit()

    due = await session.execute(
        sa.select(
            CampaignTask.campaign_id,
            CampaignTask.task_id,
            CampaignTask.join_key,
            CampaignTask.claimed_at,
        )
        .where(_pending_claim(), CampaignTask.claimed_at <= cutoff)
        .order_by(CampaignTask.campaign_id, CampaignTask.ordinal)
    )
    campaigns: dict[UUID, dict[UUID, tuple[str | None, datetime]]] = defaultdict(dict)
    for campaign_id, task_id, key, claimed_at in due:
        campaigns[campaign_id][task_id] = (key, claimed_at)
    for campaign_id, stamps in campaigns.items():
        await _expire_claims(session, campaign_id, stamps, now, settle=settle)
        await session.commit()


async def _next_delay(session: AsyncSession) -> float | None:
    """Seconds to the earliest deadline, including work due during the pass."""
    earliest = sa.func.least(
        sa.select(sa.func.min(Campaign.created_at))
        .where(_pending_start())
        .scalar_subquery(),
        sa.select(sa.func.min(CampaignTask.claimed_at))
        .where(_pending_claim())
        .scalar_subquery(),
    )
    delay = await session.scalar(
        sa.select(
            sa.func.extract(
                "epoch", earliest + ABANDONED_AFTER - sa.func.clock_timestamp()
            )
        )
    )
    return None if delay is None else max(0.0, float(delay))


async def campaign_expiries(
    factory: async_sessionmaker[AsyncSession], stop: asyncio.Event
) -> None:
    """Wait on committed notices or the next actual deadline, with restart recovery."""
    backoff = FIRST_BACKOFF_SECONDS
    with worker_wakes.subscription([EXPIRY_SUBJECT]) as changed:
        while not stop.is_set():
            changed.clear()
            delay = None
            if worker_wakes.available:
                try:
                    async with factory() as session:
                        await expire_due_campaigns(session, await database_now(session))
                        delay = await _next_delay(session)
                    backoff = FIRST_BACKOFF_SECONDS
                except Exception:  # noqa: BLE001 -- a failed deadline remains in the row
                    logger.exception("campaign expiry pass failed")
                    await rest(stop, backoff)
                    backoff = min(LAST_BACKOFF_SECONDS, backoff * 2)
                    continue
            await wait_for_change(changed, stop, delay)
