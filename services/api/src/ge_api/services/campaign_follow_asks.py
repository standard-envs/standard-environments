"""The worker follows committed campaign work, then publishes from the retained ask."""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.base import in_arrays, text_array, uuid_array
from ge_api.db.clock import database_now
from ge_api.db.tables import (
    Campaign,
    CampaignFollowAsk,
    JobSubmission,
    Task,
    TaskRunReturn,
    Trial,
    TrialOutcome,
)
from ge_api.services.ask_consumer import AskQueue, serve_asks
from ge_api.services.campaign_cells import (
    follow_jobs,
    read_follow_candidates,
    recount_campaigns,
)
from ge_api.services.campaign_comparison import (
    CAMPAIGN_COMPARISON_SUBJECT,
    drain_campaign_comparisons,
    mark_campaign_comparisons,
    seed_campaign_comparisons,
)
from ge_api.services.lock_order import lock_families
from ge_api.services.score_projection import project_before_locks
from ge_api.services.stored_dataset_rounds import refresh_public_rows

logger = logging.getLogger(__name__)
FOLLOW_SUBJECT = "queue:campaign-follows"


def _follow_families(
    jobs: sa.ColumnExpressionArgument[Any],
    orgs: sa.ColumnExpressionArgument[Any],
    names: sa.ColumnExpressionArgument[Any],
) -> sa.Subquery:
    """Read the direct, mapped parent and returned fork families these inputs reach."""
    outcomes = (
        sa.select(
            TrialOutcome.task_org,
            TrialOutcome.task_name,
            TrialOutcome.task_id,
            TrialOutcome.task_digest,
        )
        .where(
            sa.or_(
                TrialOutcome.job_id == sa.any_(jobs),
                sa.and_(
                    sa.tuple_(TrialOutcome.task_org, TrialOutcome.task_name).in_(
                        sa.select(
                            sa.func.unnest(orgs), sa.func.unnest(names)
                        ).correlate(CampaignFollowAsk)
                    ),
                    TrialOutcome.authoritative,
                    TrialOutcome.eligible,
                    TrialOutcome.score_reward.is_not(None),
                ),
            )
        )
        .correlate(CampaignFollowAsk)
    )
    source_jobs = sa.union(
        sa.select(sa.func.unnest(jobs)).correlate(CampaignFollowAsk),
        sa.select(JobSubmission.source_agent_job_id)
        .where(JobSubmission.job_id == sa.any_(jobs))
        .correlate(CampaignFollowAsk),
    )
    physical = (
        sa.select(Task.org, Task.name, Task.task_id, Task.digest)
        .join(JobSubmission, JobSubmission.task_id == Task.task_id)
        .where(JobSubmission.job_id.in_(source_jobs))
        .correlate(CampaignFollowAsk)
    )
    retried = (
        sa.select(Task.org, Task.name, Trial.task_id, Trial.task_digest)
        .join(Trial, Trial.task_id == Task.task_id)
        .join(JobSubmission, JobSubmission.retry_of_trial_id == Trial.trial_id)
        .where(JobSubmission.job_id == sa.any_(jobs))
        .correlate(CampaignFollowAsk)
    )
    sources = sa.union(outcomes, physical, retried).subquery()
    # Review: admin purge excludes scored runs before deleting evidence, so it
    # cannot invalidate a Library carry left behind by a removed return.
    parents = sa.union(
        sa.select(
            sa.func.unnest(orgs).label("org"), sa.func.unnest(names).label("name")
        ).correlate(CampaignFollowAsk),
        sa.select(sources.c.task_org, sources.c.task_name),
        sa.select(TaskRunReturn.parent_org, TaskRunReturn.parent_name).join(
            sources,
            sa.and_(
                sources.c.task_id == TaskRunReturn.fork_task_id,
                sources.c.task_digest == TaskRunReturn.fork_digest,
            ),
        ),
    ).subquery()
    returned = (
        sa.select(Task.org, Task.name)
        .select_from(TaskRunReturn)
        .join(Task, Task.task_id == TaskRunReturn.fork_task_id)
        .where(
            sa.tuple_(TaskRunReturn.parent_org, TaskRunReturn.parent_name).in_(
                sa.select(parents.c.org, parents.c.name)
            )
        )
    )
    return sa.union(sa.select(parents.c.org, parents.c.name), returned).subquery()


