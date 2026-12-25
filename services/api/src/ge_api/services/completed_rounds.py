"""Give each complete community round a stored id, and read a round's members."""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Collection, Sequence
from datetime import datetime, timedelta
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from ge_api.db.base import in_arrays, text_array
from ge_api.db.clock import database_now
from ge_api.db.tables import (
    Campaign,
    CampaignTask,
    CanonicalDatasetTask,
    CompletedRound,
    JobSubmission,
    RoundRegistryMark,
    Task,
    TaskRunReturn,
    Trial,
)
from ge_api.schemas import CompletedRoundMemberRead
from ge_api.services.dataset_leaderboard import community_scope, eligible_round_trials
from ge_api.services.effective_effort import (
    TEAM_SEATS,
    record_observed_efforts,
    team_levels,
)
from ge_api.services.evaluation_config import (
    RETAINED_REASONING_EFFORTS_KEY,
    round_identity_digest,
)
from ge_api.services.live_changes import notify_leaderboard_pages
from ge_api.services.pass_timing import pass_count, pass_lap
from ge_api.services.round_registry_ask import request_round_registry
from ge_api.services.run_group_membership import group_job_membership
from ge_api.services.run_visibility import job_visible_to
from ge_api.services.stored_dataset_rounds import refresh_round_ids
from ge_core.ports.identity import Principal

logger = logging.getLogger(__name__)

# Covers an old worker that ingests between a digest-rule migration and the deploy.
REKEY_LOOKBACK = timedelta(days=1)

__all__ = [
    "mark_every_round_registry",
    "mark_round_registry",
    "membership_digest",
    "register_completed_rounds",
    "rekey_recent_trials",
    "round_members",
]


def membership_digest(trial_ids: Sequence[UUID]) -> str:
    """A round's member trials as one `sha256:` digest, independent of their order."""
    joined = ",".join(sorted(str(trial_id) for trial_id in trial_ids))
    return "sha256:" + hashlib.sha256(joined.encode()).hexdigest()


async def mark_round_registry(
    session: AsyncSession, families: Collection[tuple[str, str]]
) -> None:
    """Mark each dataset pinning a task of one of *families* (org, name), or the parent
    that a returned fork in one counts on: the datasets a change to them can alter."""
    ordered = sorted(families)
    orgs = text_array(org for org, _ in ordered)
    names = text_array(name for _, name in ordered)
    pinned = aliased(Task)
    parent = aliased(Task)
    fork = aliased(Task)
    # Review: "a dataset that loses a member is not marked" was shown invalid: no code
    # deletes or updates a canonical_dataset_tasks row, so no dataset loses a pin.
    direct = (
        sa.select(CanonicalDatasetTask.dataset_id)
        .join(pinned, pinned.task_id == CanonicalDatasetTask.task_id)
        .where(in_arrays((pinned.org, pinned.name), orgs, names))
    )
    # Review: "the fork arm scans task_run_returns" was shown invalid: its parent family
    # has ix_task_run_returns_parent_family, fork_task_id is its key, and tasks has the
    # (org, name, version) key, as run_family's join uses them.
    via_fork = (
        sa.select(CanonicalDatasetTask.dataset_id)
        .join(parent, parent.task_id == CanonicalDatasetTask.task_id)
        .join(
            TaskRunReturn,
            sa.and_(
                TaskRunReturn.parent_org == parent.org,
                TaskRunReturn.parent_name == parent.name,
            ),
        )
        .join(fork, fork.task_id == TaskRunReturn.fork_task_id)
        .where(in_arrays((fork.org, fork.name), orgs, names))
    )
    marked = await session.execute(
        sa.insert(RoundRegistryMark).from_select(
            ["dataset_id"], sa.union(direct, via_fork)
        )
    )
    if marked.rowcount:  # type: ignore[attr-defined]
        request_round_registry(session)


async def mark_every_round_registry(session: AsyncSession) -> None:
    """Mark every dataset that has tasks, for the start pass that recovers a mark an
    older process never wrote."""
    # Review: "marks are never deduplicated" was shown invalid: the sweep groups a
    # dataset's marks and deletes every id it read, and a unique key would drop a mark
    # that lands during a sweep.
    marked = await session.execute(
        sa.insert(RoundRegistryMark).from_select(
            ["dataset_id"], sa.select(CanonicalDatasetTask.dataset_id).distinct()
        )
    )
    if marked.rowcount:  # type: ignore[attr-defined]
        request_round_registry(session)


def mark_dataset_round_registry(session: AsyncSession, dataset_id: UUID) -> None:
    """Mark one dataset whose change queued no family, and ask for the pass it needs."""
    session.add(RoundRegistryMark(dataset_id=dataset_id))
    request_round_registry(session)


