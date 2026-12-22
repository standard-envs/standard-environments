"""Label forks made before inheritance, and versions pushed over them."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.base import uuid_array
from ge_api.db.tables import CustomBenchmark, CustomBenchmarkTask, Task
from ge_api.services.controlled_taxonomy import (
    inherit_task_taxonomy,
    inheritable_labels,
    mark_taxonomy_boards,
)
from ge_api.services.controlled_taxonomy_status import assigned_task
from ge_api.services.custom_benchmarks import refresh_listings


@dataclass(frozen=True, slots=True)
class ForkTaxonomyBackfillReport:
    """One pass over unlabelled fork lineage; `skipped` it did not label: no labels to
    inherit, or labelled by another writer since its read."""

    applied: bool
    selected: int
    skipped: tuple[UUID, ...]


async def backfill_fork_taxonomy(
    session: AsyncSession, *, apply: bool
) -> ForkTaxonomyBackfillReport:
    """Label forks and versions pushed over them, made before inheritance, with no model
    call; without `apply` it only reports, and a re-run skips what is labelled."""
    parent, previous, pushed = aliased(Task), aliased(Task), aliased(Task)
    lineage = (
        sa.select(Task.task_id, Task.superseded_by_task_id)
        .where(Task.forked_from_digest.is_not(None))
        .cte("fork_lineage", recursive=True)
    )
    lineage = lineage.union(
        sa.select(pushed.task_id, pushed.superseded_by_task_id).where(
            pushed.task_id == lineage.c.superseded_by_task_id
        )
    )
    rows = (
        await session.execute(
            sa.select(Task, sa.func.coalesce(previous.task_id, parent.task_id))
            .outerjoin(parent, parent.digest == Task.forked_from_digest)
            .outerjoin(previous, previous.superseded_by_task_id == Task.task_id)
            .where(Task.task_id.in_(sa.select(lineage.c.task_id)), ~assigned_task())
            .order_by(Task.task_id)
        )
    ).all()
    skipped: list[UUID] = []
    labelled: set[UUID] = set()
    if apply:
        from ge_api.services.canonical_task_counts import lock_task_writes

        # Every labelled task's row and member rows lock first (`lock_order.py`).
        written = [task.task_id for task, source in rows if source is not None]
        await lock_task_writes(session, tasks=written)
        # A fork labelled between the read and the lock keeps its labels.
        labelled = set(
            await session.scalars(
                sa.select(Task.task_id).where(
                    Task.task_id == sa.any_(uuid_array(written)), assigned_task()
                )
            )
        )
    # One pass and per-row reads stand: this is a one-off over a few hundred rows. A
    # task read before its source is skipped; repeat until `selected` equals `skipped`.
    # Review (2026-12-06, pre-push): a fork labelled since the read is skipped, not
    # retried: the next run does not select it, so that loop still converges.
    relabeled_ids: list[UUID] = []
    relabeled_families: set[tuple[str, str]] = set()
    for task, source_id in rows:
        if (
            source_id is None
            or task.task_id in labelled
            or not (
                await inherit_task_taxonomy(session, source_id, task)
                if apply
                else await inheritable_labels(session, source_id)
            )
        ):
            skipped.append(task.task_id)
        elif apply:
            relabeled_ids.append(task.task_id)
            org = getattr(task, "org", None)
            name = getattr(task, "name", None)
            if org is not None and name is not None:
                relabeled_families.add((org, name))
    if apply and relabeled_ids:
        members = sa.select(CustomBenchmarkTask.benchmark_id).where(
            CustomBenchmarkTask.task_id == sa.any_(uuid_array(relabeled_ids))
        )
        await refresh_listings(session, CustomBenchmark.benchmark_id.in_(members))
    if apply and relabeled_families:
        await mark_taxonomy_boards(session, relabeled_families)
    return ForkTaxonomyBackfillReport(apply, len(rows), tuple(skipped))


__all__ = ["ForkTaxonomyBackfillReport", "backfill_fork_taxonomy"]
