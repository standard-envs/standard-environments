"""A campaign's live cells: each claimed task follows its job and score inside the
commit that changed them, and the campaign's counts are recounted once per drain."""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.base import in_arrays, uuid_array
from ge_api.db.session import wake_dispatcher_on_commit
from ge_api.db.tables import (
    Campaign,
    CampaignFollowAsk,
    CampaignTask,
    CustomBenchmarkTask,
    JobSubmission,
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptSlot,
    Task,
    Trial,
    TrialOutcome,
    User,
)
from ge_api.services.dataset_leaderboard import contributor_label
from ge_api.services.evaluation_config import same_judge
from ge_api.services.lock_order import LockOrderError, lock_campaigns, note_key_shares
from ge_api.services.run_group_settlement import awaiting_automatic_retry
from ge_api.services.visibility import carried_tile, carried_trial_clause
from ge_core.ports.runner import RunStatus

logger = logging.getLogger(__name__)

#: A campaign still taking tasks: pledges held while it fills, launches once it runs.
LIVE_STATUSES = ("filling", "open")
#: A campaign whose pinned tiles may still run: a start before it goes live, then live.
PINNED_STATUSES = ("starting", *LIVE_STATUSES)

#: On an open tile, why its task came back; on a finished one, the mark that its score
#: is not on the leaderboard yet, which holds the campaign's publish.
NOT_COMPARABLE = "not_comparable"

#: Whether a carried tile may rest on the graded `Trial`, and the judges to compare,
#: for `follow_carried`; the query joins `Campaign` and that trial.
CARRIED_GRADE_COLUMNS = (
    carried_trial_clause(Campaign.custom_benchmark_id).label("graded_readable"),
    Trial.evaluation_config["judge"].label("graded_judge"),
    Campaign.setup["judge"].label("locked_judge"),
)

#: A cell's fields, read with the attempts its group owes, for one recompute.
CELL_COLUMNS = (
    CampaignTask.campaign_id,
    CampaignTask.task_id,
    CampaignTask.group_id,
    CampaignTask.state,
    CampaignTask.job_id,
    CampaignTask.trial_id,
    CampaignTask.reward,
    CampaignTask.finished_at,
    CampaignTask.last_failure,
    RunGroup.n_attempts,
)


@dataclass(slots=True)
class _Attempts:
    """What the claiming group has done for one task so far."""

    active: bool = False
    started: bool = False
    cancelled: bool = False
    job_id: UUID | None = None
    #: (finished_at, trial_id, job_id, reward) of each scored attempt.
    scores: list[tuple[datetime, UUID, UUID, float]] = field(default_factory=list)
    #: Whether a scored attempt is one the leaderboard cannot count yet.
    uncounted: bool = False
    #: Why the first uncounted attempt failed, as a fixed label, never error text.
    failure: str | None = None


def _pairs_clause(pairs: Sequence[tuple[UUID, UUID]]) -> sa.ColumnElement[bool]:
    """Executions of these (group, task) pairs, as two array binds of any size."""
    return in_arrays(
        (RunGroupAttemptExecution.group_id, RunGroupAttemptExecution.task_id),
        uuid_array(group for group, _ in pairs),
        uuid_array(task for _, task in pairs),
    )


async def _attempts(
    session: AsyncSession, pairs: Sequence[tuple[UUID, UUID]]
) -> dict[tuple[UUID, UUID], _Attempts]:
    """Each pair's current jobs and its authoritative outcomes, in two reads: a retry
    replaces a slot's job, and a replaced trial never counts."""
    seen: dict[tuple[UUID, UUID], _Attempts] = {}
    current = await session.execute(
        sa.select(
            RunGroupAttemptSlot.group_id,
            RunGroupAttemptSlot.task_id,
            JobSubmission.job_id,
            JobSubmission.status,
            awaiting_automatic_retry().label("awaiting"),
        )
        .join(
            RunGroupAttemptCurrentExecution,
            RunGroupAttemptCurrentExecution.slot_id == RunGroupAttemptSlot.slot_id,
        )
        .join(
            RunGroupAttemptExecution,
            sa.and_(
                RunGroupAttemptExecution.slot_id
                == RunGroupAttemptCurrentExecution.slot_id,
                RunGroupAttemptExecution.attempt_number
                == RunGroupAttemptCurrentExecution.attempt_number,
            ),
        )
        .join(
            JobSubmission,
            JobSubmission.job_id == RunGroupAttemptCurrentExecution.job_id,
        )
        .where(_pairs_clause(pairs))
    )
    for group_id, task_id, job_id, status, awaiting in current:
        attempts = seen.setdefault((group_id, task_id), _Attempts())
        running = status in (RunStatus.PENDING, RunStatus.RUNNING)
        attempts.active = attempts.active or running or bool(awaiting)
        attempts.started = attempts.started or status is not RunStatus.PENDING
        attempts.cancelled = attempts.cancelled or status is RunStatus.CANCELLED
        if attempts.job_id is None or running:
            attempts.job_id = job_id
    jobs = (
        sa.select(
            RunGroupAttemptExecution.group_id,
            RunGroupAttemptExecution.task_id,
            RunGroupAttemptExecution.job_id,
        )
        .where(_pairs_clause(pairs))
        .distinct()
        .subquery()
    )
    replaced = sa.select(RunGroupAttemptExecution.replaces_trial_id).where(
        _pairs_clause(pairs),
        RunGroupAttemptExecution.replaces_trial_id.is_not(None),
    )
    outcomes = await session.execute(
        sa.select(
            jobs.c.group_id,
            jobs.c.task_id,
            TrialOutcome.trial_id,
            TrialOutcome.job_id,
            TrialOutcome.eligible,
            TrialOutcome.score_reward,
            TrialOutcome.outcome_class,
            TrialOutcome.finished_at,
            _scored_outcome().label("scored"),
        )
        .join(Trial, Trial.job_id == jobs.c.job_id)
        .join(TrialOutcome, TrialOutcome.root_trial_id == Trial.trial_id)
        .where(TrialOutcome.authoritative, Trial.trial_id.not_in(replaced))
        .order_by(TrialOutcome.finished_at, TrialOutcome.trial_id)
    )
    for (
        group_id,
        task_id,
        trial_id,
        job_id,
        eligible,
        reward,
        kind,
        finished,
        scored,
    ) in outcomes:
        attempts = seen.setdefault((group_id, task_id), _Attempts())
        # A scored run fills its task before a round can hold it (23 such production
        # trials, 2026-11-11, lacked only their record). Review finding shown invalid:
        # `eligible` is the trial's own, never relative to this campaign's round, so
        # a trial of another judge or lane was already counted here before.
        if scored:
            attempts.scores.append((finished, trial_id, job_id, reward))
            attempts.uncounted = attempts.uncounted or not eligible
        elif attempts.failure is None:
            attempts.failure = NOT_COMPARABLE if reward is not None else kind
    return seen


