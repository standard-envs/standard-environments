"""The stored shared standings a campaign's live cells are compared against."""

from __future__ import annotations

import logging
from collections.abc import Collection
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from ge_api.db.base import in_arrays, text_array, uuid_array
from ge_api.db.plan_mode import plan_as
from ge_api.db.tables import (
    Campaign,
    CampaignComparison,
    CampaignKey,
    CampaignTask,
    CanonicalDatasetTask,
    JobSubmission,
    RunGroup,
    RunGroupTask,
    Task,
    TaskRunReturn,
    Trial,
    TrialOutcome,
)
from ge_api.schemas import CampaignComparisonRead, CampaignComparisonRow
from ge_api.services.campaign_source import CampaignNotFound, CampaignSource
from ge_api.services.dataset_leaderboard import community_scope, eligible_round_trials
from ge_api.services.effective_effort import (
    effective_effort,
    logged_levels,
    observed_efforts,
)
from ge_api.services.leaderboard_groups import shared_group_scope
from ge_api.services.run_group_membership import (
    credited_membership,
    group_job_membership,
)
from ge_api.services.run_visibility import pinned_version_of
from ge_api.services.visibility import campaign_readable, carried_tile
from ge_api.services.worker_wakes import LIVE_CHANNEL

logger = logging.getLogger(__name__)
CAMPAIGN_COMPARISON_SUBJECT = "queue:campaign-comparisons"


async def read_campaign_comparison(
    session: AsyncSession, campaign_id: UUID
) -> CampaignComparisonRead | None:
    """Read the saved comparison, with Building for an absent payload."""
    row = (
        await session.execute(
            sa.select(CampaignComparison.payload)
            .select_from(Campaign)
            .outerjoin(CampaignComparison)
            .where(Campaign.campaign_id == campaign_id, campaign_readable())
        )
    ).one_or_none()
    if row is None:
        raise CampaignNotFound(f"no campaign {campaign_id}")
    (payload,) = row
    return (
        CampaignComparisonRead.model_validate(payload) if payload is not None else None
    )


async def build_campaign_comparison(
    session: AsyncSession, campaign_id: UUID
) -> CampaignComparisonRead | None:
    """Calculate the mean per ordinal in the shared pool and count outside trials."""
    campaign = await session.scalar(
        sa.select(Campaign).where(
            Campaign.campaign_id == campaign_id, campaign_readable()
        )
    )
    if campaign is None:
        return None
    source = CampaignSource.of(campaign)
    if source.dataset_id is not None:
        scope = community_scope(source.dataset_id)
    else:
        assert source.custom_benchmark_id is not None
        scope = shared_group_scope(source.custom_benchmark_id)
    eligible = eligible_round_trials(scope, include_run_metrics=False)
    members = source.members(campaign.campaign_id)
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
    async with session.begin_nested(), plan_as(session, "force_custom_plan"):
        rows = await session.execute(means)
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


def comparison_campaign_targets(
    job_match: sa.ColumnElement[bool], families: Collection[tuple[str, str]]
) -> sa.Select[tuple[UUID]]:
    """Find comparisons reached by projected evidence or a whole-family change."""
    outcomes = sa.exists().where(TrialOutcome.job_id == JobSubmission.job_id)
    jobs = sa.select(JobSubmission.job_id).where(
        job_match,
        sa.or_(JobSubmission.purged_at.is_not(None), outcomes),
    )
    roots = sa.union(
        jobs,
        sa.select(JobSubmission.source_agent_job_id).where(
            JobSubmission.job_id.in_(jobs),
            JobSubmission.source_agent_job_id.is_not(None),
        ),
        sa.select(Trial.job_id)
        .join(JobSubmission, JobSubmission.retry_of_trial_id == Trial.trial_id)
        .where(JobSubmission.job_id.in_(jobs), Trial.job_id.is_not(None)),
    ).subquery()
    credited = credited_membership(sa.select(roots.c.job_id))
    groups = (
        sa.select(RunGroup.custom_benchmark_id)
        .join(credited, credited.c.group_id == RunGroup.group_id)
        .where(RunGroup.custom_benchmark_id.is_not(None))
    )
    ran = (
        sa.select(Task.org, Task.name, Task.task_id)
        .join(JobSubmission, JobSubmission.task_id == Task.task_id)
        .where(JobSubmission.job_id.in_(jobs))
        .union(
            sa.select(
                TrialOutcome.task_org, TrialOutcome.task_name, TrialOutcome.task_id
            ).where(TrialOutcome.job_id.in_(jobs))
        )
        .subquery()
    )
    ordered = sorted(families)
    names = in_arrays(
        (Task.org, Task.name),
        text_array(org for org, _ in ordered),
        text_array(name for _, name in ordered),
    )
    # Approval of a historical slot can make the whole group eligible in its pool.
    historical = (
        sa.select(RunGroup.custom_benchmark_id)
        .join(RunGroupTask, RunGroupTask.group_id == RunGroup.group_id)
        .join(Task, Task.task_id == RunGroupTask.task_id)
        .where(RunGroup.custom_benchmark_id.is_not(None), names)
    )
    community = groups.union_all(historical) if ordered else groups
    returned = (
        sa.select(TaskRunReturn.parent_org, TaskRunReturn.parent_name)
        .join(Task, Task.task_id == TaskRunReturn.fork_task_id)
        .where(sa.or_(Task.task_id.in_(sa.select(ran.c.task_id)), names))
    )
    library = (
        sa.select(CanonicalDatasetTask.dataset_id)
        .join(Task, Task.task_id == CanonicalDatasetTask.task_id)
        .where(
            sa.or_(
                names,
                sa.tuple_(Task.org, Task.name).in_(sa.select(ran.c.org, ran.c.name)),
                sa.tuple_(Task.org, Task.name).in_(returned),
            )
        )
    )
    pinned = (
        sa.select(CampaignTask.campaign_id)
        .join(Task, Task.task_id == CampaignTask.task_id)
        .where(names)
    )
    # On 2026-12-01 production held 40 campaigns, at most 36 in one pool.
    # Repeated marks coalesce per campaign before the separate comparison drain starts.
    return sa.select(Campaign.campaign_id).where(
        Campaign.status != "starting",
        sa.or_(
            Campaign.dataset_id.in_(library),
            Campaign.custom_benchmark_id.in_(community),
            Campaign.campaign_id.in_(pinned),
        ),
    )


