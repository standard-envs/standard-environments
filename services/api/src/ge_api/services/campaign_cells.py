"""A campaign's live cells: each claimed task follows its job and score inside the
commit that changed them, and the campaign's counts are recounted once per drain."""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from itertools import groupby
from typing import TYPE_CHECKING, Any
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
    CanonicalDatasetTask,
    CustomBenchmarkTask,
    JobSubmission,
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptSlot,
    Task,
    TaskRunReturn,
    Trial,
    TrialOutcome,
    User,
)
from ge_api.services.campaign_predicates import someone_else_in
from ge_api.services.dataset_leaderboard import contributor_label, public_team_score
from ge_api.services.evaluation_config import same_judge
from ge_api.services.lock_order import LockOrderError, lock_campaigns, note_key_shares
from ge_api.services.run_group_settlement import awaiting_automatic_retry
from ge_api.services.visibility import carried_tile, carried_trial_clause
from ge_core.ports.runner import RunStatus

if TYPE_CHECKING:
    from ge_api.services.campaigns import FollowScoreCandidates

logger = logging.getLogger(__name__)

#: A campaign still taking tasks: pledges held while it fills, launches once it runs.
LIVE_STATUSES = ("filling", "open")
#: A campaign whose pinned tiles may still run: a start before it goes live, then live.
PINNED_STATUSES = ("starting", *LIVE_STATUSES)

#: On an open tile, why its task came back; on a finished one, the mark that its score
#: is not on the leaderboard yet, which holds the campaign's publish.
NOT_COMPARABLE = "not_comparable"


def carried_lineage() -> sa.ColumnElement[bool]:
    """On a Library campaign, the graded `Trial` ran the tile's own task at its version
    or earlier, or a fork run that a standing return files under that task."""
    # A Community conversion carries what its model group counts, newer versions too.
    # Review finding shown invalid (2026-11-24): no explicit `.correlate`, since both
    # reads of this clause join `Campaign`, `CampaignTask` and the graded `Trial`.
    # Review finding shown invalid (2026-11-24): adoption's own arm checks the run's
    # digest against its task row and this check's own arm does not, so at worst it
    # leaves a tile carried, never reopens one carried before adoption checked digests.
    # Review finding shown invalid (2026-11-24, share `adopt_scored`'s arms): the rules
    # differ on purpose. Adoption caps Community versions too and digest-checks its own
    # arm; this exempts Community and checks only the returned arm's fork digest.
    tile, ran = aliased(Task, name="lineage_tile"), aliased(Task, name="lineage_ran")
    own = sa.exists().where(
        tile.task_id == CampaignTask.task_id,
        ran.task_id == Trial.task_id,
        ran.org == tile.org,
        ran.name == tile.name,
        ran.version <= tile.version,
    )
    returned = sa.exists().where(
        tile.task_id == CampaignTask.task_id,
        TaskRunReturn.fork_task_id == Trial.task_id,
        TaskRunReturn.fork_digest == Trial.task_digest,
        TaskRunReturn.parent_org == tile.org,
        TaskRunReturn.parent_name == tile.name,
        # Review finding shown invalid (2026-11-26, asks for a test): no writer reaches
        # this bound. A return's parent_version is fixed at insert, and adoption and the
        # Library conversion apply it before carrying; only a hand-edited row fails it.
        TaskRunReturn.parent_version <= tile.version,
    )
    return sa.or_(Campaign.custom_benchmark_id.is_not(None), own, returned)


#: Whether a carried tile may rest on the graded `Trial`, and the judges to compare,
#: for `follow_carried`; the query joins `Campaign` and that trial.
CARRIED_GRADE_COLUMNS = (
    carried_trial_clause(Campaign.custom_benchmark_id).label("graded_readable"),
    carried_lineage().label("graded_lineage"),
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
) -> dict[tuple[UUID, UUID], tuple[UUID, UUID]]:
    """Move open tiles to the newest benchmark version and map old keys to new ones."""
    if not tiles:
        return {}
    current_keys = {key: key for key in tiles}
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
        moved = await session.execute(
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
            .returning(CampaignTask.task_id)
        )
        if (new_task_id := moved.scalar_one_or_none()) is not None:
            current_keys[campaign_id, task_id] = (campaign_id, new_task_id)
    changed = {key[0] for key, moved in current_keys.items() if key != moved}
    # Callers can still upgrade campaign locks on recount; the ask recounts before
    # marking comparisons, including releases that have no inline recount.
    if changed:
        session.add(CampaignFollowAsk(job_ids=[], campaign_ids=sorted(changed)))
    return current_keys