def open_cell(now: datetime) -> dict[str, Any]:
    """The columns that put a task back in the pool with nothing of its last holder."""
    return {
        "state": "open",
        "contributor_user_id": None,
        "contributor_ref": None,
        "contributor_label": None,
        "group_id": None,
        "join_key": None,
        "job_id": None,
        "trial_id": None,
        "reward": None,
        "claimed_at": None,
        "finished_at": None,
        "updated_at": now,
    }


async def follow_new_versions(
    session: AsyncSession, tiles: Collection[tuple[UUID, UUID]]
) -> None:
    """Point each open (campaign, task) tile in *tiles* at the newest version of its
    task its campaign's benchmark holds; a moved tile starts with no returns."""
    if not tiles:
        return
    # No campaign lock: a reopen already holds its tile, and a push locks the campaign
    # first; a reopen racing a push's commit follows at that tile's next reopen.
    current, newer, other = aliased(Task), aliased(Task), aliased(CampaignTask)
    moves = await session.execute(
        sa.select(CampaignTask.campaign_id, CampaignTask.task_id, newer.task_id)
        .join(Campaign, Campaign.campaign_id == CampaignTask.campaign_id)
        .join(current, current.task_id == CampaignTask.task_id)
        .join(
            CustomBenchmarkTask,
            CustomBenchmarkTask.benchmark_id == Campaign.custom_benchmark_id,
        )
        # Review finding shown invalid: a published benchmark holds no unapproved
        # generated version to move to. Appends check approval, and a repoint's version
        # comes from a push, save or import, none of which writes an origin row.
        .join(
            newer,
            sa.and_(
                newer.task_id == CustomBenchmarkTask.task_id,
                newer.digest == CustomBenchmarkTask.task_digest,
                newer.org == current.org,
                newer.name == current.name,
                newer.version > current.version,
            ),
        )
        .where(
            in_arrays(
                (CampaignTask.campaign_id, CampaignTask.task_id),
                uuid_array(campaign for campaign, _ in tiles),
                uuid_array(task for _, task in tiles),
            ),
            CampaignTask.state == "open",
            Campaign.status.in_(PINNED_STATUSES),
            # Review finding shown invalid: a benchmark holding two versions of one task
            # would move a tile to the added one, and production holds no such pair
            # across its custom benchmarks (read 2026-11-10).
        )
        .order_by(CampaignTask.campaign_id, CampaignTask.task_id, newer.version.desc())
        .distinct(CampaignTask.campaign_id, CampaignTask.task_id)
    )
    # Review finding shown invalid: one UPDATE per move lets each see the last, so the
    # not-exists guard holds; a push moves one tile per live campaign, and a reopen only
    # the tiles whose task has a newer member.
    for campaign_id, task_id, newest in moves.all():
        await session.execute(
            sa.update(CampaignTask)
            .where(
                CampaignTask.campaign_id == campaign_id,
                CampaignTask.task_id == task_id,
                CampaignTask.state == "open",
                ~sa.exists().where(
                    other.campaign_id == campaign_id, other.task_id == newest
                ),
            )
            .values(
                task_id=newest,
                return_count=0,
                last_failure=None,
                updated_at=sa.func.now(),
            )
        )


def emptied_campaigns(benchmark_ids: Collection[UUID]) -> sa.Select[tuple[Campaign]]:
    """The live campaigns on these benchmarks whose benchmark now lists no task."""
    return (
        sa.select(Campaign)
        .where(
            Campaign.custom_benchmark_id == sa.any_(uuid_array(benchmark_ids)),
            Campaign.status.in_(LIVE_STATUSES),
            ~_lists_a_task(),
        )
        .order_by(Campaign.campaign_id)
    )


