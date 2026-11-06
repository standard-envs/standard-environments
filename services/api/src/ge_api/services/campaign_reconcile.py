"""One batched pass across every campaign: repair what a commit missed, free what a
crash left and publish the finished ones. No campaign or cell has a timer of its own."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import uuid_array
from ge_api.db.clock import database_now
from ge_api.db.tables import (
    Campaign,
    CampaignTask,
    JobSubmission,
    RunGroup,
    ScoreRefreshQueue,
    Trial,
)
from ge_api.services.analyze_stats import mark_dataset_boards
from ge_api.services.campaign_cells import (
    CELL_COLUMNS,
    carried_tile,
    open_cell,
    recompute_cells,
    recount_campaigns,
)
from ge_api.services.dataset_groups import publish_campaign_group
from ge_core.ports.runner import RunStatus

logger = logging.getLogger(__name__)

#: How long a claim may wait for its launch, and a start for its first commit, before
#: both count as abandoned; a slower join finds its claims gone and is refused.
ABANDONED_AFTER = timedelta(minutes=15)
_FINISHED_JOB = (RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED)
_NOT_PUBLISHED = "this campaign's tasks ran under more than one setup"
_PUBLISH_FAILED = "the leaderboard group could not be saved"


async def _repair_cells(session: AsyncSession) -> set[UUID]:
    """Recompute each live cell whose job finished, in one read across all campaigns; a
    queued score is still owed, and a row locked by a commit is left for that commit."""
    stale = (
        await session.execute(
            sa.select(*CELL_COLUMNS)
            .join(RunGroup, RunGroup.group_id == CampaignTask.group_id)
            .join(JobSubmission, JobSubmission.job_id == CampaignTask.job_id)
            .where(
                CampaignTask.state.in_(("claimed", "running")),
                JobSubmission.status.in_(_FINISHED_JOB),
                ~sa.exists().where(ScoreRefreshQueue.job_id == CampaignTask.job_id),
            )
            .order_by(CampaignTask.campaign_id, CampaignTask.ordinal)
            .with_for_update(of=CampaignTask, skip_locked=True)
        )
    ).all()
    return await recompute_cells(session, stale) if stale else set()


async def _free_abandoned(session: AsyncSession, now: datetime) -> set[UUID]:
    """Reopen every old claim with no group, an ended campaign's too; a purged group's
    cell lands here as well, since its key is cleared with it, as does a carried tile
    whose round trial was purged."""
    freed = await session.scalars(
        sa.update(CampaignTask)
        .where(
            CampaignTask.group_id.is_(None),
            CampaignTask.state != "open",
            sa.or_(
                CampaignTask.claimed_at < now - ABANDONED_AFTER,
                sa.and_(carried_tile(), CampaignTask.trial_id.is_(None)),
            ),
        )
        .values(**open_cell(now))
        .returning(CampaignTask.campaign_id)
    )
    return set(freed)


async def _publish(session: AsyncSession, now: datetime) -> int:
    """Publish each complete campaign of one setup, each in its own commit; a split or
    a failed save is recorded for the board and tried next pass."""
    due = list(
        await session.scalars(
            sa.select(Campaign)
            .where(Campaign.status == "complete", Campaign.published_at.is_(None))
            .order_by(Campaign.completed_at)
        )
    )
    if not due:
        return 0
    config = Trial.evaluation_config
    identities: dict[
        UUID, set[tuple[str, tuple[str | None, str | None], tuple[str, str, str, str]]]
    ] = {}
    for (
        campaign_id,
        digest,
        build,
        continues,
        harness,
        version,
        provider,
        model_name,
    ) in await session.execute(
        sa.select(
            CampaignTask.campaign_id,
            Trial.evaluation_config_digest,
            config["environment"]["source_build"].astext,
            config["agent_options"]["continue_until_budget"].astext,
            config["harness"].astext,
            config["harness_version"].astext,
            config["model_provider"].astext,
            config["model_name"].astext,
        )
        .join(Trial, Trial.trial_id == CampaignTask.trial_id)
        .where(
            CampaignTask.campaign_id == sa.any_(uuid_array(c.campaign_id for c in due))
        )
        .distinct()
    ):
        identities.setdefault(campaign_id, set()).add(
            (digest, (build, continues), (harness, version, provider, model_name))
        )
    published = 0
    for campaign in due:
        seen = identities.get(campaign.campaign_id, set())
        models = {model for _, _, model in seen}
        # Image kind and continuation follow each task, so each pair holds one digest.
        if len(models) != 1 or len({kind for _, kind, _ in seen}) != len(seen):
            campaign.publish_error = _NOT_PUBLISHED
            await session.commit()
            continue
        model = models.pop()
        try:
            # A custom benchmark's leaderboard pools its run groups by membership, so
            # its campaign saves no group; a dataset's Community group needs one.
            if campaign.dataset_id is not None:
                async with session.begin_nested():
                    group_id = await publish_campaign_group(
                        session, campaign.dataset_id, model
                    )
                    if group_id is not None:
                        await mark_dataset_boards(
                            session, campaign.dataset_id, {group_id}
                        )
        except Exception:
            logger.exception("campaign %s failed to publish", campaign.campaign_id)
            campaign.publish_error = _PUBLISH_FAILED
        else:
            campaign.published_at = now
            campaign.publish_error = None
            published += 1
        await session.commit()
    return published


async def reconcile_campaigns(session: AsyncSession) -> int:
    """The `campaign-reconcile` pass; returns how many campaigns it published."""
    now = await database_now(session)
    touched = await _repair_cells(session) | await _free_abandoned(session, now)
    await session.execute(
        sa.delete(Campaign).where(
            Campaign.status == "starting",
            Campaign.created_at < now - ABANDONED_AFTER,
        )
    )
    open_ids = await session.scalars(
        sa.select(Campaign.campaign_id).where(Campaign.status.in_(("filling", "open")))
    )
    if ids := touched | set(open_ids):
        await recount_campaigns(session, ids)
    await session.commit()
    return await _publish(session, now)
