"""One batched pass across every campaign: repair what a commit missed, free what a
crash left and publish the finished ones. No campaign or cell has a timer of its own."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Literal
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, AsyncSessionTransaction

from ge_api.db.base import uuid_array
from ge_api.db.clock import database_now
from ge_api.db.tables import (
    Campaign,
    CampaignTask,
    ComparisonVerdict,
    JobSubmission,
    RunGroup,
    ScoreRefreshQueue,
    Trial,
    TrialOutcome,
)
from ge_api.services.analyze_stats import mark_dataset_boards
from ge_api.services.campaign_cells import (
    CELL_COLUMNS,
    NOT_COMPARABLE,
    follow_carried,
    follow_new_versions,
    hold_campaigns,
    lost_carries,
    open_cell,
    public_grade,
    readopt_open_returned,
    recompute_cells,
    recount_campaigns,
)
from ge_api.services.campaign_expiry import ABANDONED_AFTER as ABANDONED_AFTER
from ge_api.services.campaign_expiry import (
    expire_due_campaigns,
    pending_claim,
    pending_start,
)
from ge_api.services.campaigns import adopt_scored
from ge_api.services.dataset_groups import lock_dataset_groups, publish_campaign_group
from ge_api.services.dataset_leaderboard import public_team_score
from ge_api.services.lock_order import lock_campaigns
from ge_api.services.visibility import carried_tile
from ge_core.ports.runner import RunStatus

logger = logging.getLogger(__name__)

_FINISHED_JOB = (RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED)
_NOT_PUBLISHED = "this campaign's tasks ran under more than one setup"
_PUBLISH_FAILED = "the leaderboard group could not be saved"
_State = Literal["ineligible", "blocked", "split", "ready"]
_PublishOutcome = Literal["published", "finished", "retry"]
#: A campaign's one setup: its digest and (harness, version, provider, model).
_Setup = tuple[str, tuple[str, str, str, str]]


def _stale_cell_where() -> tuple[sa.ColumnElement[bool], ...]:
    """Repair completed jobs, newly counted grades and withdrawn team scores."""
    # A regrade is another trial of the held one's family, so the grade that counts
    # is found by the family's root.
    held = sa.orm.aliased(TrialOutcome)
    counted = sa.exists().where(
        held.trial_id == CampaignTask.trial_id,
        TrialOutcome.root_trial_id == held.root_trial_id,
        TrialOutcome.authoritative,
        TrialOutcome.eligible,
        public_grade(TrialOutcome.trial_id),
    )
    return (
        sa.or_(
            sa.and_(
                CampaignTask.state.in_(("claimed", "running")),
                JobSubmission.status.in_(_FINISHED_JOB),
            ),
            sa.and_(
                CampaignTask.state == "finished",
                sa.or_(
                    ~public_grade(CampaignTask.trial_id),
                    sa.and_(CampaignTask.last_failure == NOT_COMPARABLE, counted),
                ),
            ),
        ),
        ~sa.exists().where(ScoreRefreshQueue.job_id == CampaignTask.job_id),
    )


async def _repair_cells(session: AsyncSession) -> set[UUID]:
    """Recompute stale group tiles across campaigns, skipping queued jobs and locked
    tiles."""
    stale = (
        await session.execute(
            sa.select(*CELL_COLUMNS)
            .join(RunGroup, RunGroup.group_id == CampaignTask.group_id)
            .join(JobSubmission, JobSubmission.job_id == CampaignTask.job_id)
            .where(*_stale_cell_where())
            .order_by(CampaignTask.campaign_id, CampaignTask.ordinal)
            .with_for_update(of=CampaignTask, skip_locked=True)
        )
    ).all()
    if not stale:
        return set()
    campaigns, _ = await recompute_cells(session, stale)
    return campaigns


async def _free_abandoned(session: AsyncSession, now: datetime) -> set[UUID]:
    """Reopen carried tiles whose source trial was deleted."""
    freed = await session.execute(
        sa.update(CampaignTask)
        .where(
            CampaignTask.group_id.is_(None),
            carried_tile(),
            CampaignTask.trial_id.is_(None),
        )
        .values(**open_cell(now))
        .returning(CampaignTask.campaign_id, CampaignTask.task_id)
    )
    tiles = [(campaign_id, task_id) for campaign_id, task_id in freed]
    await follow_new_versions(session, tiles)
    return {campaign_id for campaign_id, _ in tiles}


async def _refollow_carried(session: AsyncSession, now: datetime) -> set[UUID]:
    """Follow each carried tile whose trial stops counting or may no longer hold a
    tile, as a regrade event would: a purge or a visibility change never reaches it."""
    rows = (
        await session.execute(
            lost_carries().with_for_update(of=CampaignTask, skip_locked=True)
        )
    ).all()
    if not rows:
        return set()
    campaigns, _, _ = await follow_carried(session, rows, now)
    return campaigns


async def _classify(
    session: AsyncSession, ids: list[UUID]
) -> dict[UUID, tuple[_State, _Setup | None]]:
    """Check each campaign's marks, team grades and setups before publication."""
    ids_array = uuid_array(ids)
    marked = set(
        await session.scalars(
            sa.select(CampaignTask.campaign_id)
            .where(
                CampaignTask.campaign_id == sa.any_(ids_array),
                CampaignTask.state == "finished",
                CampaignTask.last_failure == NOT_COMPARABLE,
            )
            .distinct()
        )
    )
    config = Trial.evaluation_config
    seen: dict[UUID, set[_Setup]] = {}
    trials = await session.execute(
        sa.select(
            CampaignTask.campaign_id,
            Trial.evaluation_config_digest,
            config["harness"].astext,
            config["harness_version"].astext,
            config["model_provider"].astext,
            config["model_name"].astext,
            public_team_score().label("public_score"),
        )
        .join(Trial, Trial.trial_id == CampaignTask.trial_id)
        .where(CampaignTask.campaign_id == sa.any_(ids_array))
        .distinct()
    )
    for campaign_id, digest, harness, version, provider, model, public in trials:
        if not public:
            marked.add(campaign_id)
        seen.setdefault(campaign_id, set()).add(
            (digest, (harness, version, provider, model))
        )
    states: dict[UUID, tuple[_State, _Setup | None]] = {}
    for campaign_id in ids:
        setups = seen.get(campaign_id, set())
        models = {model for _, model in setups}
        digests = {digest for digest, _ in setups}
        # Wait for a comparable grade or tile repair without storing a publish error.
        if campaign_id in marked:
            states[campaign_id] = ("blocked", None)
        # One setup is one digest: image kind and continuation follow each task and
        # are outside a round's identity (`ROUND_EXCLUDED_PATHS`, 2026-11-12).
        elif len(models) != 1 or len(digests) != 1:
            states[campaign_id] = ("split", None)
        else:
            states[campaign_id] = ("ready", (digests.pop(), models.pop()))
    return states