async def cancel_unpaired_jobs(
    session: AsyncSession, benchmark_ids: Collection[UUID]
) -> None:
    """Ask each queued job on a tile no member pairs with any more to stop, before the
    marks, so a filling campaign's pledge never starts for a task that left."""
    listing = list(
        await session.scalars(
            sa.select(Campaign.campaign_id).where(
                Campaign.custom_benchmark_id == sa.any_(uuid_array(benchmark_ids)),
                Campaign.status.in_(PINNED_STATUSES),
                _lists_a_task(),
            )
        )
    )
    if not listing:
        return
    _, tiles, _, paired = _pairing(uuid_array(listing))
    # A join binds its jobs under a key share on the benchmark row, which a member edit
    # holds FOR UPDATE, so no job binds to a dropped tile after this.
    jobs = await session.scalars(
        sa.select(JobSubmission)
        .where(
            JobSubmission.job_id.in_(
                sa.select(tiles.c.job_id).where(~sa.exists().where(paired))
            ),
            JobSubmission.status == RunStatus.PENDING,
            JobSubmission.terminal_status.is_(None),
            JobSubmission.cancel_requested_at.is_(None),
        )
        .order_by(JobSubmission.job_id)
        .with_for_update(key_share=True)
    )
    now = datetime.now(UTC)
    for job in jobs:
        job.cancel_requested_at = now


def _lists_a_task() -> sa.Exists:
    """Whether the campaign's benchmark lists at least one task."""
    return sa.exists().where(
        CustomBenchmarkTask.benchmark_id == Campaign.custom_benchmark_id
    )


async def follow_members(
    session: AsyncSession,
    benchmark_ids: Collection[UUID],
    projected: Collection[UUID] = (),
) -> None:
    """Bring each pinned campaign on these benchmarks to its member list, after the
    deferred *projected* jobs' campaign step; their comparisons run last."""
    # Review finding shown invalid: these import late because the campaign service
    # imports this module at load; moving `adopt_scored` here would move the setup
    # readers it shares with a start and a join.
    from ge_api.services.campaigns import adopt_scored, close_campaigns
    from ge_api.services.comparison_verdicts import follow_comparisons

    pinned = sa.select(Campaign.campaign_id).where(
        Campaign.custom_benchmark_id == sa.any_(uuid_array(benchmark_ids)),
        Campaign.status.in_(PINNED_STATUSES),
    )
    await follow_queued_jobs(session, projected, list(await session.scalars(pinned)))
    # FOR UPDATE waits out a join's key share, so no claim reads a tile this rewrites.
    campaigns = list(
        await session.scalars(pinned.order_by(Campaign.campaign_id).with_for_update())
    )
    # One whose benchmark lost every member ends as a closed benchmark's does, tiles and
    # all; `cancel_departing_runs` cancelled its groups before the marks.
    if emptied := list(await session.scalars(emptied_campaigns(benchmark_ids))):
        await close_campaigns(session, emptied)
    # Review finding shown invalid: no savepoint, as `repoint_members` moves tiles; a
    # skipped rewrite would leave a removed task claimable, so a fault fails the edit.
    if campaigns:
        gained = await _match_members(session, campaigns)
        if gained:
            await adopt_scored(session, gained)
        await recount_campaigns(session, campaigns)
    await follow_comparisons(session, projected)


async def _match_members(session: AsyncSession, campaign_ids: list[UUID]) -> set[UUID]:
    """Pair tiles with members by family, drop each unpaired tile, open one per unpaired
    member, renumber and set totals; returns the campaigns that grew."""
    ids = uuid_array(campaign_ids)
    # A start between its reserve and its pin has no tiles, and its pin copies the list;
    # an emptied benchmark's campaigns keep theirs, as a closed benchmark's do.
    tiled_ids = list(
        await session.scalars(
            sa.select(CampaignTask.campaign_id)
            .join(Campaign, Campaign.campaign_id == CampaignTask.campaign_id)
            .where(CampaignTask.campaign_id == sa.any_(ids), _lists_a_task())
            .distinct()
        )
    )
    if not tiled_ids:
        return set()
    tiled = uuid_array(tiled_ids)
    members, tiles, ranked, paired = _pairing(tiled)
    sync = {"synchronize_session": False}
    # Review finding shown invalid: a departed family's tile goes in every state, as the
    # principal asked (2026-11-21); its score leaves, and a late run lands on no tile.
    await session.execute(
        sa.delete(CampaignTask)
        .where(
            sa.tuple_(CampaignTask.campaign_id, CampaignTask.task_id).in_(
                sa.select(tiles.c.campaign_id, tiles.c.task_id).where(
                    ~sa.exists().where(paired)
                )
            )
        )
        .execution_options(**sync)
    )
    # The (campaign, ordinal) key checks each row at once, so every ordinal moves above
    # all final ones (0..members-1) and above every old one before the renumber.
    top, listed_count = (
        await session.execute(
            sa.select(
                sa.select(sa.func.coalesce(sa.func.max(CampaignTask.ordinal), 0) + 1)
                .where(CampaignTask.campaign_id == sa.any_(tiled))
                .scalar_subquery(),
                sa.select(sa.func.count()).select_from(members).scalar_subquery(),
            )
        )
    ).one()
    shift = top + listed_count
    await session.execute(
        sa.update(CampaignTask)
        .where(CampaignTask.campaign_id == sa.any_(tiled))
        .values(ordinal=CampaignTask.ordinal + shift)
        .execution_options(**sync)
    )
    gained = await session.scalars(
        sa.insert(CampaignTask)
        .from_select(
            ["campaign_id", "task_id", "ordinal", "task_name", "state"],
            sa.select(
                ranked.c.campaign_id,
                ranked.c.task_id,
                2 * shift + ranked.c.ordinal,
                ranked.c.name,
                sa.literal("open"),
            ).where(~sa.exists().where(paired)),
        )
        .returning(CampaignTask.campaign_id)
    )
    gained_ids = set(gained)
    # Read after the insert, every tile pairs with one member and takes its place.
    place = (
        sa.select(
            tiles.c.campaign_id,
            tiles.c.task_id,
            (
                sa.func.row_number().over(
                    partition_by=tiles.c.campaign_id, order_by=ranked.c.ordinal
                )
                - 1
            ).label("ordinal"),
        )
        .join(ranked, paired)
        .subquery("place")
    )
    await session.execute(
        sa.update(CampaignTask)
        .where(
            CampaignTask.campaign_id == place.c.campaign_id,
            CampaignTask.task_id == place.c.task_id,
        )
        .values(ordinal=place.c.ordinal, updated_at=sa.func.now())
        .execution_options(**sync)
    )
    total = (
        sa.select(sa.func.count())
        .where(CampaignTask.campaign_id == Campaign.campaign_id)
        .scalar_subquery()
    )
    await session.execute(
        sa.update(Campaign)
        .where(
            Campaign.campaign_id == sa.any_(tiled),
            Campaign.task_total != total,
        )
        .values(task_total=total, updated_at=sa.func.now())
        .execution_options(**sync)
    )
    return gained_ids


