"""One stored row per run group: kept current off the job's commit, read by REST.

Triggers append an ask in the writing commit, and one worker consumer recalculates each
asked group with `_run_group_reads`, the only calculator of a group's numbers.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Collection, Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.base import uuid_array
from ge_api.db.tables import (
    JobSubmission,
    RunGroup,
    RunGroupActivity,
    RunGroupSummary,
    RunGroupSummaryAsk,
)
from ge_api.schemas import RunGroupRead, RunGroupStockoutMarkRead
from ge_api.services.ask_consumer import AskQueue, serve_asks
from ge_api.services.benchmark_access import group_runs
from ge_api.services.board_keys import store_run_page_keys
from ge_api.services.run_ends import release_paused
from ge_api.services.run_group_keys import store_group_keys
from ge_api.services.run_group_retries import (
    newer_version_task_ids,
    owner_principal,
    settled_failed_or_void_tasks,
)
from ge_api.services.run_group_settlement import unsettled
from ge_api.services.run_group_visibility import (
    group_list_filters,
    group_trial_data_readable_to,
    open_groups,
    targets_without_trial_lineups,
    trial_data_visible_to_group_list,
    withhold_trial_derived_data,
)
from ge_api.services.run_groups import (
    RunGroupNotFound,
    _run_group_reads,
    canonical_run_group_digest,
    evidence_readable_group_ids,
    group_skill_overlays,
    group_viewer_owns,
    read_run_group,
    stockout_read,
)
from ge_api.services.worker_wakes import worker_wakes
from ge_core.gcp_batch.placement import STOCKOUT_TTL_SECONDS
from ge_core.ports.identity import Principal
from ge_core.ports.runner import RunStatus

logger = logging.getLogger(__name__)

#: The worker wake a new ask sends, on the channel every live change uses.
SUMMARY_SUBJECT = "queue:run-group-summaries"
#: One pass costs up to 676 ms over a 32 ms link (2026-11-06), and 5 s was the old
#: list timer, so a group recalculates at most this often through a run.
SPACING_SECONDS = 5
#: Large or owner-only fields kept out of the Zero-synced `summary` column.
DETAIL_FIELDS = frozenset({"children", "harbor_aggregates", "skill_overlay"})
#: Bump when what `_run_group_reads`, `_parts` or `_collapsed_facts` computes changes
#: with no change to the read model, so worker start refills every stored row.
CALCULATION_VERSION = 14
_TRIAL_LINEUP_TARGETS = "trial_lineup_targets"
#: The summary key a campaign group's newer task versions are stored under.
NEWER_VERSIONS = "newer_version_task_ids"


def without_prose(schema: Any) -> Any:
    """A JSON schema with its descriptions and titles removed, so a docstring edit
    leaves stored rows current."""
    if isinstance(schema, dict):
        return {
            key: without_prose(value)
            for key, value in schema.items()
            if not (key in ("description", "title") and isinstance(value, str))
        }
    if isinstance(schema, list):
        return [without_prose(value) for value in schema]
    return schema


#: What a row was written for; a reader calculates a row of any other, and worker start
#: asks for it.
SHAPE = canonical_run_group_digest(
    [CALCULATION_VERSION, without_prose(RunGroupRead.model_json_schema())]
)
#: Advisory lock class: one recalculation of a group at a time across workers.
_LOCK_CLASS = 1525


def _lock_key(
    group_id: UUID | sa.ColumnElement[UUID],
) -> tuple[int, sa.ColumnElement[int]]:
    """The advisory lock a group's stored row is written under."""
    key = str(group_id) if isinstance(group_id, UUID) else sa.cast(group_id, sa.Text)
    return _LOCK_CLASS, sa.func.hashtext(key)