async def register_completed_rounds(session: AsyncSession) -> int:
    """Register each marked dataset's complete rounds with its marks deleted; raises if
    any failed, else returns the rows changed."""
    with pass_lap("datasets"):
        marks = (
            await session.execute(
                sa.select(
                    RoundRegistryMark.dataset_id,
                    sa.func.array_agg(RoundRegistryMark.mark_id),
                )
                .group_by(RoundRegistryMark.dataset_id)
                .order_by(RoundRegistryMark.dataset_id)
            )
        ).all()
        if not marks:
            return 0
        counted = await session.execute(
            sa.select(CanonicalDatasetTask.dataset_id, sa.func.count())
            .where(
                CanonicalDatasetTask.dataset_id.in_(
                    [dataset_id for dataset_id, _ in marks]
                )
            )
            .group_by(CanonicalDatasetTask.dataset_id)
        )
        # Not dict(counted): a Result has .keys(), so dict() would subscript it.
        task_counts = {dataset_id: count for dataset_id, count in counted.tuples()}
    changed = 0
    failed: list[UUID] = []
    for dataset_id, mark_ids in marks:
        pass_count("datasets")
        try:
            # A dataset with no tasks has nothing to register; its marks are dropped.
            if task_count := task_counts.get(dataset_id):
                changed += await _register_dataset(session, dataset_id, int(task_count))
            # Only the marks read above: one committed since belongs to the next sweep.
            await session.execute(
                sa.delete(RoundRegistryMark).where(
                    RoundRegistryMark.mark_id
                    == sa.any_(sa.literal(mark_ids, sa.ARRAY(sa.BigInteger)))
                )
            )
            with pass_lap("commit"):
                await session.commit()
        except Exception:
            # One dataset's error must not stop the rest; its marks stay and the sweep
            # still fails below.
            await session.rollback()
            logger.exception("round registry failed for dataset %s", dataset_id)
            failed.append(dataset_id)
    if failed:
        raise RuntimeError(f"round registry failed for {len(failed)} dataset(s)")
    return changed


# Review finding shown invalid (2026-11-27): a trial an old worker keys after another
# worker's re-key is still moved. Compose stops each old container before its
# replacement starts, so the last job worker a release starts runs this pass after
# every old one stopped.
async def rekey_recent_trials(
    sessions: async_sessionmaker[AsyncSession],
) -> tuple[int, int]:
    """Re-key recent trials once per worker start, which the schema check lets only
    current code reach; returns the trials read and moved."""
    async with sessions() as session:
        # Workers starting together take turns; the next one reads committed keys.
        await session.execute(
            sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
            {"scope": "round-rekey"},
        )
        return await _rekey_recent_trials(session)


async def _rekey_recent_trials(session: AsyncSession) -> tuple[int, int]:
    """Move trials finished in the last day, with the campaigns and logged effort
    levels under their old digest, to the key the stored document gives now."""
    read = moved = 0
    since = await database_now(session) - REKEY_LOOKBACK
    rows = await session.execute(
        sa.select(
            Trial.trial_id,
            Trial.evaluation_config,
            Trial.evaluation_config_digest,
            Trial.harbor_payload[RETAINED_REASONING_EFFORTS_KEY],
            TEAM_SEATS,
        ).where(Trial.evaluation_config.is_not(None), Trial.finished_at >= since)
    )
    # Trials only, not `completed_rounds` (Codex on #784): the migration re-keys every
    # older member, so an old worker can only complete a round under an old digest if
    # every task of it was ingested inside the minutes between migrate and deploy; the
    # sweep then registers that round under the new key and the old row goes incomplete.
    # Review: "a re-key marks no dataset" was shown invalid: score_refresh_update
    # watches evaluation_config_digest (20261022_in_transaction_scores.py), so the
    # UPDATE below queues the family and the drain marks its datasets.
    labelled: set[str] = set()
    for trial_id, document, digest, logged, seats in rows.tuples():
        read += 1
        current = round_identity_digest(document)
        if current is not None and current != digest:
            moved += 1
            await session.execute(
                sa.update(Trial)
                .where(Trial.trial_id == trial_id)
                .values(evaluation_config_digest=current)
            )
            # A campaign whose first tile scored in that window took the old digest
            # too; it moves with its trial, or a completion would not see its claims.
            await session.execute(
                sa.update(Campaign)
                .where(
                    Campaign.config_digest == digest,
                    Campaign.campaign_id.in_(
                        sa.select(CampaignTask.campaign_id).where(
                            CampaignTask.trial_id == trial_id
                        )
                    ),
                )
                .values(config_digest=current)
            )
            # So did the levels its log or agents named, which label a default row.
            levels = team_levels(seats) or logged
            if isinstance(levels, list) and await record_observed_efforts(
                session, current, levels
            ):
                labelled.add(current)
    await notify_leaderboard_pages(session, configs=labelled)
    await session.commit()
    return read, moved


