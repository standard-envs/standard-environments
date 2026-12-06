"""Stored Library scored-run count projection for canonical dataset publications."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.base import in_arrays, text_array, uuid_array
from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    JobSubmission,
    Task,
    TaskRunReturn,
)
from ge_api.services.agent_receipts import replaced_by_retry
from ge_api.services.run_visibility import (
    AUDIENCES,
    HARBOR_RUN_KIND,
    pinned_version_of,
    run_family,
    visitor_task_clause,
)
from ge_api.services.start_scans import start_scan
from ge_api.services.startup_reconcile import run_startup_reconcile_pass
from ge_api.services.trial_policy import completed_graded_run


def shared_scored_run_conditions() -> tuple[sa.ColumnElement[bool], ...]:
    """Shared signed-in audience eligibility for stored Library run counts."""
    return (
        JobSubmission.kind == HARBOR_RUN_KIND,
        completed_graded_run(),
        ~replaced_by_retry(),
        JobSubmission.purged_at.is_(None),
        AUDIENCES["signed_in"](),
    )


def _counts_from_scored_jobs() -> sa.Select[tuple[UUID, int, int]]:
    """Count each publication from its scored jobs, matched by index to members pinned
    at or above the job's version; STA-443 replaced an 18+ minute member-pair scan."""
    # Review (STA-443): this and the targeted form cannot drift apart: both read
    # shared_scored_run_conditions, run_family, pinned_version_of and
    # visitor_task_clause, only the join order differs, and parity found 0 of 565 off.
    ran = run_family("ran")
    scored = (
        sa.select(
            JobSubmission.job_id,
            ran.c.org,
            ran.c.name,
            ran.c.version,
            visitor_task_clause().label("public"),
        )
        .join(ran, ran.c.task_id == JobSubmission.task_id)
        .where(*shared_scored_run_conditions())
        .cte("scored_runs")
        .prefix_with("MATERIALIZED")
    )
    pinned = sa.orm.aliased(Task)
    return (
        sa.select(
            CanonicalDatasetTask.dataset_id,
            sa.func.count(sa.distinct(scored.c.job_id)).label("signed_in_count"),
            sa.func.count(sa.distinct(scored.c.job_id))
            .filter(scored.c.public)
            .label("public_count"),
        )
        .select_from(scored)
        .join(pinned, pinned_version_of(scored.c, pinned))
        .join(CanonicalDatasetTask, CanonicalDatasetTask.task_id == pinned.task_id)
        .group_by(CanonicalDatasetTask.dataset_id)
    )


def publication_shared_counts_select(
    target_dataset_ids: sa.ColumnElement[Any] | None = None,
) -> sa.Select[tuple[UUID, int, int]]:
    """Compute (dataset_id, signed_in_count, public_count) in one statement; targets
    start from their members, and with no target it starts from the scored jobs."""
    if target_dataset_ids is None:
        return _counts_from_scored_jobs()
    members_sq = (
        sa.select(CanonicalDatasetTask.dataset_id, CanonicalDatasetTask.task_id)
        .where(CanonicalDatasetTask.dataset_id == sa.any_(target_dataset_ids))
        .distinct()
        .subquery("target_members")
    )
    ran = run_family("ran")
    pinned = sa.orm.aliased(Task)
    matched_tasks = (
        sa.select(members_sq.c.dataset_id, ran.c.task_id)
        .select_from(members_sq)
        .join(pinned, pinned.task_id == members_sq.c.task_id)
        .join(ran, pinned_version_of(ran.c, pinned))
        .distinct()
        .subquery("ranked_target_tasks")
    )
    return (
        sa.select(
            matched_tasks.c.dataset_id,
            sa.func.count(sa.distinct(JobSubmission.job_id)).label("signed_in_count"),
            sa.func.count(sa.distinct(JobSubmission.job_id))
            .filter(visitor_task_clause())
            .label("public_count"),
        )
        .select_from(matched_tasks)
        .join(JobSubmission, JobSubmission.task_id == matched_tasks.c.task_id)
        .where(*shared_scored_run_conditions())
        .group_by(matched_tasks.c.dataset_id)
    )