# Review (#1531, unread derived flags) does not hold: Zero publishes `summary`, not
# `detail`, so PR 3 of the zero-first-reads plan reads these two for collapsed rows.
def _collapsed_facts(read: RunGroupRead) -> dict[str, bool]:
    """What a collapsed row derives from `children`, so it renders without `detail`."""
    progress = read.progress
    retried = any(
        child.current_job_id not in (None, child.job_id) for child in read.children
    )
    return {
        "has_nonterminal_child": any(
            child.status in (RunStatus.PENDING, RunStatus.RUNNING)
            for child in read.children
        )
        and read.trial_data_visible,
        "has_analyzable_slots": read.trial_data_visible
        and (
            retried
            or (read.attempts.complete_count or 0) > 0
            or (progress.cancelled_count or 0) == 0
            or (progress.succeeded_count or 0)
            + (progress.failed_count or 0)
            + (progress.queued_count or 0)
            + (progress.running_count or 0)
            > 0
        ),
    }


def _parts(read: RunGroupRead) -> tuple[dict[str, Any], dict[str, Any]]:
    """Split a read into `summary` and `detail`; clock-derived fields are never stored,
    so a stockout keeps only its marks and a reader derives the rest."""
    summary_read = read
    detail_fields = set(DETAIL_FIELDS)
    has_trial_lineups = read.trial_data_visible and bool(read._trial_lineup_targets)
    if has_trial_lineups:
        summary_read = read.model_copy(
            update={"targets": targets_without_trial_lineups(read)}
        )
        detail_fields.add("targets")
    summary = summary_read.model_dump(mode="json", exclude=set(DETAIL_FIELDS))
    detail = read.model_dump(mode="json", include=detail_fields)
    if has_trial_lineups:
        detail[_TRIAL_LINEUP_TARGETS] = sorted(read._trial_lineup_targets)
    if read.stockout is not None:
        summary["stockout"] = read.stockout.model_dump(
            mode="json", include={"machine_type", "region", "marks"}
        )
        # A Zero reader ages the marks itself, so the row says how long a mark lives.
        summary["stockout"]["ttl_seconds"] = STOCKOUT_TTL_SECONDS
    summary.update(_collapsed_facts(read))
    return summary, detail


async def _newer_versions(session: AsyncSession, group: RunGroup) -> list[UUID] | None:
    """A Community campaign group's newer task versions as its submitter's retry state
    lists them: empty when no slot settled failed or void, and None for other groups."""
    if None in (group.campaign_id, group.custom_benchmark_id) or group.comparison_id:
        return None
    # Migration `e9cb8dc66a24` asks for exactly the groups this gate passes, matched on
    # the same three fields, whether or not their row holds the list yet.
    ran = await settled_failed_or_void_tasks(session, group)
    if not ran:
        return []
    # Review finding shown invalid (role and shares ask nothing): on a live campaign's
    # published benchmark every member reads and runs for any account, and the rest is
    # the submitter's own; ending, unpublish, archive and delete all cancel the group.
    submitter = await owner_principal(session, group.submitted_by)
    # Review finding shown invalid (recompute cost, also in `store_answer`): an ask row
    # does not record what changed, so each pass recomputes the list; a quiet group
    # sends only the settled-slot reads, and a control route has already committed.
    return await newer_version_task_ids(session, group, submitter, ran=ran)


async def store_run_group(
    session: AsyncSession,
    group: RunGroup,
    read: RunGroupRead,
    *,
    shared_trial_data_visible: bool | None = None,
) -> None:
    """Write *read* when it differs from the stored row; a pass that changes nothing
    writes nothing, so `computed_at` moves only when the numbers do."""
    if shared_trial_data_visible is None:
        shared_trial_data_visible = await trial_data_visible_to_group_list(
            session, group
        )
    if shared_trial_data_visible:
        read = read.model_copy(update={"trial_data_visible": True})
    else:
        read = withhold_trial_derived_data(read)
    summary, detail = _parts(read)
    # Review finding shown invalid (the list's error stops the row): its refusals read
    # as [], so only a database error raises, which ends this pass's own reads too, and
    # cancel, pause and resume commit before `store_answer`; Rerun never calls it.
    newer = await _newer_versions(session, group) if read.trial_data_visible else None
    if newer is not None:
        summary[NEWER_VERSIONS] = [str(task_id) for task_id in newer]
    source = [
        str(group.dataset_id),
        str(group.custom_benchmark_id),
        group.submitted_by,
        group.owner_only,
        group.created_at.isoformat(),
    ]
    digest = canonical_run_group_digest([SHAPE, source, summary, detail])
    row = await session.get(RunGroupSummary, group.group_id, populate_existing=True)
    if row is not None and row.digest == digest:
        return
    if row is None:
        row = RunGroupSummary(group_id=group.group_id)
        session.add(row)
    row.dataset_id = group.dataset_id
    row.custom_benchmark_id = group.custom_benchmark_id
    row.submitted_by = group.submitted_by
    row.owner_only = group.owner_only
    row.created_at = group.created_at
    row.summary = summary
    row.detail = detail
    row.trial_data_visible = read.trial_data_visible
    row.digest = digest
    row.shape = SHAPE
    row.computed_at = sa.func.now()
    await session.flush()