async def _register_dataset(
    session: AsyncSession, dataset_id: UUID, task_count: int
) -> int:
    """Upsert one dataset's complete rounds and mark the ones that lost coverage."""
    # Every deployment's worker sweeps one database; holding the dataset's lock
    # before reading its rounds keeps a stale read from writing old members back.
    with pass_lap("lock"):
        await session.execute(
            sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
            {"scope": f"round-registry:{dataset_id}"},
        )
    # Review finding (PR 1140: the sweep reads outcomes a queued projection replaces)
    # stands: rows track current coverage in place, so the next sweep marks a round that
    # lost it incomplete or bumps its revision, as after a regrade. Waiting on the queue
    # would freeze a dataset's registry while any family stays failed.
    eligible = eligible_round_trials(community_scope(dataset_id))
    with pass_lap("rounds"):
        complete = await session.execute(
            sa.select(
                eligible.c.config_digest,
                eligible.c.round_pool,
                eligible.c.round_number,
                sa.func.array_agg(eligible.c.trial_id),
                sa.func.max(eligible.c.finished_at),
            )
            .group_by(
                eligible.c.config_digest,
                eligible.c.round_pool,
                eligible.c.round_number,
            )
            # Review (2026-10-08, completeness written twice): both read the one shared
            # eligible-trials query; the leaderboard needs score, cost and contributor
            # aggregates beside its check, so only "covers every task" repeats.
            .having(sa.func.count() == task_count)
        )
    with pass_lap("stored"):
        stored = {
            (row.config_digest, row.round_pool, row.round_number): row
            for row in await session.scalars(
                sa.select(CompletedRound).where(CompletedRound.dataset_id == dataset_id)
            )
        }
    now = await database_now(session)
    changed = 0
    numbered = False
    seen: set[tuple[str, str, int]] = set()
    with pass_lap("apply"):
        for digest, pool, number, trial_ids, completed_at in complete.all():
            pass_count("rounds")
            key = (digest, pool, number)
            seen.add(key)
            members = sorted(trial_ids)
            held = stored.get(key)
            wrote = await _apply(
                session, held, dataset_id, key, members, completed_at, now
            )
            changed += wrote
            numbered |= held is None and wrote > 0
        for key, row in stored.items():
            if key not in seen and row.incomplete_since is None:
                row.incomplete_since = now
                row.updated_at = now
                changed += 1
    with pass_lap("flush"):
        await session.flush()
    if numbered:
        # A page shows a round's Analyze button only once its id exists: the stored
        # row Zero publishes takes it here, and REST tabs read it on the notify.
        await refresh_round_ids(session, dataset_id)
        await notify_leaderboard_pages(session, datasets=[dataset_id])
    return changed


async def _apply(
    session: AsyncSession,
    row: CompletedRound | None,
    dataset_id: UUID,
    key: tuple[str, str, int],
    members: list[UUID],
    completed_at: datetime,
    now: datetime,
) -> int:
    """Insert a new round, or bring a stored one up to its current members."""
    digest = membership_digest(members)
    if row is None:
        # Every deployment's worker runs this sweep against one database; a round two
        # of them see at once is inserted by one, and the other's insert is a no-op.
        inserted = await session.execute(
            insert(CompletedRound)
            .values(
                round_id=uuid4(),
                dataset_id=dataset_id,
                config_digest=key[0],
                round_pool=key[1],
                round_number=key[2],
                member_trial_ids=members,
                membership_digest=digest,
                revision=1,
                completed_at=completed_at,
                updated_at=now,
            )
            .on_conflict_do_nothing(constraint="uq_completed_round_position")
        )
        return int(inserted.rowcount or 0)  # type: ignore[attr-defined]
    # Review (2026-10-08, an id keyed by position can name other trials later): by the
    # principal's option A, the id names a round position; `revision` and the digest
    # say when its trials changed. A per-membership id was the rejected option B.
    if row.membership_digest == digest and row.incomplete_since is None:
        return 0
    if row.membership_digest != digest:
        row.member_trial_ids = members
        row.membership_digest = digest
        row.revision += 1
    row.completed_at = completed_at
    row.incomplete_since = None
    row.updated_at = now
    return 1


async def round_members(
    session: AsyncSession, round_row: CompletedRound, principal: Principal
) -> list[CompletedRoundMemberRead]:
    """Each unpurged member `principal` may see, by trial id: the run routes' own rule,
    so a task made private or a run purged since the sweep drops out."""
    jobs = sa.select(Trial.job_id).where(Trial.trial_id.in_(round_row.member_trial_ids))
    membership = group_job_membership(job_ids=jobs)
    rows = await session.execute(
        sa.select(
            Trial.trial_id,
            Trial.task_id,
            Task.version,
            Trial.job_id,
            membership.c.group_id,
        )
        .join(JobSubmission, JobSubmission.job_id == Trial.job_id)
        .outerjoin(Task, Task.task_id == Trial.task_id)
        .outerjoin(membership, membership.c.job_id == Trial.job_id)
        .where(
            Trial.trial_id.in_(round_row.member_trial_ids),
            JobSubmission.purged_at.is_(None),
            job_visible_to(principal),
        )
        .order_by(Trial.trial_id)
    )
    return [
        CompletedRoundMemberRead(
            trial_id=trial_id,
            task_id=task_id,
            task_version=version,
            job_id=job_id,
            run_group_id=group_id,
        )
        for trial_id, task_id, version, job_id, group_id in rows.all()
    ]