async def _write_locked_counts(session: AsyncSession, locked: list[UUID]) -> int:
    """Recompute and write changed counts for already-locked publication IDs."""
    if not locked:
        return 0
    recounted = (
        await session.execute(publication_shared_counts_select(uuid_array(locked)))
    ).all()
    counts_by_id = {
        dataset_id: (int(signed_in_count), int(public_count))
        for dataset_id, signed_in_count, public_count in recounted
    }
    updates = sa.values(
        sa.column("dataset_id", sa.Uuid),
        sa.column("signed_in_count", sa.BigInteger),
        sa.column("public_count", sa.BigInteger),
        name="publication_count_updates",
    ).data(
        [(dataset_id, *counts_by_id.get(dataset_id, (0, 0))) for dataset_id in locked]
    )
    changed = await session.execute(
        sa.update(CanonicalDatasetPublication)
        .where(
            CanonicalDatasetPublication.dataset_id == updates.c.dataset_id,
            sa.or_(
                CanonicalDatasetPublication.signed_in_scored_run_count.is_distinct_from(
                    updates.c.signed_in_count
                ),
                CanonicalDatasetPublication.public_scored_run_count.is_distinct_from(
                    updates.c.public_count
                ),
            ),
        )
        .values(
            signed_in_scored_run_count=updates.c.signed_in_count,
            public_scored_run_count=updates.c.public_count,
        )
    )
    return int(getattr(changed, "rowcount", 0) or 0)


async def refresh_publication_run_counts(
    session: AsyncSession,
    *,
    families: Iterable[tuple[str, str]] = (),
    task_ids: Iterable[UUID] = (),
    dataset_ids: Iterable[UUID] = (),
) -> int:
    """Recompute and store both shared counts for affected publications in one pass."""
    target_ids: set[UUID] = set(dataset_ids)
    family_set: set[tuple[str, str]] = set(families)
    task_id_list = sorted(set(task_ids))
    if task_id_list:
        resolved = await session.execute(
            sa.select(Task.org, Task.name)
            .where(Task.task_id == sa.any_(uuid_array(task_id_list)))
            .distinct()
        )
        family_set.update((org, name) for org, name in resolved.all())
    if family_set:
        ordered = sorted(family_set)
        orgs = text_array(org for org, _ in ordered)
        names = text_array(name for _, name in ordered)
        pinned = sa.orm.aliased(Task)
        parent = sa.orm.aliased(Task)
        fork = sa.orm.aliased(Task)
        direct = (
            sa.select(CanonicalDatasetTask.dataset_id)
            .join(pinned, pinned.task_id == CanonicalDatasetTask.task_id)
            .where(in_arrays((pinned.org, pinned.name), orgs, names))
        )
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
        via_returned_child = (
            sa.select(CanonicalDatasetTask.dataset_id)
            .join(fork, fork.task_id == CanonicalDatasetTask.task_id)
            .join(TaskRunReturn, TaskRunReturn.fork_task_id == fork.task_id)
            .where(
                in_arrays(
                    (TaskRunReturn.parent_org, TaskRunReturn.parent_name),
                    orgs,
                    names,
                )
            )
        )
        found = await session.scalars(sa.union(direct, via_fork, via_returned_child))
        target_ids.update(found.all())
    if not target_ids:
        return 0

    ordered_ids = sorted(target_ids)
    # Lock only affected publication rows in deterministic order to avoid deadlocks.
    locked = list(
        (
            await session.scalars(
                sa.select(CanonicalDatasetPublication.dataset_id)
                .where(
                    CanonicalDatasetPublication.dataset_id
                    == sa.any_(uuid_array(ordered_ids))
                )
                .order_by(CanonicalDatasetPublication.dataset_id.asc())
                .with_for_update()
            )
        ).all()
    )
    return await _write_locked_counts(session, locked)


async def returned_fork_families(
    session: AsyncSession,
    parent_families: Iterable[tuple[str, str]],
) -> set[tuple[str, str]]:
    """Return fork (org, name) families that contribute runs to *parent_families*."""
    ordered = sorted(set(parent_families))
    if not ordered:
        return set()
    orgs = text_array(org for org, _ in ordered)
    names = text_array(name for _, name in ordered)
    rows = await session.execute(
        sa.select(Task.org, Task.name)
        .join(TaskRunReturn, TaskRunReturn.fork_task_id == Task.task_id)
        .where(
            in_arrays(
                (TaskRunReturn.parent_org, TaskRunReturn.parent_name), orgs, names
            )
        )
        .distinct()
    )
    return {(org, name) for org, name in rows.all()}


# Baselines on production, read-only: EXPLAIN (FORMAT JSON) total cost, and the slower
# of a cold and a warm run (cold 3.284 s, warm 2.479 s).
@start_scan(
    "publication_counts", cost=2_756_577.34, seconds=3.284, measured="2026-12-06"
)
def _drifted_publication_counts() -> sa.Select[tuple[UUID]]:
    """Each publication whose stored scored-run counts differ from a recount."""
    counts = publication_shared_counts_select().subquery("recounted_publications")
    pub = CanonicalDatasetPublication
    return (
        sa.select(pub.dataset_id)
        .outerjoin(counts, counts.c.dataset_id == pub.dataset_id)
        .where(
            sa.or_(
                pub.signed_in_scored_run_count.is_distinct_from(
                    sa.func.coalesce(counts.c.signed_in_count, 0)
                ),
                pub.public_scored_run_count.is_distinct_from(
                    sa.func.coalesce(counts.c.public_count, 0)
                ),
            )
        )
        .order_by(pub.dataset_id.asc())
    )