def _has_purge(group_id: Any) -> sa.Exists:
    """A shared summary cannot supply the audit detail once a job is purged."""
    ids = (
        [group_id]
        if isinstance(group_id, UUID)
        else sa.select(group_id).correlate(RunGroup)
    )
    runs = group_runs(ids)
    return (
        sa.select(1)
        .join_from(runs, JobSubmission, JobSubmission.job_id == runs.c.job_id)
        .where(JobSubmission.purged_at.is_not(None))
        .exists()
    )


async def discard_job_summaries(session: AsyncSession, job_id: UUID) -> None:
    """Remove pre-purge numbers in the deletion commit, after any in-flight writer.
    The job update asks the summary pass for a replacement."""
    runs = group_runs(job_ids=[job_id])
    affected = sa.select(runs.c.group_id).distinct()
    groups = affected.subquery()
    await session.execute(
        sa.select(
            sa.func.pg_advisory_xact_lock(*_lock_key(groups.c.group_id))
        ).order_by(groups.c.group_id)
    )
    await session.execute(
        sa.delete(RunGroupSummary).where(RunGroupSummary.group_id.in_(affected))
    )


async def store_answer(
    session: AsyncSession, group_id: UUID, principal: Principal
) -> RunGroupRead:
    """Read the actor's control result under the group lock.
    After a purge, recalculate the shared row and return the actor's audit read."""
    # Before the read, so a pass that committed first is read and never written over.
    await session.execute(
        sa.select(sa.func.pg_advisory_xact_lock(*_lock_key(group_id)))
    )
    group = await session.get(RunGroup, group_id, populate_existing=True)
    if group is None:
        raise RunGroupNotFound(f"no run group {group_id}")
    read = await read_run_group(session, group_id, principal)
    if await session.scalar(sa.select(_has_purge(group_id))):
        await _store_shared(session, group)
    else:
        await store_run_group(session, group, read)
    session.add(RunGroupSummaryAsk(group_id=group_id))
    await session.commit()
    return read


async def _store_shared(session: AsyncSession, group: RunGroup) -> None:
    """Calculate the shared row under the group lock, keeping the overlay in detail."""
    [read] = await _run_group_reads(session, (group,))
    if read.skill_overlay is None:
        overlays = await group_skill_overlays(session, (group.group_id,))
        if (overlay := overlays.get(group.group_id)) is not None:
            read = read.model_copy(update={"skill_overlay": overlay})
    await store_run_group(
        session, group, read, shared_trial_data_visible=read.trial_data_visible
    )


async def refresh_group(session: AsyncSession, group_id: UUID) -> bool:
    """Recalculate a group and clear the asks it answers, in the caller's transaction;
    False when another worker holds the group, leaving its asks for the next pass."""
    if not await session.scalar(
        sa.select(sa.func.pg_try_advisory_xact_lock(*_lock_key(group_id)))
    ):
        return False
    # Read first and delete by id: an ask committing during the pass stays for the next.
    asks = list(
        await session.scalars(
            sa.select(RunGroupSummaryAsk.ask_id).where(
                RunGroupSummaryAsk.group_id == group_id
            )
        )
    )
    group = await session.get(RunGroup, group_id, populate_existing=True)
    if group is not None:
        await _store_shared(session, group)
        if (
            group.paused_at is not None
            and await unsettled(session, [group_id])
            and not await unsettled(session, [group_id], paused=False)
        ):
            await release_paused(session, [group_id])
    await session.execute(
        sa.delete(RunGroupSummaryAsk).where(
            RunGroupSummaryAsk.ask_id
            == sa.any_(sa.literal(asks, sa.ARRAY(sa.BigInteger)))
        )
    )
    # Last, so the keys lock, and the board key lock a page write adds, are held for the
    # commit alone. A failed summary's group is keyed by `_key_asked`, with no summary.
    await _key(session, [group_id])
    return True


