"""What a campaign's board compares against: every other round identity on its
benchmark, per task. The browser ranks them against live cells, so this reads once."""

from __future__ import annotations

from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.tables import (
    Campaign,
    CampaignTask,
    CustomBenchmark,
    RunGroup,
    Task,
    TrialOutcome,
)
from ge_api.schemas import CampaignComparisonRead, CampaignComparisonRow
from ge_api.services.campaign_cells import carried_tile
from ge_api.services.campaigns import CampaignNotFound, CampaignSource
from ge_api.services.custom_benchmark_run_scores import private_group_scope
from ge_api.services.dataset_leaderboard import community_scope, eligible_round_trials
from ge_api.services.effective_effort import (
    effective_effort,
    logged_levels,
    observed_efforts,
)
from ge_api.services.run_group_membership import group_job_membership
from ge_api.services.run_visibility import pinned_version_of
from ge_api.services.visibility import campaign_readable
from ge_core.ports.identity import Principal


async def read_campaign_comparison(
    session: AsyncSession, principal: Principal, campaign_id: UUID
) -> CampaignComparisonRead:
    """Each other identity's mean per ordinal, in one read of the benchmark's pool (a
    custom one as *principal* reads it), and outside trials of the campaign's digest."""
    campaign = await session.scalar(
        sa.select(Campaign).where(
            Campaign.campaign_id == campaign_id, campaign_readable()
        )
    )
    if campaign is None:
        raise CampaignNotFound(f"no campaign {campaign_id}")
    if campaign.dataset_id is not None:
        scope = community_scope(campaign.dataset_id)
    else:
        benchmark = await session.get_one(CustomBenchmark, campaign.custom_benchmark_id)
        # Review finding shown invalid: a later revision's groups count here as on the
        # leaderboard, whose `_matching_samples` takes every group's trials by task id
        # and digest, the campaign's own historical revision included.
        scope = private_group_scope(
            benchmark.benchmark_id, benchmark.owner_id, principal
        )
    eligible = eligible_round_trials(scope, include_run_metrics=False)
    members = CampaignSource.of(campaign).members(campaign.campaign_id)
    own_jobs = group_job_membership(
        group_ids=sa.select(RunGroup.group_id).where(
            RunGroup.campaign_id == campaign_id
        )
    )
    carried = sa.select(CampaignTask.trial_id).where(
        CampaignTask.campaign_id == campaign_id,
        carried_tile(),
        CampaignTask.trial_id.is_not(None),
    )
    # A converted round's trials are the campaign's own, never outside it.
    outside = sa.and_(
        ~TrialOutcome.root_agent_job_id.in_(sa.select(own_jobs.c.job_id)),
        ~TrialOutcome.trial_id.in_(carried),
    )
    by_task = (eligible.c.config_digest, eligible.c.config, members.c.ordinal)
    means = sa.select(
        *by_task,
        sa.func.avg(eligible.c.reward).label("mean"),
        sa.func.count().filter(outside).label("outside"),
    ).join(TrialOutcome, TrialOutcome.trial_id == eligible.c.trial_id)
    if campaign.dataset_id is not None:
        # The dataset's scope already keys a run of any version to the task it pins.
        means = means.add_columns(sa.literal(0).label("graded"))
        means = means.join(members, members.c.task_id == eligible.c.task_id)
        means = means.group_by(*by_task)
    else:
        # A slot holds the task version its group ran, counted on a tile at that version
        # or newer; a regrade's score is of the version it graded, one row per version.
        slot, tile = aliased(Task, name="slot_task"), aliased(Task, name="tile_task")
        # Review finding shown invalid: a regrade on a version newer than the tile's
        # stays in, as it did when the slot is the tile's version: it is that group's
        # counted score for the task, and dropping it unranks the group. A filter on
        # it changes no mean on production's 9 Community campaigns (2026-11-12).
        graded = TrialOutcome.task_version
        means = (
            means.add_columns(graded.label("graded"))
            .join(slot, slot.task_id == eligible.c.task_id)
            # Review finding shown invalid: a campaign pinning two versions of one task
            # would count a slot on both tiles, and none of production's 9 Community
            # campaigns pins such a pair (read 2026-11-12).
            .join(tile, pinned_version_of(ran=slot, pinned=tile))
            .join(members, members.c.task_id == tile.task_id)
            .group_by(*by_task, graded)
        )
    # Plan this pool read for its values; a failed read rolls its setting back too.
    async with session.begin_nested():
        previous = await session.scalar(
            sa.select(sa.func.current_setting("plan_cache_mode"))
        )
        await session.execute(
            sa.select(sa.func.set_config("plan_cache_mode", "force_custom_plan", True))
        )
        rows = await session.execute(means)
        await session.execute(
            sa.select(sa.func.set_config("plan_cache_mode", previous, True))
        )
    others: dict[str, CampaignComparisonRow] = {}
    outside_trials = 0
    fetched = rows.all()
    observed = await observed_efforts(session, {row[0] for row in fetched})
    newest: dict[tuple[str, int], int] = {}
    for digest, config, ordinal, mean, outsiders, graded in fetched:
        if digest == campaign.config_digest:
            outside_trials += outsiders
            continue
        # The newest version a setup scored a task on is the one compared.
        if graded < newest.setdefault((digest, ordinal), graded):
            continue
        newest[digest, ordinal] = graded
        others.setdefault(
            digest,
            CampaignComparisonRow(
                config_digest=digest,
                harness=config["harness"],
                harness_version=config["harness_version"],
                model_provider=config["model_provider"],
                model_name=config["model_name"],
                reasoning_effort=config["reasoning_effort"],
                effective_reasoning_effort=effective_effort(
                    config["reasoning_effort"],
                    logged_levels(
                        config["harness"],
                        config["model_name"],
                        observed.get(digest, ()),
                    ),
                ),
                task_means={},
            ),
        ).task_means[ordinal] = mean
    return CampaignComparisonRead(
        rows=sorted(others.values(), key=lambda row: row.config_digest),
        outside_trials=outside_trials,
    )