async def refresh_all_publication_run_counts(
    sessions: async_sessionmaker[AsyncSession],
) -> int:
    """Reconcile drifted publication counts once at startup, one publication per tx."""

    async def _repair_count(session: AsyncSession, dataset_id: UUID) -> int:
        """Recompute counts for one drifted publication."""
        return await refresh_publication_run_counts(session, dataset_ids=[dataset_id])

    return await run_startup_reconcile_pass(
        sessions,
        caller="refresh_all_publication_run_counts",
        lock_name="ge.publication_ranking.startup",
        scan="publication_counts",
        repair=_repair_count,
    )


async def publication_families_for_name(
    session: AsyncSession,
    name: str,
    *,
    current_only: bool = True,
) -> set[tuple[str, str]]:
    """Return task `(org, name)` families for publications of *name*."""
    stmt = (
        sa.select(Task.org, Task.name)
        .join(CanonicalDatasetTask, CanonicalDatasetTask.task_id == Task.task_id)
        .join(
            CanonicalDatasetPublication,
            CanonicalDatasetPublication.dataset_id == CanonicalDatasetTask.dataset_id,
        )
        .where(CanonicalDatasetPublication.name == name)
        .distinct()
    )
    if current_only:
        stmt = stmt.where(CanonicalDatasetPublication.is_current.is_(True))
    rows = await session.execute(stmt)
    return {(org, task_name) for org, task_name in rows.all()}


async def reconcile_publication_current_for_name(
    session: AsyncSession, name: str
) -> int:
    """Align `is_current` for *name* with `created_at DESC, dataset_id DESC`."""
    winner_id = await session.scalar(
        sa.select(CanonicalDatasetPublication.dataset_id)
        .where(CanonicalDatasetPublication.name == name)
        .order_by(
            CanonicalDatasetPublication.created_at.desc(),
            CanonicalDatasetPublication.dataset_id.desc(),
        )
        .limit(1)
    )
    if winner_id is None:
        return 0
    demoted = await session.execute(
        sa.update(CanonicalDatasetPublication)
        .where(
            CanonicalDatasetPublication.name == name,
            CanonicalDatasetPublication.is_current.is_(True),
            CanonicalDatasetPublication.dataset_id != winner_id,
        )
        .values(is_current=False)
    )
    promoted = await session.execute(
        sa.update(CanonicalDatasetPublication)
        .where(
            CanonicalDatasetPublication.dataset_id == winner_id,
            CanonicalDatasetPublication.is_current.is_(False),
        )
        .values(is_current=True)
    )
    return int(getattr(demoted, "rowcount", 0) or 0) + int(
        getattr(promoted, "rowcount", 0) or 0
    )


# Baselines on production, read-only: EXPLAIN (FORMAT JSON) total cost, and the slower
# of a cold and a warm run (cold 0.042 s, warm 0.018 s).
@start_scan("publication_current", cost=225.14, seconds=0.042, measured="2026-12-06")
def _drifted_current_flags() -> sa.Select[tuple[str]]:
    """Each suite name whose `is_current` marker is not on its newest publication."""
    pub = CanonicalDatasetPublication
    winners = (
        sa.select(pub.name, pub.dataset_id)
        .distinct(pub.name)
        .order_by(pub.name, pub.created_at.desc(), pub.dataset_id.desc())
        .subquery("expected_current_publications")
    )
    return (
        sa.select(pub.name)
        .join(winners, winners.c.name == pub.name)
        .where(
            sa.or_(
                sa.and_(
                    pub.dataset_id == winners.c.dataset_id, pub.is_current.is_(False)
                ),
                sa.and_(
                    pub.dataset_id != winners.c.dataset_id, pub.is_current.is_(True)
                ),
            )
        )
        .distinct()
        .order_by(pub.name.asc())
    )


async def reconcile_publication_current_flags(
    sessions: async_sessionmaker[AsyncSession],
) -> int:
    """Reconcile drifted `is_current` markers once at startup, one suite per tx."""
    from ge_api.services.lock_order import lock_families

    async def _repair_name(session: AsyncSession, name: str) -> int:
        """Lock one drifted suite in canonical order and align its `is_current` row."""
        await session.execute(
            sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:identity, 0))"),
            {"identity": f"ge:dataset-name:{name}"},
        )
        families = await publication_families_for_name(
            session, name, current_only=False
        )
        if families:
            fork_families = await returned_fork_families(session, families)
            await lock_families(session, families | fork_families)
        return await reconcile_publication_current_for_name(session, name)

    return await run_startup_reconcile_pass(
        sessions,
        caller="reconcile_publication_current_flags",
        lock_name="ge.publication_current.startup",
        scan="publication_current",
        repair=_repair_name,
    )