async def _key(session: AsyncSession, group_ids: Collection[UUID] | None) -> None:
    """Write the keys of *group_ids*, every group's when None, then key again each
    stored benchmark page that reads a run this write moved or its owner cannot see."""
    moved = await store_group_keys(session, group_ids)
    # Review (a pass over every group names none, so a hidden run it does not move
    # narrows no page) does not hold: only worker start passes None, and its run pass
    # keys every stored page from these same group keys (`store_board_keys`).
    await store_run_page_keys(session, group_ids or (), moved)


async def drain_asks(
    factory: async_sessionmaker[AsyncSession],
) -> tuple[bool, bool]:
    """Recalculate every asked group once, each in its own commit; returns whether any
    group was asked and whether one failed, whose asks stay for the retry."""
    async with factory() as session:
        groups = list(
            await session.scalars(sa.select(RunGroupSummaryAsk.group_id).distinct())
        )
    read: set[int] = set()
    # Subscribed before the first read, so an ask committing after it sets `arrived`.
    with worker_wakes.subscription([SUMMARY_SUBJECT]) as arrived:
        unkeyed = failed = await _key_asked(factory, read)
        for group_id in groups:
            try:
                async with factory() as session, session.begin():
                    await refresh_group(session, group_id)
            except Exception:  # noqa: BLE001 -- one group must not hold up the others
                logger.exception("run group summary pass failed group=%s", group_id)
                failed = True
            # Zero lists a group by its stored keys alone, so an ask's wake, a failed
            # key write or a listener that is down has the asks read before the next.
            if unkeyed or arrived.is_set() or not worker_wakes.available:
                arrived.clear()
                unkeyed = await _key_asked(factory, read)
                failed |= unkeyed
    return bool(groups), failed


async def _key_asked(factory: async_sessionmaker[AsyncSession], read: set[int]) -> bool:
    """Write the keys of every group asked for since *read* last grew, in one commit
    that recalculates no summary; returns whether it failed, its asks then unread."""
    try:
        async with factory() as session, session.begin():
            # Every ask, not those past a bound: a lower id can commit after a higher.
            asked = (
                await session.execute(
                    sa.select(RunGroupSummaryAsk.ask_id, RunGroupSummaryAsk.group_id)
                )
            ).all()
            late = {group_id for ask, group_id in asked if ask not in read}
            await _key(session, late)
    except Exception:  # noqa: BLE001 -- the summaries are still calculated
        logger.exception("run group key pass failed")
        return True
    read.update(ask for ask, _group in asked)
    return False


async def ask_for_stale_rows(factory: async_sessionmaker[AsyncSession]) -> None:
    """Ask for every group with no row or a row of an older shape, in one statement,
    and make every group's stored keys the calculated ones."""
    stale = (
        sa.select(RunGroup.group_id)
        .outerjoin(RunGroupSummary, RunGroupSummary.group_id == RunGroup.group_id)
        .where(
            sa.or_(RunGroupSummary.group_id.is_(None), RunGroupSummary.shape != SHAPE)
        )
    )
    async with factory() as session, session.begin():
        await session.execute(
            sa.insert(RunGroupSummaryAsk).from_select(["group_id"], stale)
        )
        # An older worker's pass clears asks and writes no key, and a changed key rule
        # asks for no group; one statement (45 ms, 607 groups, 2026-11-29) covers both.
        await _key(session, None)
    await fill_activity(factory)