async def mark_campaign_comparisons(
    session: AsyncSession,
    *,
    campaigns: Collection[UUID] = (),
    benchmarks: Collection[UUID] = (),
    configs: Collection[str] = (),
    jobs: Collection[UUID] = (),
    withdrawing: bool = False,
) -> None:
    """Coalesce affected campaigns into pending rows and wake the worker at commit."""
    if not (campaigns or benchmarks or configs):
        return
    targets = [Campaign.campaign_id == sa.any_(uuid_array(campaigns))]
    if benchmarks:
        targets.append(Campaign.custom_benchmark_id == sa.any_(uuid_array(benchmarks)))
    if configs:
        # A pending build may have read the old label before publishing its payload.
        scored = sa.select(TrialOutcome.job_id).where(
            TrialOutcome.eligible,
            TrialOutcome.evaluation_config_digest
            == sa.any_(text_array(sorted(configs))),
        )
        pools = comparison_campaign_targets(JobSubmission.job_id.in_(scored), ())
        matching = [
            CampaignComparison.payload["rows"].contains([{"config_digest": digest}])
            for digest in sorted(configs)
        ]
        targets.append(
            sa.exists().where(
                CampaignComparison.campaign_id == Campaign.campaign_id,
                sa.or_(
                    sa.and_(
                        CampaignComparison.pending, Campaign.campaign_id.in_(pools)
                    ),
                    *matching,
                ),
            )
        )
    marked = insert(CampaignComparison).from_select(
        ["campaign_id"],
        sa.select(Campaign.campaign_id)
        .where(Campaign.status != "starting", sa.or_(*targets))
        .order_by(Campaign.campaign_id),
    )
    # A family change can hide evidence. A purged job still names its last pool.
    invalidate = (
        sa.true()
        if withdrawing
        else sa.exists().where(
            JobSubmission.job_id == sa.any_(uuid_array(jobs)),
            JobSubmission.purged_at.is_not(None),
        )
    )
    changed = (
        marked.on_conflict_do_update(
            index_elements=[CampaignComparison.campaign_id],
            set_={
                "pending": True,
                "generation": CampaignComparison.generation + 1,
                "payload": sa.case(
                    (invalidate, sa.null()), else_=CampaignComparison.payload
                ),
            },
        )
        .returning(CampaignComparison.campaign_id)
        .cte()
    )
    await session.execute(
        sa.select(sa.func.pg_notify(LIVE_CHANNEL, CAMPAIGN_COMPARISON_SUBJECT)).where(
            sa.select(changed.c.campaign_id).exists()
        )
    )


async def seed_campaign_comparisons(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    """At worker start, queue readable campaigns created before this code deployed."""
    # Campaign starts, task-family projection, and republication mark later grants.
    missing = ~sa.exists().where(
        CampaignComparison.campaign_id == CampaignKey.campaign_id
    )
    targets = (
        sa.select(CampaignKey.campaign_id)
        .where(missing)
        .distinct()
        .order_by(CampaignKey.campaign_id)
    )
    async with sessions.begin() as session:
        await session.execute(
            insert(CampaignComparison)
            .from_select(["campaign_id"], targets)
            .on_conflict_do_nothing(index_elements=[CampaignComparison.campaign_id])
        )


async def drain_campaign_comparisons(
    sessions: async_sessionmaker[AsyncSession],
) -> tuple[bool, bool]:
    """Build each requested generation once, retaining failed or superseded work."""
    async with sessions() as session:
        pending = (
            await session.execute(
                sa.select(CampaignComparison.campaign_id, CampaignComparison.generation)
                .where(CampaignComparison.pending)
                .order_by(CampaignComparison.campaign_id)
            )
        ).all()
    failed = False
    for campaign_id, generation in pending:
        try:
            async with sessions.begin() as session:
                comparison = await build_campaign_comparison(session, campaign_id)
                await session.execute(
                    sa.update(CampaignComparison)
                    .where(
                        CampaignComparison.campaign_id == campaign_id,
                        CampaignComparison.generation == generation,
                        CampaignComparison.pending,
                    )
                    .values(
                        pending=False,
                        payload=comparison.model_dump(mode="json")
                        if comparison
                        else None,
                        computed_at=sa.func.now() if comparison else None,
                    )
                )
        except Exception:  # noqa: BLE001 -- keep this request without blocking its peers
            logger.exception(
                "campaign comparison build failed campaign=%s", campaign_id
            )
            failed = True
    return bool(pending), failed