async def _read(
    session: AsyncSession, campaign_id: UUID
) -> tuple[Campaign | None, _State, _Setup | None]:
    """The campaign, read past a stale copy, and whether it can publish: complete and
    unpublished, no score marked not comparable, one setup across its tasks."""
    campaign = await session.get(Campaign, campaign_id, populate_existing=True)
    if (
        campaign is None
        or campaign.status != "complete"
        or campaign.published_at is not None
    ):
        return campaign, "ineligible", None
    state, setup = (await _classify(session, [campaign_id]))[campaign_id]
    return campaign, state, setup


def _next_error(state: _State, *, failed: bool, current: str | None) -> str | None:
    """The publish error the board shows next for a campaign not stamped: set, cleared
    or, for an ineligible one or a ready one that did not fail, left as *current*."""
    if state == "blocked":
        return None
    if state == "split":
        return _NOT_PUBLISHED
    return _PUBLISH_FAILED if failed and state == "ready" else current


def _record(campaign: Campaign | None, state: _State, *, failed: bool) -> None:
    """Store, or clear, the publish error the board shows for a campaign not stamped."""
    if campaign is not None:
        campaign.publish_error = _next_error(
            state, failed=failed, current=campaign.publish_error
        )


async def _stage_group(
    session: AsyncSession, dataset_id: UUID, model: tuple[str, str, str, str]
) -> None:
    """Add a campaign's setup to its dataset's Community group and mark the boards."""
    group_id = await publish_campaign_group(session, dataset_id, model)
    if group_id is not None:
        await mark_dataset_boards(session, dataset_id, {group_id})