def _pairing(
    tiled: Any,
) -> tuple[sa.Subquery, sa.Subquery, sa.Subquery, sa.ColumnElement[bool]]:
    """The *tiled* campaigns' members, tiles and ranked members, and the clause that
    pairs a tile with its member; a tile with no partner leaves its campaign."""
    held, listed = aliased(Task, name="tile_task"), aliased(Task, name="member_task")
    members = (
        sa.select(
            Campaign.campaign_id,
            CustomBenchmarkTask.task_id,
            CustomBenchmarkTask.ordinal,
            listed.org,
            listed.name,
        )
        .join(
            CustomBenchmarkTask,
            CustomBenchmarkTask.benchmark_id == Campaign.custom_benchmark_id,
        )
        .join(
            listed,
            sa.and_(
                listed.task_id == CustomBenchmarkTask.task_id,
                listed.digest == CustomBenchmarkTask.task_digest,
            ),
        )
        .where(Campaign.campaign_id == sa.any_(tiled))
        .subquery("members")
    )
    # A tile pairs with one family member, as `_pin` tiles each version: a listed one
    # its own row, then one a swap left on a finished or claimed tile an unheld row.
    tile_listed = (
        sa.exists()
        .where(
            members.c.campaign_id == CampaignTask.campaign_id,
            members.c.task_id == CampaignTask.task_id,
        )
        .correlate(CampaignTask)
    )
    tiles = (
        sa.select(
            CampaignTask.campaign_id,
            CampaignTask.task_id,
            CampaignTask.job_id,
            held.org,
            held.name,
            _family_rank(
                (CampaignTask.campaign_id, held.org, held.name),
                tile_listed,
                CampaignTask.task_id,
                CampaignTask.ordinal,
            ),
        )
        .outerjoin(held, held.task_id == CampaignTask.task_id)
        .where(CampaignTask.campaign_id == sa.any_(tiled))
        .subquery("tiles")
    )
    member_held = (
        sa.exists()
        .where(
            CampaignTask.campaign_id == members.c.campaign_id,
            CampaignTask.task_id == members.c.task_id,
        )
        .correlate(members)
    )
    ranked = sa.select(
        members,
        _family_rank(
            (members.c.campaign_id, members.c.org, members.c.name),
            member_held,
            members.c.task_id,
            members.c.ordinal,
        ),
    ).subquery("ranked")
    paired = sa.and_(
        tiles.c.campaign_id == ranked.c.campaign_id,
        tiles.c.org == ranked.c.org,
        tiles.c.name == ranked.c.name,
        tiles.c.rank == ranked.c.rank,
    )
    return members, tiles, ranked, paired


def _family_rank(
    family: tuple[Any, ...], exact: sa.ColumnElement[bool], task_id: Any, ordinal: Any
) -> sa.Label[int]:
    """Number tiles or members within each campaign family: listed versions first, by
    task so the two sides line up, then the rest in ordinal order."""
    return (
        sa.func.row_number()
        .over(
            partition_by=family,
            order_by=(sa.case((exact, 0), else_=1), sa.case((exact, task_id)), ordinal),
        )
        .label("rank")
    )


def _returned(attempts: _Attempts, now: datetime) -> dict[str, Any]:
    """An open cell with why the task came back."""
    return {
        **open_cell(now),
        "return_count": CampaignTask.return_count + 1,
        "last_failure": attempts.failure
        or ("cancelled" if attempts.cancelled else "failed"),
    }


def _finished(attempts: _Attempts) -> dict[str, Any]:
    """The columns of a task finished on these scores, marked while one is uncounted."""
    rewards = [score[3] for score in attempts.scores]
    return {
        "state": "finished",
        "reward": sum(rewards) / len(rewards),
        "trial_id": attempts.scores[0][1],
        "job_id": attempts.scores[0][2],
        "finished_at": attempts.scores[-1][0],
        "last_failure": NOT_COMPARABLE if attempts.uncounted else None,
    }


