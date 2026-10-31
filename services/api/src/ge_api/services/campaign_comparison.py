"""What a campaign's board compares against: every other round identity on its
benchmark, per task. The browser ranks them against live cells, so this reads once."""

from __future__ import annotations

from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    Campaign,
    CanonicalDatasetTask,
    RunGroup,
    TrialOutcome,
)
from ge_api.schemas import CampaignComparisonRead, CampaignComparisonRow
from ge_api.services.campaigns import CampaignNotFound
from ge_api.services.dataset_leaderboard import community_scope, eligible_round_trials
from ge_api.services.machine_measure_roles import quality_mean
from ge_api.services.run_group_membership import group_job_membership
from ge_api.services.visibility import campaign_readable


async def read_campaign_comparison(
    session: AsyncSession, campaign_id: UUID
) -> CampaignComparisonRead:
    """Each other identity's mean per ordinal, in one read of the community pool, and
    how many pool trials share the campaign's digest from outside its groups."""
    campaign = await session.scalar(
        sa.select(Campaign).where(
            Campaign.campaign_id == campaign_id, campaign_readable()
        )
    )
    if campaign is None:
        raise CampaignNotFound(f"no campaign {campaign_id}")
    eligible = eligible_round_trials(
        community_scope(campaign.dataset_id), include_run_metrics=False
    )
    own_jobs = group_job_membership(
        group_ids=sa.select(RunGroup.group_id).where(
            RunGroup.campaign_id == campaign_id
        )
    )
    outside = ~TrialOutcome.root_agent_job_id.in_(sa.select(own_jobs.c.job_id))
    rows = await session.execute(
        sa.select(
            eligible.c.config_digest,
            eligible.c.config,
            CanonicalDatasetTask.ordinal,
            quality_mean(eligible).label("mean"),
            sa.func.count().filter(outside).label("outside"),
        )
        .join(TrialOutcome, TrialOutcome.trial_id == eligible.c.trial_id)
        .join(
            CanonicalDatasetTask,
            sa.and_(
                CanonicalDatasetTask.dataset_id == campaign.dataset_id,
                CanonicalDatasetTask.task_id == eligible.c.task_id,
            ),
        )
        .group_by(
            eligible.c.config_digest, eligible.c.config, CanonicalDatasetTask.ordinal
        )
    )
    others: dict[str, CampaignComparisonRow] = {}
    outside_trials = 0
    for digest, config, ordinal, mean, outsiders in rows:
        if digest == campaign.config_digest:
            outside_trials += outsiders
            continue
        others.setdefault(
            digest,
            CampaignComparisonRow(
                config_digest=digest,
                harness=config["harness"],
                harness_version=config["harness_version"],
                model_provider=config["model_provider"],
                model_name=config["model_name"],
                reasoning_effort=config["reasoning_effort"],
                task_means={},
            ),
        ).task_means[ordinal] = mean
    return CampaignComparisonRead(
        rows=sorted(others.values(), key=lambda row: row.config_digest),
        outside_trials=outside_trials,
    )