async def fill_activity(factory: async_sessionmaker[AsyncSession]) -> None:
    """Write the activity row of each custom benchmark group whose summary was stored
    before the trigger was, one commit per group, so a restart resumes."""
    stored = RunGroupSummary
    async with factory() as session:
        missing = await session.scalars(
            sa.select(stored.group_id)
            .outerjoin(RunGroupActivity, RunGroupActivity.group_id == stored.group_id)
            .where(
                stored.custom_benchmark_id.is_not(None),
                RunGroupActivity.group_id.is_(None),
            )
            .order_by(stored.group_id)
        )
        group_ids = list(missing)
    for group_id in group_ids:
        async with factory() as session, session.begin():
            # Locked in a statement of its own, so the next one reads the row a
            # concurrent write left, and a deleted group's row is not there to read.
            await session.execute(
                sa.select(stored.group_id)
                .where(stored.group_id == group_id)
                .with_for_update(key_share=True)
            )
            await session.execute(
                sa.select(
                    sa.func.store_run_group_activity(
                        stored.group_id,
                        stored.custom_benchmark_id,
                        stored.submitted_by,
                        stored.trial_data_visible,
                        stored.summary,
                    )
                ).where(stored.group_id == group_id)
            )


async def run_group_summaries(
    factory: async_sessionmaker[AsyncSession], stop: asyncio.Event
) -> None:
    """Serve each ask as it commits (`serve_asks`), leaving one gap after a pass that
    did work."""
    queue = AskQueue(
        "run group summary",
        SUMMARY_SUBJECT,
        lambda: ask_for_stale_rows(factory),
        lambda: drain_asks(factory),
        SPACING_SECONDS,
    )
    await serve_asks(queue, stop)


def _stored_read(
    group_id: UUID, stored: RunGroupSummary | None, now: datetime
) -> RunGroupRead | None:
    """The read a row holds as of *now*, or None for the caller to calculate."""
    if stored is None:
        logger.warning("run_group_live_read group=%s reason=missing", group_id)
        return None
    if stored.shape != SHAPE:
        logger.warning("run_group_live_read group=%s reason=shape", group_id)
        return None
    # Review (#1531, a non-object summary breaks reads) does not hold: `store_run_group`
    # is the only writer and stores a validated `RunGroupRead` dump, always an object,
    # and an older read model already reads live through the SHAPE check above.
    summary = dict(stored.summary)
    stockout = summary.pop("stockout", None)
    try:
        detail = dict(stored.detail)
        trial_lineup_targets = detail.pop(_TRIAL_LINEUP_TARGETS, ())
        read = RunGroupRead.model_validate(
            {
                **summary,
                **detail,
                "stockout": stockout
                and stockout_read(
                    stockout["machine_type"],
                    stockout["region"],
                    [
                        RunGroupStockoutMarkRead.model_validate(mark)
                        for mark in stockout["marks"]
                    ],
                    now,
                ),
            }
        )
        read._trial_lineup_targets = frozenset(trial_lineup_targets)
        return read if read.trial_data_visible else withhold_trial_derived_data(read)
    except (KeyError, TypeError, ValidationError):
        logger.warning("run_group_live_read group=%s reason=schema", group_id)
        return None


def _joined(*extra: Any, detail: Principal | None = None) -> sa.Select[Any]:
    """Read stored values unless the group page needs the original audit totals."""
    match: sa.ColumnElement[bool] = RunGroupSummary.group_id == RunGroup.group_id
    if detail is not None:
        audit = (
            sa.true() if detail.is_admin else RunGroup.submitted_by == detail.user_id
        )
        match = sa.and_(match, ~sa.and_(audit, _has_purge(RunGroup.group_id)))
    return sa.select(RunGroup, RunGroupSummary, sa.func.now(), *extra).outerjoin(
        RunGroupSummary, match
    )


def _viewer_read(
    group: RunGroup,
    read: RunGroupRead,
    *,
    principal: Principal | None,
    can_read_trials: bool,
) -> RunGroupRead:
    """Apply per-viewer trial withholding and owner-only skill-overlay redaction."""
    if (
        principal is not None
        and group.submitted_by != principal.user_id
        and read.trial_data_visible
        and not can_read_trials
    ):
        read = withhold_trial_derived_data(read)
    if not group_viewer_owns(group, principal) and read.skill_overlay is not None:
        read = read.model_copy(update={"skill_overlay": None})
    return read


