"""One batched pass across every campaign: repair what a commit missed, free what a
crash left and publish the finished ones. No campaign or cell has a timer of its own."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, AsyncSessionTransaction
from sqlalchemy.orm import aliased

from ge_api.db.base import uuid_array
from ge_api.db.clock import database_now
from ge_api.db.tables import (
    Campaign,
    CampaignTask,
    JobSubmission,
    RunGroup,
    RunGroupAttemptExecution,
    ScoreRefreshQueue,
    Trial,
    TrialOutcome,
    User,
)
from ge_api.services.analyze_stats import mark_dataset_boards
from ge_api.services.campaign_cells import (
    CARRIED_GRADE_COLUMNS,
    CELL_COLUMNS,
    LIVE_STATUSES,
    NOT_COMPARABLE,
    finished_cells,
    follow_carried,
    follow_new_versions,
    open_cell,
    recompute_cells,
    recount_campaigns,
)
from ge_api.services.campaigns import adopt_scored, contributor_ref, hold_campaigns
from ge_api.services.dataset_groups import lock_dataset_groups, publish_campaign_group
from ge_api.services.dataset_leaderboard import contributor_label
from ge_api.services.lock_order import lock_campaigns
from ge_api.services.visibility import carried_tile, carried_trial_clause
from ge_core.ports.runner import RunStatus

logger = logging.getLogger(__name__)

#: How long a claim may wait for its launch, and a start for its first commit, before
#: both count as abandoned; a slower join finds its claims gone and is refused.
ABANDONED_AFTER = timedelta(minutes=15)
_FINISHED_JOB = (RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED)
_NOT_PUBLISHED = "this campaign's tasks ran under more than one setup"
_PUBLISH_FAILED = "the leaderboard group could not be saved"
_State = Literal["ineligible", "blocked", "split", "ready"]
#: A campaign's one setup: its digest and (harness, version, provider, model).
_Setup = tuple[str, tuple[str, str, str, str]]


async def _repair_cells(session: AsyncSession) -> set[UUID]:
    """Recompute each live cell whose job finished, and each marked one whose trial now
    counts, in one read across all campaigns; a queued score or a locked row is left."""
    # A regrade is another trial of the held one's family, so the grade that counts
    # is found by the family's root.
    held = sa.orm.aliased(TrialOutcome)
    counted = sa.exists().where(
        held.trial_id == CampaignTask.trial_id,
        TrialOutcome.root_trial_id == held.root_trial_id,
        TrialOutcome.authoritative,
        TrialOutcome.eligible,
    )
    stale = (
        await session.execute(
            sa.select(*CELL_COLUMNS)
            .join(RunGroup, RunGroup.group_id == CampaignTask.group_id)
            .join(JobSubmission, JobSubmission.job_id == CampaignTask.job_id)
            .where(
                sa.or_(
                    sa.and_(
                        CampaignTask.state.in_(("claimed", "running")),
                        JobSubmission.status.in_(_FINISHED_JOB),
                    ),
                    sa.and_(
                        CampaignTask.state == "finished",
                        CampaignTask.last_failure == NOT_COMPARABLE,
                        counted,
                    ),
                ),
                ~sa.exists().where(ScoreRefreshQueue.job_id == CampaignTask.job_id),
            )
            .order_by(CampaignTask.campaign_id, CampaignTask.ordinal)
            .with_for_update(of=CampaignTask, skip_locked=True)
        )
    ).all()
    return await recompute_cells(session, stale) if stale else set()


async def _free_abandoned(session: AsyncSession, now: datetime) -> set[UUID]:
    """Reopen every old claim with no group, an ended campaign's too, and a purged
    group's cell or carried tile, whose key the purge cleared."""
    freed = await session.execute(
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
        .returning(CampaignTask.campaign_id, CampaignTask.task_id)
    )
    tiles = [(campaign_id, task_id) for campaign_id, task_id in freed]
    await follow_new_versions(session, tiles)
    return {campaign_id for campaign_id, _ in tiles}


async def _refollow_carried(session: AsyncSession, now: datetime) -> set[UUID]:
    """Follow each carried tile whose trial stops counting or may no longer hold a
    tile, as a regrade event would: a purge or a visibility change never reaches it."""
    held, graded = aliased(TrialOutcome), aliased(TrialOutcome)
    counted = sa.exists().where(
        TrialOutcome.trial_id == CampaignTask.trial_id,
        TrialOutcome.authoritative,
        TrialOutcome.eligible,
        TrialOutcome.score_reward.is_not(None),
    )
    rows = (
        await session.execute(
            sa.select(
                CampaignTask.campaign_id,
                CampaignTask.task_id,
                graded.trial_id.label("graded_trial"),
                graded.job_id.label("graded_job"),
                graded.eligible.label("graded_eligible"),
                graded.score_reward.label("graded_reward"),
                graded.finished_at.label("graded_at"),
                graded.evaluation_config_digest.label("graded_digest"),
                held.evaluation_config_digest.label("held_digest"),
                *CARRIED_GRADE_COLUMNS,
            )
            .join(Campaign, Campaign.campaign_id == CampaignTask.campaign_id)
            .outerjoin(held, held.trial_id == CampaignTask.trial_id)
            .outerjoin(
                graded,
                sa.and_(
                    graded.root_trial_id == held.root_trial_id, graded.authoritative
                ),
            )
            .outerjoin(Trial, Trial.trial_id == graded.trial_id)
            # `Trial` is the graded outcome's trial: the held one whenever `counted`.
            .where(
                carried_tile(),
                CampaignTask.trial_id.is_not(None),
                ~sa.and_(counted, carried_trial_clause(Campaign.custom_benchmark_id)),
            )
            .with_for_update(of=CampaignTask, skip_locked=True)
        )
    ).all()
    return await follow_carried(session, rows, now) if rows else set()