async def publish_campaign(
    session: AsyncSession, campaign_id: UUID, now: datetime
) -> bool:
    """Publish one campaign: stage its group and marks, lock its row, recheck and stamp
    it in one commit; True only for the call that stamped it."""
    return await publish_campaign_outcome(session, campaign_id, now) == "published"


async def publish_campaign_outcome(
    session: AsyncSession, campaign_id: UUID, now: datetime
) -> _PublishOutcome:
    """Publish one campaign or say whether its durable ask must retry."""
    dataset_id = await session.scalar(
        sa.select(Campaign.dataset_id).where(Campaign.campaign_id == campaign_id)
    )
    savepoint: AsyncSessionTransaction | None = None
    staged: _Setup | None = None
    failed = False
    # A custom benchmark's leaderboard pools its run groups by membership, so its
    # campaign saves no group; a dataset's group is staged before the campaign lock.
    if dataset_id is not None:
        await lock_dataset_groups(session, dataset_id)
        _, _, staged = await _read(session, campaign_id)
        if staged is not None:
            savepoint = await session.begin_nested()
            try:
                await _stage_group(session, dataset_id, staged[1])
            except Exception:
                logger.exception("campaign %s failed to publish", campaign_id)
                await savepoint.rollback()
                savepoint, failed = None, True
    # FOR NO KEY UPDATE, not the key share `hold_campaigns` takes: a second publisher
    # waits here and rereads `published_at` set, so it stamps nothing.
    await lock_campaigns(session, [campaign_id])
    campaign, state, setup = await _read(session, campaign_id)
    # Ready only under the lock stages no group, and marks cannot be taken after the
    # campaign lock (`lock_order`), so it waits one pass.
    ready = state == "ready" and not failed and (dataset_id is None or setup == staged)
    if campaign is not None and ready:
        if savepoint is not None:
            await savepoint.commit()
        campaign.published_at = now
        campaign.publish_error = None
        await session.commit()
        return "published"
    # The rollback frees the row lock, but the group lock holds to this commit and only
    # the stamp above writes `published_at`, so no one stamps before `_record` commits.
    if savepoint is not None:
        await savepoint.rollback()
    _record(campaign, state, failed=failed)
    await session.commit()
    return "retry" if state == "ready" else "finished"


async def _publish(session: AsyncSession, now: datetime) -> int:
    """Publish each campaign the batched read finds ready, under its own row lock and
    commit; a blocked or split one is written only when its error text changes."""
    due = list(
        await session.scalars(
            sa.select(Campaign)
            .where(Campaign.status == "complete", Campaign.published_at.is_(None))
            .order_by(Campaign.completed_at)
        )
    )
    if not due:
        return 0
    states = await _classify(session, [campaign.campaign_id for campaign in due])
    ready: list[UUID] = []
    for campaign in due:
        state, _ = states[campaign.campaign_id]
        if state == "ready":
            ready.append(campaign.campaign_id)
            continue
        error = _next_error(state, failed=False, current=campaign.publish_error)
        if error != campaign.publish_error:
            # The write waits on a publisher's commit or a score drain's campaign lock;
            # `published_at IS NULL` then skips a campaign stamped since the sort.
            await session.execute(
                sa.update(Campaign)
                .where(
                    Campaign.campaign_id == campaign.campaign_id,
                    Campaign.published_at.is_(None),
                )
                .values(publish_error=error)
            )
            await session.commit()
    published = 0
    # A ready campaign publishes once and leaves `due`; `publish_campaign` rereads it
    # under the group lock because the sort above was taken before any lock.
    for campaign_id in ready:
        published += await publish_campaign(session, campaign_id, now)
    return published