async def finish_ask(session: AsyncSession, ask_id: int) -> list[int]:
    """Follow and recount one ask, retaining one publish ask per eligible campaign."""
    scope = _follow_families(
        CampaignFollowAsk.job_ids,
        CampaignFollowAsk.family_orgs,
        CampaignFollowAsk.family_names,
    )
    planned = sa.select(
        sa.func.jsonb_agg(sa.func.jsonb_build_array(scope.c.org, scope.c.name))
    ).scalar_subquery()
    row = (
        await session.execute(
            sa.select(CampaignFollowAsk, planned)
            .where(CampaignFollowAsk.ask_id == ask_id)
            .with_for_update(of=CampaignFollowAsk)
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    if row is None:
        return []
    ask, planned_families = row
    if ask.comparison_configs:
        await mark_campaign_comparisons(session, configs=ask.comparison_configs)
        for digest in ask.comparison_configs:
            await refresh_public_rows(session, digest)
        await session.delete(ask)
        return []
    families = set(zip(ask.family_orgs, ask.family_names, strict=True))
    # The drain already holds score-family locks. A replay must fence a newer grade
    # before it reads eligibility and takes its campaign and tile locks.
    locked = {(org, name) for org, name in planned_families or ()}
    await lock_families(session, locked)
    await project_before_locks(session)
    campaigns = set(ask.campaign_ids)
    comparison_campaigns: set[UUID] = set()
    withdrawing = bool(families)
    if ask.job_ids or families:
        current = _follow_families(
            uuid_array(ask.job_ids),
            text_array(ask.family_orgs),
            text_array(ask.family_names),
        )
        unfenced_return = (
            sa.select(current.c.org, current.c.name)
            .where(
                ~in_arrays(
                    (current.c.org, current.c.name),
                    text_array(org for org, _ in sorted(locked)),
                    text_array(name for _, name in sorted(locked)),
                )
            )
            .exists()
        )
        # Review finding shown invalid: task hides and deletes drain via families.
        # Replay has no extra campaigns to lock FOR UPDATE for a later benchmark write.
        # Withdrawing can use KEY SHARE before recount in the drain's lock order.
        found = await read_follow_candidates(
            session,
            ask.job_ids,
            families,
            withdrawing=withdrawing,
            unfenced_return=unfenced_return,
        )
        comparison_campaigns = found.comparison_campaigns
        campaigns.update(
            await follow_jobs(
                session,
                ask.job_ids,
                families=families,
                withdrawing=withdrawing,
                candidates=found,
            )
        )
    if campaigns:
        await recount_campaigns(session, campaigns, ask_for_publish=False)
    await mark_campaign_comparisons(
        session,
        campaigns=campaigns | comparison_campaigns,
        jobs=ask.job_ids,
        withdrawing=withdrawing,
    )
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
    """Write no follow asks at startup, since every outstanding ask is already a row."""


async def _campaign_follow_asks(
    factory: async_sessionmaker[AsyncSession], stop: asyncio.Event
) -> None:
    """Follow and publish committed asks without waiting for comparison builds."""
    queue = AskQueue(
        "campaign follow",
        FOLLOW_SUBJECT,
        _nothing_stale,
        lambda: drain_follow_asks(factory),
    )
    await serve_asks(queue, stop)


async def _campaign_comparisons(
    factory: async_sessionmaker[AsyncSession], stop: asyncio.Event
) -> None:
    """Build pending comparison generations on their own event and failure backoff."""
    queue = AskQueue(
        "campaign comparison",
        CAMPAIGN_COMPARISON_SUBJECT,
        lambda: seed_campaign_comparisons(factory),
        lambda: drain_campaign_comparisons(factory),
    )
    await serve_asks(queue, stop)


async def campaign_follows(
    factory: async_sessionmaker[AsyncSession], stop: asyncio.Event
) -> None:
    """Run follow and comparison queues together under the control worker lifecycle."""
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(_campaign_follow_asks(factory, stop))
        tasks.create_task(_campaign_comparisons(factory, stop))