async def _readopt_returned(session: AsyncSession, now: datetime) -> set[UUID]:
    """Finish each handed-back task on the run group of its campaign that scored it,
    so a score that lands or counts after the hand-back is never run again."""
    # Review finding shown invalid: a scored trial the leaderboard cannot count yet is
    # adopted on purpose (owner's rule, 2026-11-11: a campaign's own scored run always
    # counts), and the claim it restores is the one its group's launch already passed.
    scored = sa.exists().where(
        RunGroupAttemptExecution.group_id == RunGroup.group_id,
        RunGroupAttemptExecution.task_id == CampaignTask.task_id,
        Trial.job_id == RunGroupAttemptExecution.job_id,
        TrialOutcome.root_trial_id == Trial.trial_id,
        TrialOutcome.authoritative,
        TrialOutcome.outcome_class == "scored",
    )
    # A tile someone re-claimed is not open, and one moved to a newer task version
    # has no run of that version, so neither is read here.
    returned = (
        await session.execute(
            sa.select(
                CampaignTask.campaign_id,
                CampaignTask.task_id,
                RunGroup.group_id,
                RunGroup.n_attempts,
                RunGroup.submitted_by,
                RunGroup.created_at,
                User.display_name,
            )
            .join(Campaign, Campaign.campaign_id == CampaignTask.campaign_id)
            .join(RunGroup, RunGroup.campaign_id == CampaignTask.campaign_id)
            .join(User, User.user_id == RunGroup.submitted_by)
            .where(
                CampaignTask.state == "open",
                CampaignTask.return_count > 0,
                Campaign.status.in_(LIVE_STATUSES),
                scored,
            )
            .order_by(
                CampaignTask.campaign_id, CampaignTask.ordinal, RunGroup.created_at
            )
            .with_for_update(of=CampaignTask, skip_locked=True)
        )
    ).all()
    if not returned:
        return set()
    finished = await finished_cells(
        session, {(row.group_id, row.task_id): row.n_attempts for row in returned}
    )
    adopted: set[tuple[UUID, UUID]] = set()
    for row in returned:
        tile = (row.campaign_id, row.task_id)
        cell = finished.get((row.group_id, row.task_id))
        if cell is None or tile in adopted:
            continue
        adopted.add(tile)
        await session.execute(
            sa.update(CampaignTask)
            .where(
                CampaignTask.campaign_id == row.campaign_id,
                CampaignTask.task_id == row.task_id,
            )
            .values(
                **cell,
                group_id=row.group_id,
                contributor_user_id=row.submitted_by,
                contributor_ref=contributor_ref(row.campaign_id, row.submitted_by),
                contributor_label=contributor_label(row.display_name, attributed=True),
                claimed_at=row.created_at,
                updated_at=now,
            )
        )
    return {campaign_id for campaign_id, _ in adopted}


async def _classify(
    session: AsyncSession, ids: list[UUID]
) -> dict[UUID, tuple[_State, _Setup | None]]:
    """Whether each of *ids* can publish, from two reads across all of them: which hold
    a score marked not comparable, and which setups each one's trials ran under."""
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
    for campaign_id, digest, harness, version, provider, model in await session.execute(
        sa.select(
            CampaignTask.campaign_id,
            Trial.evaluation_config_digest,
            config["harness"].astext,
            config["harness_version"].astext,
            config["model_provider"].astext,
            config["model_name"].astext,
        )
        .join(Trial, Trial.trial_id == CampaignTask.trial_id)
        .where(CampaignTask.campaign_id == sa.any_(ids_array))
        .distinct()
    ):
        seen.setdefault(campaign_id, set()).add(
            (digest, (harness, version, provider, model))
        )
    states: dict[UUID, tuple[_State, _Setup | None]] = {}
    for campaign_id in ids:
        setups = seen.get(campaign_id, set())
        models = {model for _, model in setups}
        digests = {digest for digest, _ in setups}
        # Publishing now would leave a finished task's score out of the round; the
        # board counts the marked tiles itself, so waiting is not stored as an error.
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
        return True
    # The rollback frees the row lock, but the group lock holds to this commit and only
    # the stamp above writes `published_at`, so no one stamps before `_record` commits.
    if savepoint is not None:
        await savepoint.rollback()
    _record(campaign, state, failed=failed)
    await session.commit()
    return False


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
            # No row lock: the `published_at IS NULL` guard skips a campaign another
            # sweep stamped since the sort, so no published campaign keeps this error.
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


async def reconcile_campaigns(session: AsyncSession) -> int:
    """The `campaign-reconcile` pass; returns how many campaigns it published."""
    # Imported here because the projection reaches this module through the boards.
    from ge_api.services.score_projection import project_before_locks

    now = await database_now(session)
    # Families before the key share, so an end holding one never waits on this pass.
    await project_before_locks(session)
    # Campaign before tile, the order a claim and a task fix lock in: a pass that held
    # a tile while it waited for its campaign would deadlock with a fix.
    await hold_campaigns(session)
    touched = (
        await _repair_cells(session)
        | await _free_abandoned(session, now)
        | await _refollow_carried(session, now)
        | await _readopt_returned(session, now)
        | await adopt_scored(session)
    )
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