# Review finding (move this to its own module) shown invalid: it shares `_pin`'s
# `PINNED_STATUSES` and tile shape, and `follow_queued_jobs` here calls it, so a
# separate module would import back into this one.
async def follow_added_members(
    session: AsyncSession, campaign_ids: Collection[UUID]
) -> None:
    """Append, open and in member order after the last tile, each member whose task a
    pinned campaign holds no tile of, and count them in its task total."""
    if not campaign_ids:
        return
    member, tile, tile_task, last_tile = (
        aliased(Task),
        aliased(CampaignTask),
        aliased(Task),
        aliased(CampaignTask),
    )
    # A tile of any version counts: a finished tile keeps the version it ran on, and a
    # family already tiled gets no tile for a version appended later. Review finding
    # shown invalid: a fresh pin tiles both versions of such a pair, but production's
    # custom benchmarks hold no two versions of one family (read 2026-11-25).
    tiled = (
        sa.select(tile.task_id)
        .join(tile_task, tile_task.task_id == tile.task_id)
        .where(
            tile.campaign_id == Campaign.campaign_id,
            tile_task.org == member.org,
            tile_task.name == member.name,
        )
        .exists()
    )
    # Appended past the last ordinal, so ranges and replayed pieces keep theirs.
    last = (
        sa.select(sa.func.coalesce(sa.func.max(last_tile.ordinal), -1))
        .where(last_tile.campaign_id == Campaign.campaign_id)
        .scalar_subquery()
    )
    place = sa.func.row_number().over(
        partition_by=Campaign.campaign_id, order_by=CustomBenchmarkTask.ordinal
    )
    added = await session.scalars(
        sa.insert(CampaignTask)
        .from_select(
            ["campaign_id", "task_id", "ordinal", "task_name", "state"],
            sa.select(
                Campaign.campaign_id,
                CustomBenchmarkTask.task_id,
                last + place,
                member.name,
                sa.literal("open"),
            )
            .select_from(Campaign)
            .join(
                CustomBenchmarkTask,
                CustomBenchmarkTask.benchmark_id == Campaign.custom_benchmark_id,
            )
            .join(
                member,
                sa.and_(
                    member.task_id == CustomBenchmarkTask.task_id,
                    member.digest == CustomBenchmarkTask.task_digest,
                ),
            )
            .where(
                Campaign.campaign_id == sa.any_(uuid_array(campaign_ids)),
                Campaign.status.in_(PINNED_STATUSES),
                # A start not yet pinned copies every member itself (`_pin`).
                last >= 0,
                ~tiled,
            ),
        )
        .returning(CampaignTask.campaign_id)
    )
    grown = set(added)
    if grown:
        await session.execute(
            sa.update(Campaign)
            .where(Campaign.campaign_id == sa.any_(uuid_array(grown)))
            .values(
                task_total=sa.select(sa.func.count())
                .where(CampaignTask.campaign_id == Campaign.campaign_id)
                .scalar_subquery(),
                updated_at=sa.func.now(),
            )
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
    session: AsyncSession,
    campaign_ids: Collection[UUID] | None = None,
    *,
    any_status: bool = False,
) -> sa.ColumnElement[bool]:
    """Hold these campaigns (every live one when None; pinned ones unless *any_status*)
    as a claim does, so no task fix moves their open tiles; returns the scope held."""
    scope = (
        Campaign.status.in_(LIVE_STATUSES)
        if campaign_ids is None
        else sa.and_(
            Campaign.campaign_id == sa.any_(uuid_array(campaign_ids)),
            *(() if any_status else (Campaign.status.in_(PINNED_STATUSES),)),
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


def public_grade(trial_id: Any) -> sa.Exists:
    """Check the graded trial even when the surrounding query joins the root trial."""
    return (
        sa.exists()
        .where(Trial.trial_id == trial_id, public_team_score())
        .correlate_except(Trial)
    )


def _scored_outcome() -> sa.ColumnElement[bool]:
    """Whether a `TrialOutcome` scores its task: the one rule `_attempts` finishes a
    cell on and a returned tile is restored on."""
    return sa.and_(
        TrialOutcome.score_reward.is_not(None),
        sa.or_(TrialOutcome.eligible, TrialOutcome.outcome_class == "scored"),
        public_grade(TrialOutcome.trial_id),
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


async def recompute_cells(
    session: AsyncSession, cells: Sequence[Any]
) -> tuple[set[UUID], set[tuple[UUID, UUID]]]:
    """Bring *cells* (rows of `CELL_COLUMNS`) up to date, writing only what moved, and
    return their campaigns and reopened tile keys after version moves."""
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
    current_keys = await follow_new_versions(session, reopened)
    return {cell.campaign_id for cell in cells}, set(current_keys.values())


def _tile_keys(pairs: Collection[tuple[UUID, UUID]]) -> sa.ColumnElement[bool]:
    """These exact campaign/task pairs as the two arrays every tile read accepts."""
    return in_arrays(
        (CampaignTask.campaign_id, CampaignTask.task_id),
        uuid_array(campaign for campaign, _ in pairs),
        uuid_array(task for _, task in pairs),
    )


async def _lock_existing_tiles(
    session: AsyncSession,
    pairs: Collection[tuple[UUID, UUID]],
    ordinals: Collection[tuple[UUID, int]] = (),
) -> set[tuple[UUID, UUID]]:
    """Lock the tiles and return current task ids for the given Community ordinals."""
    order = (CampaignTask.campaign_id, CampaignTask.ordinal)
    query = sa.select(CampaignTask.task_id).order_by(*order).with_for_update()
    if not ordinals:
        await session.execute(query.where(_tile_keys(pairs)))
        return set()
    rows = await session.execute(
        query.add_columns(*order).where(
            sa.or_(_tile_keys(pairs), _tile_ordinals(ordinals))
        )
    )
    return {
        (row.campaign_id, row.task_id)
        for row in rows
        if (row.campaign_id, row.ordinal) in ordinals
    }


def _tile_ordinals(slots: Collection[tuple[UUID, int]]) -> sa.ColumnElement[bool]:
    """Stable Community tile keys, even when a claim release changes the task id."""
    return in_arrays(
        (CampaignTask.campaign_id, CampaignTask.ordinal),
        uuid_array(campaign for campaign, _ in slots),
        sa.literal([ordinal for _, ordinal in slots], sa.ARRAY(sa.Integer)),
    )


async def _lock_follow_tiles(
    session: AsyncSession,
    ordinary: set[tuple[UUID, UUID]],
    outside: Mapping[tuple[UUID, UUID], int | None],
) -> tuple[set[UUID], set[tuple[UUID, UUID]]]:
    """Insert scored Library tiles and lock existing tiles in shared ordinal order."""
    from ge_api.services.campaigns import (
        insert_follow_tiles,
        prepare_library_follow_tiles,
    )

    if not outside:
        await _lock_existing_tiles(session, ordinary)
        return set(), set()

    library = {key for key, ordinal in outside.items() if ordinal is None}
    community = {
        (campaign, ordinal)
        for (campaign, _), ordinal in outside.items()
        if ordinal is not None
    }
    candidates = ordinary | library
    existing = sa.select(
        CampaignTask.campaign_id,
        CampaignTask.task_id,
        CampaignTask.ordinal,
        sa.false().label("absent"),
    ).where(sa.or_(_tile_keys(candidates), _tile_ordinals(community)))
    absent = (
        sa.select(
            Campaign.campaign_id,
            CanonicalDatasetTask.task_id,
            CanonicalDatasetTask.ordinal,
            sa.true(),
        )
        .join(
            CanonicalDatasetTask,
            CanonicalDatasetTask.dataset_id == Campaign.dataset_id,
        )
        .where(
            in_arrays(
                (Campaign.campaign_id, CanonicalDatasetTask.task_id),
                uuid_array(campaign for campaign, _ in library),
                uuid_array(task for _, task in library),
            ),
            ~sa.exists().where(
                CampaignTask.campaign_id == Campaign.campaign_id,
                CampaignTask.task_id == CanonicalDatasetTask.task_id,
            ),
        )
    )
    positions = sa.union_all(existing, absent).subquery()
    ordered = (
        await session.execute(
            sa.select(positions).order_by(positions.c.campaign_id, positions.c.ordinal)
        )
    ).all()
    prepared = (
        await prepare_library_follow_tiles(session, library)
        if any(row.absent for row in ordered)
        else {}
    )
    moved: set[UUID] = set()
    remaining: set[tuple[UUID, UUID]] = set()
    for ready, rows in groupby(
        ordered, key=lambda row: (row.campaign_id, row.task_id) in prepared
    ):
        pairs = []
        ordinals = set()
        for row in rows:
            if (slot := (row.campaign_id, row.ordinal)) in community:
                ordinals.add(slot)
            elif ready or not row.absent:
                pairs.append((row.campaign_id, row.task_id))
        if ready:
            inserted = await insert_follow_tiles(
                session, [prepared[key] for key in pairs]
            )
            moved.update(campaign_id for campaign_id, _ in inserted)
            remaining.update(set(pairs) - inserted)
        elif pairs or ordinals:
            remaining.update(await _lock_existing_tiles(session, pairs, ordinals))
            remaining.update(library.intersection(pairs))
    return moved, remaining


async def read_follow_candidates(
    session: AsyncSession,
    job_ids: Collection[UUID],
    families: Collection[tuple[str, str]] = (),
    *,
    withdrawing: bool = False,
    unfenced_return: sa.ColumnElement[bool] | None = None,
) -> FollowScoreCandidates:
    """Read tile work and comparison targets in a single snapshot."""
    # campaigns uses this module for recount and the returned-tile precedence read.
    from ge_api.services.campaigns import FollowScoreCandidates, follow_score_candidates

    include_outside = True
    if unfenced_return is None:
        probe = sa.select(
            sa.select(Campaign.campaign_id).exists().label("has_any_campaign"),
            sa.exists()
            .where(Campaign.status.in_(LIVE_STATUSES))
            .label("has_live_campaign"),
        )
        has_campaign, include_outside = (await session.execute(probe)).one()
        if not has_campaign:
            return FollowScoreCandidates(set(), {}, set(), set())

    jobs = uuid_array(job_ids)
    # A carry whose own job or family changed without a new grade stops counting here.
    # Review finding shown invalid: this arm joins the one candidate statement below; a
    # bound score commit ran 94 statements both on main and here (2026-11-24 timings).
    lost = [_lost_keys(CampaignTask.job_id == sa.any_(jobs))]
    if families:
        orgs, names = zip(*sorted(families), strict=True)
        texts = sa.ARRAY(sa.Text)
        named = in_arrays(
            (Task.org, Task.name),
            sa.literal(list(orgs), texts),
            sa.literal(list(names), texts),
        )
        lost.append(
            _lost_keys(CampaignTask.task_id.in_(sa.select(Task.task_id).where(named)))
        )
        if withdrawing:
            # Both withdrawals must lock a possibly affected carry before either
            # decides that the other publication still keeps its trial readable.
            lost.append(
                sa.select(CampaignTask.campaign_id, CampaignTask.task_id)
                .join(Task, Task.task_id == CampaignTask.task_id)
                .where(carried_tile(), named)
            )
    # The unchanged-carried-tile witness drives a setup change to publication;
    # dropping the setup-only campaign result leaves its ask absent.
    setup_changed = [Trial.job_id == sa.any_(jobs)]
    if families:
        setup_changed.append(named)
    pending = aliased(Campaign)
    has_pending = (
        sa.exists()
        .where(pending.status == "complete", pending.published_at.is_(None))
        .correlate(None)
    )
    setup_carries = (
        sa.select(CampaignTask.campaign_id, CampaignTask.task_id)
        .join(Campaign, Campaign.campaign_id == CampaignTask.campaign_id)
        .join(Trial, Trial.trial_id == CampaignTask.trial_id)
        .join(Task, Task.task_id == CampaignTask.task_id)
        .where(
            carried_tile(),
            Campaign.status == "complete",
            Campaign.published_at.is_(None),
            sa.or_(*setup_changed),
            has_pending,
        )
    )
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
        *lost,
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
    return await follow_score_candidates(
        session,
        touched,
        setup_carries,
        jobs,
        families,
        include_outside=include_outside,
        unfenced_return=unfenced_return,
    )


async def follow_jobs(
    session: AsyncSession,
    job_ids: Collection[UUID],
    extra: Collection[UUID] = (),
    families: Collection[tuple[str, str]] = (),
    *,
    withdrawing: bool = False,
    unfenced_return: sa.ColumnElement[bool] | None = None,
    candidates: FollowScoreCandidates | None = None,
) -> set[UUID]:
    """Recompute the affected cells, reusing candidates already read in this session.

    Lock campaigns before tiles. Extra campaigns take FOR UPDATE, and the others
    take FOR KEY SHARE until recount.
    """
    from ge_api.services.campaigns import adopt_follow_tiles

    if candidates is None:
        candidates = await read_follow_candidates(
            session,
            job_ids,
            families,
            withdrawing=withdrawing,
            unfenced_return=unfenced_return,
        )
    jobs = uuid_array(job_ids)
    ordinary, outside_candidates = candidates.ordinary, candidates.outside
    setup_campaigns = candidates.setup_campaigns
    if not (ordinary or outside_candidates):
        if extra:
            await lock_campaigns(
                session,
                (setup_campaigns if withdrawing else set()) | set(extra),
                ending=True,
            )
        return setup_campaigns
    touched_campaigns = {
        campaign_id for campaign_id, _ in ordinary | outside_candidates.keys()
    }
    if withdrawing:
        touched_campaigns |= setup_campaigns
    if extra:
        # A key share upgraded after the tile locks would deadlock with a join
        # holding its key share and waiting on a tile.
        await lock_campaigns(session, touched_campaigns | set(extra), ending=True)
    else:
        # Review finding shown invalid: key-sharing before tiles matches joins and
        # score follows (stronger pre-tile locks deadlock joins), and recount keeps
        # a complete campaign complete by design; failed follows already commit asks.
        await hold_campaigns(session, touched_campaigns, any_status=True)
    moved, outside = await _lock_follow_tiles(session, ordinary, outside_candidates)
    moved |= setup_campaigns
    if not ordinary:
        moved |= await adopt_follow_tiles(session, outside) if outside else set()
        return moved
    tiles = _tile_keys(ordinary)
    in_order = (CampaignTask.campaign_id, CampaignTask.ordinal)
    held, graded = aliased(TrialOutcome), aliased(TrialOutcome)
    rows = (
        await session.execute(
            sa.select(
                *CELL_COLUMNS,
                CampaignTask.return_count,
                Campaign.status.label("campaign_status"),
                graded.trial_id.label("graded_trial"),
                graded.job_id.label("graded_job"),
                sa.and_(graded.eligible, public_team_score()).label("graded_eligible"),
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
    if cells:
        recomputed, reopened = await recompute_cells(session, cells)
        moved |= recomputed
        outside |= reopened
    now = datetime.now(UTC)
    carried = [row for row in rows if row.group_id is None and row.graded_trial]
    seen = {(row.campaign_id, row.task_id) for row in carried}
    if any(
        row.group_id is None
        and row.state == "finished"
        and (row.campaign_id, row.task_id) not in seen
        for row in rows
    ):
        # Re-read under the tile locks: a carry these jobs did not regrade follows only
        # if it still fails the sweep's test (`lost_carries`). Review finding shown
        # invalid: `rows`, regrades included, is itself read after the tile locks.
        carried += [
            row
            for row in (await session.execute(lost_carries(tiles))).all()
            if (row.campaign_id, row.task_id) not in seen
        ]
    refused_grades = None
    if carried:
        refollowed, reopened, refused_grades = await follow_carried(
            session, carried, now
        )
        moved |= refollowed
        outside |= reopened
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
    if outside:
        moved |= await adopt_follow_tiles(
            session, outside, refused_grades=refused_grades
        )
    return moved


def carried_grade_counts(row: Any) -> bool:
    """Whether the authoritative grade may stay on the carried tile in its round."""
    # Review finding shown invalid: a tile carried under another judge before
    # 2026-11-12 reopens only when it is regraded off the campaign's locked judge.
    # A carry commits with its setup, so every carried tile has a locked judge.
    return bool(
        row.graded_trial is not None
        and row.graded_eligible
        and row.graded_reward is not None
        and row.graded_digest == row.held_digest
        and row.graded_readable
        and row.graded_lineage
        and same_judge(row.locked_judge or {}, row.graded_judge)
    )


async def follow_carried(
    session: AsyncSession, rows: Sequence[Any], now: datetime
) -> tuple[set[UUID], set[tuple[UUID, UUID]], dict[tuple[UUID, UUID, UUID], Any]]:
    """Follow carried grades. Return touched campaigns, reopened keys and refusals."""
    reopened = []
    refused = []
    for row in rows:
        counts = carried_grade_counts(row)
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
            key = (row.campaign_id, row.task_id)
            reopened.append(key)
            if row.graded_trial is not None:
                refused.append((key, row))
    current_keys = await follow_new_versions(session, reopened)
    refused_grades = {
        (*current_keys[key], row.graded_trial): row for key, row in refused
    }
    return {row.campaign_id for row in rows}, set(current_keys.values()), refused_grades


def lost_carries(*where: sa.ColumnElement[bool]) -> sa.Select[Any]:
    """Carried tiles (narrowed by *where*) whose trial stops counting, passing
    `carried_trial_clause` or following `carried_lineage`, with the grade weighed."""
    # Review finding shown invalid (2026-11-24): an undone return reopens a tile on a
    # fork run that stays readable on Community, since the parent's Library board
    # counts a fork's run only through a standing return.
    held, graded = aliased(TrialOutcome), aliased(TrialOutcome)
    counted = sa.exists().where(
        TrialOutcome.trial_id == CampaignTask.trial_id,
        TrialOutcome.authoritative,
        TrialOutcome.eligible,
        TrialOutcome.score_reward.is_not(None),
    )
    return (
        sa.select(
            CampaignTask.campaign_id,
            CampaignTask.task_id,
            graded.trial_id.label("graded_trial"),
            graded.job_id.label("graded_job"),
            sa.and_(graded.eligible, public_team_score()).label("graded_eligible"),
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
            sa.and_(graded.root_trial_id == held.root_trial_id, graded.authoritative),
        )
        .outerjoin(Trial, Trial.trial_id == graded.trial_id)
        # `Trial` is the graded outcome's trial: the held one whenever `counted`.
        .where(
            carried_tile(),
            CampaignTask.trial_id.is_not(None),
            ~sa.and_(
                counted,
                public_team_score(),
                carried_trial_clause(Campaign.custom_benchmark_id),
                carried_lineage(),
            ),
            *where,
        )
    )


def _lost_keys(*where: sa.ColumnElement[bool]) -> sa.Select[Any]:
    """The keys of `lost_carries(*where)`, one arm of a follow's candidate read."""
    return lost_carries(*where).with_only_columns(
        CampaignTask.campaign_id, CampaignTask.task_id
    )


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
    session: AsyncSession,
    campaign_ids: Collection[UUID],
    *,
    settle: bool = True,
    ask_for_publish: bool = True,
    comparison_changed: Collection[UUID] = (),
) -> None:
    """Recount and settle campaigns, then ask to publish those complete.
    A racing miss is the sweep's to repair."""
    # Imported here because the projection imports this module's step.
    from ge_api.services.score_projection import project_before_locks

    # Review (move this projection out of `recount_campaigns`): five callers share it,
    # and `project_before_locks` returns at once inside a drain, so one call serves all.
    await project_before_locks(session)
    await lock_campaigns(session, campaign_ids)
    ids = uuid_array(campaign_ids)
    finished = sa.and_(
        CampaignTask.state == "finished", public_grade(CampaignTask.trial_id)
    )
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
    updated = (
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
        .returning(
            (Campaign.fired_at == now).label("fired"),
            Campaign.campaign_id,
            Campaign.status,
            Campaign.published_at,
        )
        .cte("updated_campaigns")
    )
    selected = sa.select(
        updated.c.fired,
        updated.c.campaign_id,
        updated.c.status,
        updated.c.published_at,
    )
    statement: sa.Select[Any] | sa.CompoundSelect[Any] = selected
    if ask_for_publish:
        statement = selected.union_all(
            sa.select(
                sa.false(), Campaign.campaign_id, Campaign.status, Campaign.published_at
            ).where(
                Campaign.campaign_id == sa.any_(ids),
                Campaign.status == "complete",
                Campaign.published_at.is_(None),
                Campaign.campaign_id.not_in(sa.select(updated.c.campaign_id)),
            )
        )
    rows = await session.execute(statement.execution_options(synchronize_session=False))
    results = rows.all()
    changed = [campaign_id for _, campaign_id, _, _ in results]
    if changed:
        # `_may_end` for the starter after this status/count change: filling always,
        # open while no other group or non-carried claim exists.
        await session.execute(
            sa.update(Campaign)
            .where(Campaign.campaign_id.in_(changed))
            .values(
                starter_may_end=sa.case(
                    (Campaign.status == "filling", sa.true()),
                    (
                        sa.and_(
                            Campaign.status == "open",
                            ~someone_else_in(Campaign.campaign_id, Campaign.started_by),
                        ),
                        sa.true(),
                    ),
                    else_=sa.false(),
                )
            )
        )
    # The held jobs wait on admission, so the commit that fires asks for a pass.
    if any(fired for fired, _, _, _ in results):
        wake_dispatcher_on_commit(session.sync_session)
    # Each real touch can ask again; the publish drain recounts without asking and
    # acknowledges the blocked asks in one pass, as the blocked-recounts test shows.
    if ask_for_publish:
        for _, campaign_id, status, published_at in results:
            if status == "complete" and published_at is None:
                session.add(CampaignFollowAsk(job_ids=[], campaign_ids=[campaign_id]))
    if comparison_changed:
        from ge_api.services.campaign_comparison import mark_campaign_comparisons

        await mark_campaign_comparisons(session, campaigns=comparison_changed)


# Review finding (fold *withdrawing* and *adding* into one mode) shown invalid: they
# are independent, as a withdrawal changes `follow_jobs` and an add appends tiles, so
# one edit that drops and adds members on a published benchmark needs both.
async def follow_queued_jobs(
    session: AsyncSession,
    job_ids: Collection[UUID],
    extra: Collection[UUID] = (),
    families: Collection[tuple[str, str]] = (),
    *,
    withdrawing: bool = False,
    adding: bool = False,
) -> bool:
    """Follow queued jobs from shared candidates; failure saves an ask.
    Lock extra campaigns FOR UPDATE, others FOR NO KEY UPDATE before recount."""
    if not job_ids and not extra and not families:
        return False
    campaigns: set[UUID] = set()
    comparison_campaigns: set[UUID] = set()
    added = False
    try:
        if job_ids or families:
            async with session.begin_nested():
                found = await read_follow_candidates(
                    session, job_ids, families, withdrawing=withdrawing
                )
                comparison_campaigns = found.comparison_campaigns
                campaigns = await follow_jobs(
                    session,
                    job_ids,
                    extra,
                    families,
                    withdrawing=withdrawing,
                    candidates=found,
                )
        if campaigns or extra:
            async with session.begin_nested():
                # An *extra* campaign upgraded from a weaker lock later would deadlock
                # with a sweep's key share, so it is taken FOR UPDATE at once.
                await lock_campaigns(
                    session, campaigns | set(extra), ending=bool(extra)
                )
                # Before the recount, so a queued score that finishes the last old tile
                # cannot complete the campaign on the total the add is about to grow.
                if adding:
                    await follow_added_members(session, extra)
                if campaigns:
                    await recount_campaigns(session, campaigns)
            added = adding
    except LockOrderError:
        raise
    except Exception as exc:
        # With no jobs, families or moved campaigns, only *extra*'s lock can fail, and
        # its caller takes those campaigns FOR UPDATE again, so no ask is needed.
        asked = bool(job_ids or families or campaigns)
        logger.warning(
            "campaign cells failed for %d jobs type=%s asked=%s",
            len(job_ids),
            type(exc).__name__,
            asked,
        )
        # Discovery failures leave targets to replay; known comparisons mark below.
        # Written outside the savepoints, so a failed insert fails the score's commit.
        if asked:
            await session.execute(
                sa.insert(CampaignFollowAsk).values(
                    job_ids=uuid_array(job_ids),
                    campaign_ids=uuid_array(campaigns),
                    family_orgs=[org for org, _ in families],
                    family_names=[name for _, name in families],
                )
            )
    from ge_api.services.campaign_comparison import mark_campaign_comparisons

    await mark_campaign_comparisons(
        session,
        campaigns=campaigns | comparison_campaigns | set(extra),
        jobs=job_ids,
        withdrawing=withdrawing or bool(families),
    )
    return added