async def finished_cells(
    session: AsyncSession, owed: Mapping[tuple[UUID, UUID], int]
) -> dict[tuple[UUID, UUID], dict[str, Any]]:
    """The finished columns of each (group, task) pair in *owed* whose scores cover
    the attempts it owes, by the rule a live cell finishes on."""
    seen = await _attempts(session, list(owed))
    return {
        pair: _finished(seen[pair])
        for pair, attempts in owed.items()
        if pair in seen and len(seen[pair].scores) >= attempts
    }


def contributor_ref(campaign_id: UUID, user_id: str) -> str:
    """Tells contributors apart on one board and cannot link them across campaigns."""
    return hashlib.sha256(f"{campaign_id}:{user_id}".encode()).hexdigest()[:16]


async def hold_campaigns(
    session: AsyncSession, campaign_ids: Collection[UUID] | None = None
) -> sa.ColumnElement[bool]:
    """Hold these campaigns (every live one when None) as a claim does, so no task fix
    moves their open tiles before this commit; hands back the scope it held."""
    scope = (
        Campaign.status.in_(LIVE_STATUSES)
        if campaign_ids is None
        else sa.and_(
            Campaign.campaign_id == sa.any_(uuid_array(campaign_ids)),
            Campaign.status.in_(PINNED_STATUSES),
        )
    )
    held = await session.scalars(
        sa.select(Campaign.campaign_id)
        .where(scope)
        .order_by(Campaign.campaign_id)
        .with_for_update(read=True, key_share=True)
    )
    note_key_shares(session, held)
    return scope


def _scored_outcome() -> sa.ColumnElement[bool]:
    """Whether a `TrialOutcome` scores its task: the one rule `_attempts` finishes a
    cell on and a returned tile is restored on."""
    return sa.and_(
        TrialOutcome.score_reward.is_not(None),
        sa.or_(TrialOutcome.eligible, TrialOutcome.outcome_class == "scored"),
    )


def _group_scored_task() -> tuple[sa.ColumnExpressionArgument[bool], ...]:
    """Conditions for `RunGroup` holding an authoritative score on `CampaignTask`'s
    task, for the caller's `exists` to correlate."""
    return (
        RunGroupAttemptExecution.group_id == RunGroup.group_id,
        RunGroupAttemptExecution.task_id == CampaignTask.task_id,
        Trial.job_id == RunGroupAttemptExecution.job_id,
        TrialOutcome.root_trial_id == Trial.trial_id,
        TrialOutcome.authoritative,
        _scored_outcome(),
    )


def _returned_scored_exists() -> sa.Exists:
    """Whether any run group of `CampaignTask`'s campaign scored its task."""
    return (
        sa.exists()
        .where(RunGroup.campaign_id == CampaignTask.campaign_id, *_group_scored_task())
        .correlate(CampaignTask)
    )


async def returned_finished_tiles(
    session: AsyncSession, tiles: Sequence[tuple[UUID, UUID]]
) -> dict[tuple[UUID, UUID], dict[str, Any]]:
    """Fresh post-lock read of each locked `(campaign_id, task_id)` tile its campaign
    already scored: its finished columns and its original group and contributor."""
    if not tiles:
        return {}
    scored = sa.exists().where(*_group_scored_task()).correlate(RunGroup, CampaignTask)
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
            .join(RunGroup, RunGroup.campaign_id == CampaignTask.campaign_id)
            .join(User, User.user_id == RunGroup.submitted_by)
            .where(
                in_arrays(
                    (CampaignTask.campaign_id, CampaignTask.task_id),
                    uuid_array(campaign_id for campaign_id, _ in tiles),
                    uuid_array(task_id for _, task_id in tiles),
                ),
                scored,
            )
            .order_by(
                CampaignTask.campaign_id,
                CampaignTask.ordinal,
                RunGroup.created_at,
                RunGroup.group_id,
            )
        )
    ).all()
    if not returned:
        return {}
    finished = await finished_cells(
        session, {(row.group_id, row.task_id): row.n_attempts for row in returned}
    )
    restored: dict[tuple[UUID, UUID], dict[str, Any]] = {}
    for row in returned:
        tile = (row.campaign_id, row.task_id)
        cell = finished.get((row.group_id, row.task_id))
        if cell is None or tile in restored:
            continue
        restored[tile] = {
            **cell,
            "group_id": row.group_id,
            "join_key": None,
            "contributor_user_id": row.submitted_by,
            "contributor_ref": contributor_ref(row.campaign_id, row.submitted_by),
            "contributor_label": contributor_label(row.display_name, attributed=True),
            "claimed_at": row.created_at,
        }
    return restored


async def adopt_returned_tiles_locked(
    session: AsyncSession, tiles: Sequence[tuple[UUID, UUID]], now: datetime
) -> set[tuple[UUID, UUID]]:
    """Restore each locked `(campaign_id, task_id)` tile whose own campaign run group
    finished its task; caller holds campaign key share and tile locks."""
    restored = await returned_finished_tiles(session, tiles)
    for (campaign_id, task_id), values in restored.items():
        await session.execute(
            sa.update(CampaignTask)
            .where(
                CampaignTask.campaign_id == campaign_id,
                CampaignTask.task_id == task_id,
            )
            .values(**values, updated_at=now)
        )
    return set(restored)


async def adopt_returned_locked(
    session: AsyncSession, tiles: Sequence[tuple[UUID, UUID]], now: datetime
) -> set[UUID]:
    """Campaign IDs touched by `adopt_returned_tiles_locked`."""
    # Review finding shown invalid: not a second name for one fact. Four callers recount
    # by campaign ID, and `_claim`'s checked-returned path needs the tiles themselves.
    return {
        campaign_id
        for campaign_id, _ in await adopt_returned_tiles_locked(session, tiles, now)
    }