async def has_pending_campaign_work(session: AsyncSession) -> bool:
    """Cheap single-query gate before residual campaign/comparison safety repair."""
    live_or_unpublished = sa.exists().where(
        sa.or_(
            Campaign.status.in_(("filling", "open")),
            sa.and_(Campaign.status == "complete", Campaign.published_at.is_(None)),
        )
    )
    stale_cells = (
        sa.select(sa.literal(1))
        .select_from(CampaignTask)
        .join(RunGroup, RunGroup.group_id == CampaignTask.group_id)
        .join(JobSubmission, JobSubmission.job_id == CampaignTask.job_id)
        .where(*_stale_cell_where())
        .exists()
    )
    deleted_carry = sa.exists().where(
        CampaignTask.group_id.is_(None),
        carried_tile(),
        CampaignTask.trial_id.is_(None),
    )
    lost_carry = lost_carries().with_only_columns(sa.literal(1)).exists()
    missing_verdict = sa.exists().where(
        RunGroup.comparison_id.is_not(None),
        ~sa.exists().where(ComparisonVerdict.comparison_id == RunGroup.comparison_id),
    )
    cutoff = sa.func.clock_timestamp() - ABANDONED_AFTER
    overdue_start = sa.exists().where(pending_start(), Campaign.created_at <= cutoff)
    overdue_claim = sa.exists().where(
        pending_claim(), CampaignTask.claimed_at <= cutoff
    )
    return bool(
        await session.scalar(
            sa.select(
                sa.or_(
                    live_or_unpublished,
                    stale_cells,
                    deleted_carry,
                    lost_carry,
                    missing_verdict,
                    overdue_start,
                    overdue_claim,
                )
            )
        )
    )


async def reconcile_campaigns(session: AsyncSession) -> int:
    """Repair missed campaign cells, expire overdue deadlines, and publish ready
    campaigns; returns how many it published."""
    # Imported here because the projection reaches this module through the boards.
    from ge_api.services.score_projection import project_before_locks

    now = await database_now(session)
    # Families before the key share, so an end holding one never waits on this pass.
    await project_before_locks(session)
    # Campaign before tile, the order a claim and a task fix lock in: a pass that held
    # a tile while it waited for its campaign would deadlock with a fix.
    await hold_campaigns(session)
    # Own-group restores commit first, as a join's entry does, so no carry insert waits
    # holding a restored tile; they show only finished tiles, which no join can claim.
    if restored := await readopt_open_returned(session, now):
        # Counts only, so no campaign completes before the steps below reopen a carry.
        await recount_campaigns(session, restored, settle=False)
    # Commit even without a restore so timed expiry holds none of the restore locks.
    await session.commit()
    # Count expiry's carries now and settle after repairing the remaining carries.
    await expire_due_campaigns(session, now, settle=False)
    # Keep the pass's original cutoff, and project before taking the repair locks.
    await project_before_locks(session)
    await hold_campaigns(session)
    repaired = await _repair_cells(session)
    freed = await _free_abandoned(session, now)
    refollowed = await _refollow_carried(session, now)
    adopted = await adopt_scored(session, skip_locked=True)
    touched = repaired | freed | refollowed | adopted
    # Activation recounts starters. The sweep may hold a tile their expiry is deleting.
    ids = await session.scalars(
        sa.select(Campaign.campaign_id).where(
            Campaign.status != "starting",
            sa.or_(
                Campaign.status.in_(("filling", "open")),
                Campaign.campaign_id.in_(touched),
            ),
        )
    )
    if due := set(ids):
        await recount_campaigns(
            session, due, comparison_changed=freed | refollowed | adopted
        )
    await session.commit()
    published = await _publish(session, now)
    # Review finding shown invalid: `recounted` counts every filling or open campaign on
    # purpose, so zeros in the other fields are what show the event paths left no repair
    # (okf/architectures/campaigns.md says so); a stricter count would add a query.
    logger.info(
        "campaign sweep restored=%d repaired=%d freed=%d refollowed=%d adopted=%d"
        " recounted=%d published=%d",
        len(restored),
        len(repaired),
        len(freed),
        len(refollowed),
        len(adopted),
        len(due),
        published,
    )
    return published
