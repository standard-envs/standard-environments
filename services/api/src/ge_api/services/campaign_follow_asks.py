"""The worker follows committed campaign work, then publishes from the retained ask."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.base import in_arrays, text_array, uuid_array
from ge_api.db.clock import database_now
from ge_api.db.tables import (
    Campaign,
    CampaignFollowAsk,
    Task,
    TaskRunReturn,
    TrialOutcome,
)
from ge_api.services.ask_consumer import AskQueue, serve_asks
from ge_api.services.campaign_cells import follow_jobs, recount_campaigns
from ge_api.services.lock_order import lock_families
from ge_api.services.score_projection import project_before_locks

logger = logging.getLogger(__name__)

#: The worker wake a new ask sends, on the channel every live change uses.
FOLLOW_SUBJECT = "queue:campaign-follows"


def _returned_families(
    orgs: sa.ColumnExpressionArgument[Any], names: sa.ColumnExpressionArgument[Any]
) -> sa.Select[Any]:
    """Read the fork families behind the given parent family arrays."""
    parents = sa.select(sa.func.unnest(orgs), sa.func.unnest(names)).correlate(
        CampaignFollowAsk
    )
    return (
        sa.select(Task.org, Task.name)
        .select_from(TaskRunReturn)
        .join(Task, Task.task_id == TaskRunReturn.fork_task_id)
        .where(
            sa.tuple_(TaskRunReturn.parent_org, TaskRunReturn.parent_name).in_(parents)
        )
    )


async def finish_ask(session: AsyncSession, ask_id: int) -> list[int]:
    """Follow and recount one ask, retaining one publish ask per eligible campaign."""
    returned = (
        _returned_families(
            CampaignFollowAsk.family_orgs, CampaignFollowAsk.family_names
        )
        .with_only_columns(
            sa.func.jsonb_agg(sa.func.jsonb_build_array(Task.org, Task.name))
        )
        .scalar_subquery()
    )
    row = (
        await session.execute(
            sa.select(CampaignFollowAsk, returned)
            .where(CampaignFollowAsk.ask_id == ask_id)
            .with_for_update(of=CampaignFollowAsk)
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    if row is None:
        return []
    ask, forks = row
    families = set(zip(ask.family_orgs, ask.family_names, strict=True))
    job_families = (
        (
            await session.execute(
                sa.select(TrialOutcome.task_org, TrialOutcome.task_name)
                .where(TrialOutcome.job_id == sa.any_(uuid_array(ask.job_ids)))
                .distinct()
            )
        ).all()
        if ask.job_ids
        else ()
    )
    # The drain already holds score-family locks. A replay must fence a newer grade
    # before it reads eligibility and takes its campaign and tile locks.
    fork_families = {(org, name) for org, name in forks or ()}
    locked = families | fork_families | {(org, name) for org, name in job_families}
    await lock_families(session, locked)
    await project_before_locks(session)
    unfenced_return = None
    if families:
        parent_orgs, parent_names = zip(*families, strict=True)
        locked_orgs, locked_names = zip(*locked, strict=True)
        unfenced_return = (
            _returned_families(text_array(parent_orgs), text_array(parent_names))
            .where(
                ~in_arrays(
                    (Task.org, Task.name),
                    text_array(locked_orgs),
                    text_array(locked_names),
                )
            )
            .exists()
        )
    # Review finding shown invalid: no *extra* is kept. It locks FOR UPDATE only for its
    # caller's later lock in that same transaction (`custom_benchmarks`), and this
    # transaction has no such caller; its recount then takes the drain's own order.
    moved = (
        await follow_jobs(
            session, ask.job_ids, families=families, unfenced_return=unfenced_return
        )
        if ask.job_ids or families
        else set()
    )
    campaigns = moved | set(ask.campaign_ids)
    if campaigns:
        await recount_campaigns(session, campaigns, ask_for_publish=False)
    due = list(
        await session.scalars(
            sa.select(Campaign.campaign_id)
            .where(
                Campaign.campaign_id == sa.any_(uuid_array(sorted(campaigns))),
                Campaign.status == "complete",
                Campaign.published_at.is_(None),
            )
            .order_by(Campaign.campaign_id)
        )
    )
    if not due:
        await session.delete(ask)
        return []
    ask.job_ids, ask.family_orgs, ask.family_names = [], [], []
    ask.campaign_ids = [due[0]]
    extra = [
        CampaignFollowAsk(job_ids=[], campaign_ids=[campaign_id])
        for campaign_id in due[1:]
    ]
    session.add_all(extra)
    await session.flush()
    return [ask_id, *(row.ask_id for row in extra)]


async def finish_publish_ask(
    factory: async_sessionmaker[AsyncSession], ask_id: int
) -> bool:
    """Publish after the follow commits, retaining its ask on a publish failure."""
    from ge_api.services.campaign_reconcile import publish_campaign_outcome

    async with factory() as owner, owner.begin():
        ask = await owner.get(CampaignFollowAsk, ask_id, with_for_update=True)
        if ask is None:
            return True
        async with factory() as publisher:
            outcome = await publish_campaign_outcome(
                publisher, ask.campaign_ids[0], await database_now(publisher)
            )
        # A campaign ready only under the lock, or with a changed staged setup,
        # keeps its ask for the next pass; an ineligible one is finished.
        if outcome == "retry":
            return False
        await owner.delete(ask)
        return True


async def drain_follow_asks(
    factory: async_sessionmaker[AsyncSession],
) -> tuple[bool, bool]:
    """Follow and publish each ask in separate commits; keep failures to retry."""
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
                publish_asks = await finish_ask(session, ask_id)
            for publish_ask in publish_asks:
                failed |= not await finish_publish_ask(factory, publish_ask)
        # If publication raises, split siblings are committed asks; the failed-pass
        # retry visits them separately, even if this campaign keeps raising.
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