async def readopt_open_returned(
    session: AsyncSession, now: datetime, campaign_ids: Collection[UUID] | None = None
) -> set[UUID]:
    """Finish open returned tiles their own run groups scored in live campaigns
    (*campaign_ids*, else all), skipping locked rows; caller holds the campaigns."""
    # Review finding shown invalid: a scored trial the leaderboard cannot count yet is
    # adopted on purpose (owner's rule, 2026-11-11: a campaign's own scored run always
    # counts), and the claim it restores is the one its group's launch already passed.
    tiles = (
        await session.execute(
            sa.select(CampaignTask.campaign_id, CampaignTask.task_id)
            .join(Campaign, Campaign.campaign_id == CampaignTask.campaign_id)
            .where(
                CampaignTask.state == "open",
                CampaignTask.return_count > 0,
                Campaign.status.in_(LIVE_STATUSES),
                _returned_scored_exists(),
                *(
                    ()
                    if campaign_ids is None
                    else (
                        CampaignTask.campaign_id == sa.any_(uuid_array(campaign_ids)),
                    )
                ),
            )
            .order_by(CampaignTask.campaign_id, CampaignTask.ordinal)
            .with_for_update(of=CampaignTask, skip_locked=True)
        )
    ).all()
    return await adopt_returned_locked(session, [(cid, tid) for cid, tid in tiles], now)


def _next_cell(cell: Any, attempts: _Attempts, now: datetime) -> dict[str, Any]:
    """What changes on a cell, nothing when it already says so; a recomputation from
    the rows, so a redelivery, a retry or a void all land on the same answer."""
    target: dict[str, Any]
    if attempts.scores and len(attempts.scores) >= cell.n_attempts:
        target = _finished(attempts)
    elif attempts.active:
        target = {
            "state": "running"
            if attempts.started or cell.state == "running"
            else "claimed",
            "job_id": attempts.job_id,
        }
    else:
        return _returned(attempts, now)
    changes = {k: v for k, v in target.items() if getattr(cell, k, None) != v}
    return {**changes, "updated_at": now} if changes else {}


async def recompute_cells(session: AsyncSession, cells: Sequence[Any]) -> set[UUID]:
    """Bring *cells* (rows of `CELL_COLUMNS`) up to date, writing only what moved, and
    return their campaigns."""
    pairs = [(cell.group_id, cell.task_id) for cell in cells]
    seen = await _attempts(session, pairs)
    now = datetime.now(UTC)
    reopened = []
    for cell in cells:
        attempts = seen.get((cell.group_id, cell.task_id), _Attempts())
        changes = _next_cell(cell, attempts, now)
        if changes:
            await session.execute(
                sa.update(CampaignTask)
                .where(
                    CampaignTask.campaign_id == cell.campaign_id,
                    CampaignTask.task_id == cell.task_id,
                )
                .values(**changes)
            )
            if changes.get("state") == "open":
                reopened.append((cell.campaign_id, cell.task_id))
    await follow_new_versions(session, reopened)
    return {cell.campaign_id for cell in cells}