async def _reads(
    session: AsyncSession,
    rows: Sequence[Any],
    *,
    principal: Principal | None = None,
    shared_projection: bool = False,
) -> list[RunGroupRead]:
    """Each row's stored read, in order; a group with no usable row is calculated."""
    reads: dict[UUID, RunGroupRead] = {}
    missing: list[RunGroup] = []
    owner_missing: list[RunGroup] = []
    for row in rows:
        group, stored, now = row[0], row[1], row[2]
        read = _stored_read(group.group_id, stored, now)
        owner = principal is not None and group.submitted_by == principal.user_id
        can_read_trials = principal is not None and row[3]
        if read is None or (owner and not read.trial_data_visible):
            (owner_missing if owner else missing).append(group)
        # Review finding (partial per-reader sums leak) shown invalid: this recomputes
        # the whole group, and `_run_group_reads` masks every field if one contributor
        # is unreadable; per-viewer Zero projections remain a T83 follow-up.
        elif not shared_projection and can_read_trials and not read.trial_data_visible:
            missing.append(group)
        else:
            reads[group.group_id] = read
    for read in await _run_group_reads(
        session, tuple(owner_missing), principal=principal
    ):
        reads[read.group_id] = read
    missing_principal = None if shared_projection else principal
    missing_reads = await _run_group_reads(
        session, tuple(missing), principal=missing_principal
    )
    overlay_group_ids = (
        tuple(
            group.group_id
            for group, read in zip(missing, missing_reads, strict=True)
            if read.skill_overlay is None and group_viewer_owns(group, principal)
        )
        if shared_projection
        else ()
    )
    overlays = (
        await group_skill_overlays(session, overlay_group_ids)
        if overlay_group_ids
        else {}
    )
    for read in missing_reads:
        adjusted = (
            read if read.trial_data_visible else withhold_trial_derived_data(read)
        )
        if (
            adjusted.skill_overlay is None
            and (overlay := overlays.get(read.group_id)) is not None
        ):
            adjusted = adjusted.model_copy(update={"skill_overlay": overlay})
        reads[read.group_id] = adjusted
    # Stored and recalculated non-owner reads get one mask: either may answer for the
    # shared audience, which can open trials this reader cannot (`row[3]`).
    return [
        _viewer_read(
            row[0],
            reads[row[0].group_id],
            principal=principal,
            can_read_trials=bool(row[3]),
        )
        for row in rows
    ]


async def read_stored_run_group(
    session: AsyncSession, group_id: UUID, principal: Principal
) -> RunGroupRead:
    """Read a group's stored row for anyone who may read the group."""
    rows = (
        await session.execute(
            _joined(detail=principal)
            .where(RunGroup.group_id == group_id)
            .execution_options(populate_existing=True)
        )
    ).all()
    if not rows or group_id not in await evidence_readable_group_ids(
        session, (rows[0][0],), principal
    ):
        raise RunGroupNotFound(f"no run group {group_id}")
    group, stored, now = rows[0]
    readable = group.submitted_by == principal.user_id or bool(
        await open_groups(session, [group_id], principal)
    )
    row = (group, stored, now, readable)
    return (await _reads(session, [row], principal=principal))[0]


async def list_run_groups(
    session: AsyncSession,
    principal: Principal,
    *,
    dataset_id: UUID | None,
    custom_benchmark_id: UUID | None = None,
    group_ids: Sequence[UUID] | None = None,
    limit: int,
    offset: int,
) -> tuple[list[RunGroupRead], int]:
    """List authorized groups and their total for a dataset or private benchmark, in
    one statement over the stored rows; *group_ids* only narrows that list."""
    filters = group_list_filters(principal, dataset_id, custom_benchmark_id)
    if group_ids is not None:
        filters.append(RunGroup.group_id == sa.any_(uuid_array(group_ids)))
    rows = (
        await session.execute(
            _joined(
                group_trial_data_readable_to(principal, probe_each_trial=True),
                sa.func.count().over(),
            )
            .where(*filters)
            .order_by(RunGroup.created_at.desc(), RunGroup.group_id.desc())
            .limit(limit)
            .offset(offset)
            .execution_options(populate_existing=True)
        )
    ).all()
    if rows:
        return (
            await _reads(session, rows, principal=principal, shared_projection=True),
            rows[0][4],
        )
    # A page past the end returns no row to carry the total.
    total = await session.scalar(
        sa.select(sa.func.count()).select_from(RunGroup).where(*filters)
    )
    return [], total or 0