async def follow_jobs(
    session: AsyncSession, job_ids: Collection[UUID], extra: Collection[UUID] = ()
) -> set[UUID]:
    """Recompute bound cells, carried regrades and open returned tiles these jobs
    touch, locking campaigns (with any *extra* FOR UPDATE) before tiles in order."""
    jobs = uuid_array(job_ids)
    executed = sa.union(
        sa.select(
            RunGroupAttemptExecution.group_id, RunGroupAttemptExecution.task_id
        ).where(RunGroupAttemptExecution.job_id == sa.any_(jobs)),
        sa.select(RunGroupAttemptExecution.group_id, RunGroupAttemptExecution.task_id)
        .join(
            JobSubmission,
            JobSubmission.source_agent_job_id == RunGroupAttemptExecution.job_id,
        )
        .where(JobSubmission.job_id == sa.any_(jobs)),
        sa.select(RunGroupAttemptExecution.group_id, RunGroupAttemptExecution.task_id)
        .join(Trial, Trial.job_id == RunGroupAttemptExecution.job_id)
        .join(TrialOutcome, TrialOutcome.root_trial_id == Trial.trial_id)
        .where(TrialOutcome.job_id == sa.any_(jobs)),
    ).subquery()
    # Every commit pays for this step, so non-campaign jobs stop after one read.
    touched = sa.union(
        sa.select(CampaignTask.campaign_id, CampaignTask.task_id).join(
            executed,
            sa.and_(
                executed.c.group_id == CampaignTask.group_id,
                executed.c.task_id == CampaignTask.task_id,
            ),
        ),
        _regraded_carry(
            sa.select(CampaignTask.campaign_id, CampaignTask.task_id), jobs
        ),
        sa.select(CampaignTask.campaign_id, CampaignTask.task_id)
        .join(Campaign, Campaign.campaign_id == CampaignTask.campaign_id)
        .join(RunGroup, RunGroup.campaign_id == Campaign.campaign_id)
        .join(
            executed,
            sa.and_(
                executed.c.group_id == RunGroup.group_id,
                executed.c.task_id == CampaignTask.task_id,
            ),
        )
        .where(
            # A join's unbound claim is locked too, never adopted below: the score waits
            # on its bind fence instead of committing between the fence read and bind.
            sa.or_(
                CampaignTask.state == "open",
                sa.and_(
                    CampaignTask.state == "claimed", CampaignTask.group_id.is_(None)
                ),
            ),
            CampaignTask.return_count > 0,
            Campaign.status.in_(LIVE_STATUSES),
        ),
    ).subquery()
    candidates = (
        await session.execute(sa.select(touched.c.campaign_id, touched.c.task_id))
    ).all()
    if not candidates:
        return set()
    touched_campaigns = {campaign_id for campaign_id, _ in candidates}
    if extra:
        # The caller ends FOR UPDATE on these; a key share upgraded after the tile locks
        # would deadlock with a join holding its key share and waiting on a tile.
        await lock_campaigns(session, touched_campaigns | set(extra), ending=True)
    else:
        await hold_campaigns(session, touched_campaigns)
    tiles = in_arrays(
        (CampaignTask.campaign_id, CampaignTask.task_id),
        uuid_array(campaign_id for campaign_id, _ in candidates),
        uuid_array(task_id for _, task_id in candidates),
    )
    in_order = (CampaignTask.campaign_id, CampaignTask.ordinal)
    # A row locked after a wait keeps the outer joins it was first read with, so the
    # tiles are locked alone and their joined rows read after (a restore sets group_id).
    await session.execute(
        sa.select(CampaignTask.task_id)
        .where(tiles)
        .order_by(*in_order)
        .with_for_update()
    )
    held, graded = aliased(TrialOutcome), aliased(TrialOutcome)
    rows = (
        await session.execute(
            sa.select(
                *CELL_COLUMNS,
                CampaignTask.return_count,
                Campaign.status.label("campaign_status"),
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
            .outerjoin(RunGroup, RunGroup.group_id == CampaignTask.group_id)
            .outerjoin(
                held, sa.and_(carried_tile(), held.trial_id == CampaignTask.trial_id)
            )
            .outerjoin(
                graded,
                sa.and_(
                    graded.root_trial_id == held.root_trial_id,
                    graded.authoritative,
                    graded.job_id == sa.any_(jobs),
                ),
            )
            .outerjoin(Trial, Trial.trial_id == graded.trial_id)
            .where(tiles)
            .order_by(*in_order)
        )
    ).all()
    cells = [row for row in rows if row.group_id is not None]
    moved = await recompute_cells(session, cells) if cells else set()
    now = datetime.now(UTC)
    carried = [row for row in rows if row.group_id is None and row.graded_trial]
    if carried:
        moved |= await follow_carried(session, carried, now)
    returned = [
        (row.campaign_id, row.task_id)
        for row in rows
        if row.group_id is None
        and row.state == "open"
        and row.return_count > 0
        and row.campaign_status in LIVE_STATUSES
    ]
    if returned:
        moved |= await adopt_returned_locked(session, returned, now)
    return moved


async def follow_carried(
    session: AsyncSession, rows: Sequence[Any], now: datetime
) -> set[UUID]:
    """Move each carried tile in *rows* onto its lineage's authoritative grade, or
    reopen it when that grade no longer counts in the round it was carried from."""
    reopened = []
    for row in rows:
        # A grade in another round (another lane) or by another judge would split the
        # campaign's result, and one outside the tile rule may not rest on a tile.
        # Review finding shown invalid: a tile carried under another judge before
        # 2026-11-12 reopens only when it is regraded off the campaign's judge, which
        # the lock means; a carry commits with its setup, so no row here lacks one.
        counts = (
            row.graded_trial is not None
            and row.graded_eligible
            and row.graded_reward is not None
            and row.graded_digest == row.held_digest
            and row.graded_readable
            and same_judge(row.locked_judge or {}, row.graded_judge)
        )
        await session.execute(
            sa.update(CampaignTask)
            .where(
                CampaignTask.campaign_id == row.campaign_id,
                CampaignTask.task_id == row.task_id,
            )
            .values(
                **(
                    {
                        "trial_id": row.graded_trial,
                        "job_id": row.graded_job,
                        "reward": row.graded_reward,
                        "finished_at": row.graded_at,
                        "updated_at": now,
                    }
                    if counts
                    else open_cell(now)
                )
            )
        )
        if not counts:
            reopened.append((row.campaign_id, row.task_id))
    await follow_new_versions(session, reopened)
    return {row.campaign_id for row in rows}


def _regraded_carry(select: sa.Select[Any], jobs: Any) -> sa.Select[Any]:
    """*select* narrowed to carried tiles whose trial one of *jobs* regraded onto a new
    authoritative grade."""
    held, graded = aliased(TrialOutcome), aliased(TrialOutcome)
    return (
        select.join(held, held.trial_id == CampaignTask.trial_id)
        .join(
            graded,
            sa.and_(
                graded.root_trial_id == held.root_trial_id,
                graded.authoritative,
            ),
        )
        .where(
            carried_tile(),
            graded.job_id == sa.any_(jobs),
            graded.trial_id != CampaignTask.trial_id,
        )
    )


async def recount_campaigns(
    session: AsyncSession, campaign_ids: Collection[UUID], *, settle: bool = True
) -> None:
    """Recount *campaign_ids*: keep the first scored digest, fire or complete a campaign
    only when *settle*; a racing miss is the sweep's to repair."""
    # Imported here because the projection imports this module's step.
    from ge_api.services.score_projection import project_before_locks

    # Review (move this projection out of `recount_campaigns`): five callers share it,
    # and `project_before_locks` returns at once inside a drain, so one call serves all.
    await project_before_locks(session)
    await lock_campaigns(session, campaign_ids)
    ids = uuid_array(campaign_ids)
    finished = CampaignTask.state == "finished"
    tally = (
        sa.select(
            CampaignTask.campaign_id,
            sa.func.count().filter(finished).label("finished"),
            sa.func.count().filter(CampaignTask.state == "running").label("running"),
            sa.func.count().filter(CampaignTask.state == "claimed").label("claimed"),
            sa.func.count()
            .filter(
                CampaignTask.state == "claimed",
                JobSubmission.status.in_((RunStatus.PENDING, RunStatus.RUNNING)),
                JobSubmission.cancel_requested_at.is_(None),
            )
            .label("live"),
            sa.func.count(CampaignTask.contributor_ref.distinct()).label("team"),
            sa.func.avg(CampaignTask.reward).filter(finished).label("score"),
        )
        .outerjoin(JobSubmission, JobSubmission.job_id == CampaignTask.job_id)
        .where(CampaignTask.campaign_id == sa.any_(ids))
        .group_by(CampaignTask.campaign_id)
        .subquery()
    )
    first_digest = (
        sa.select(TrialOutcome.evaluation_config_digest)
        .join(CampaignTask, CampaignTask.trial_id == TrialOutcome.trial_id)
        .where(
            CampaignTask.campaign_id == Campaign.campaign_id,
            finished,
            TrialOutcome.evaluation_config_digest.is_not(None),
        )
        .order_by(CampaignTask.finished_at, CampaignTask.ordinal)
        .limit(1)
        .scalar_subquery()
    )
    # Review finding shown invalid: a complete campaign stays complete when a regrade
    # reopens a cell. The approved plan keeps it that way, and publishing only adds the
    # model to a group that reads live trials, so the lost score still shows there.
    done = sa.and_(
        # Filling too: its last task can finish on a score run outside the campaign.
        Campaign.status.in_(LIVE_STATUSES),
        tally.c.finished >= Campaign.task_total,
    )
    # A claim counts while its bound job is live: not yet launched, given back or
    # failed, its cell can still reopen before the worker moves it.
    held = tally.c.finished + tally.c.running + tally.c.live
    fire = sa.and_(Campaign.status == "filling", held >= Campaign.task_total, ~done)
    if not settle:
        done = fire = sa.false()
    # The old API can write an open row with no fired_at between Migrate and Deploy.
    unstamped = sa.and_(Campaign.status == "open", Campaign.fired_at.is_(None))
    now = datetime.now(UTC)
    fired = await session.scalars(
        sa.update(Campaign)
        .where(
            Campaign.campaign_id == tally.c.campaign_id,
            sa.or_(
                done,
                fire,
                unstamped,
                Campaign.finished_count != tally.c.finished,
                Campaign.running_count != tally.c.running,
                Campaign.claimed_count != tally.c.claimed,
                Campaign.contributor_count != tally.c.team,
                Campaign.score_so_far.is_distinct_from(tally.c.score),
                sa.and_(Campaign.config_digest.is_(None), tally.c.finished > 0),
            ),
        )
        .values(
            finished_count=tally.c.finished,
            running_count=tally.c.running,
            claimed_count=tally.c.claimed,
            contributor_count=tally.c.team,
            score_so_far=tally.c.score,
            config_digest=sa.func.coalesce(Campaign.config_digest, first_digest),
            status=sa.case((done, "complete"), (fire, "open"), else_=Campaign.status),
            completed_at=sa.case((done, now), else_=Campaign.completed_at),
            fired_at=sa.case(
                (fire, now),
                (unstamped, Campaign.created_at),
                else_=Campaign.fired_at,
            ),
            updated_at=now,
        )
        .returning(Campaign.fired_at == now)
        .execution_options(synchronize_session=False)
    )
    # The held jobs wait on admission, so the commit that fires asks for a pass.
    if any(fired):
        wake_dispatcher_on_commit(session.sync_session)


async def follow_queued_jobs(
    session: AsyncSession, job_ids: Collection[UUID], extra: Collection[UUID] = ()
) -> None:
    """The step `drain` runs after its loop, each half in its own savepoint. A failure
    writes an ask into the scores' commit, and *extra* campaigns lock FOR UPDATE."""
    if not job_ids and not extra:
        return
    campaigns: set[UUID] = set()
    try:
        if job_ids:
            async with session.begin_nested():
                campaigns = await follow_jobs(session, job_ids, extra)
        if campaigns or extra:
            async with session.begin_nested():
                # An *extra* campaign upgraded from a weaker lock later would deadlock
                # with a sweep's key share, so it is taken FOR UPDATE at once.
                await lock_campaigns(
                    session, campaigns | set(extra), ending=bool(extra)
                )
                if campaigns:
                    await recount_campaigns(session, campaigns)
    except LockOrderError:
        raise
    except Exception as exc:
        # With no jobs and nothing moved only *extra*'s lock failed, and its caller
        # takes those campaigns FOR UPDATE again, so no ask is left to retry.
        asked = bool(job_ids or campaigns)
        logger.warning(
            "campaign cells failed for %d jobs type=%s asked=%s",
            len(job_ids),
            type(exc).__name__,
            asked,
        )
        # Written outside the savepoints, so a failed insert fails the score's commit.
        if asked:
            await session.execute(
                sa.insert(CampaignFollowAsk).values(
                    job_ids=uuid_array(job_ids), campaign_ids=uuid_array(campaigns)
                )
            )
