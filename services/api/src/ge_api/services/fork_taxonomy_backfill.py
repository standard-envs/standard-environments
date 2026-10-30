"""Label forks made before inheritance, and versions pushed over them."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.tables import Task
from ge_api.services.controlled_taxonomy import (
    inherit_task_taxonomy,
    inheritable_labels,
)
from ge_api.services.controlled_taxonomy_status import assigned_task


@dataclass(frozen=True, slots=True)
class ForkTaxonomyBackfillReport:
    """One pass over unlabelled fork lineage; `skipped` have no labels to inherit."""

    applied: bool
    selected: int
    skipped: tuple[UUID, ...]


async def backfill_fork_taxonomy(
    session: AsyncSession, *, apply: bool
) -> ForkTaxonomyBackfillReport:
    """Label forks and versions pushed over them, made before inheritance, with no model
    call; without `apply` it only reports, and a re-run skips what is labelled."""
    parent, previous = aliased(Task), aliased(Task)
    rows = (
        await session.execute(
            sa.select(Task, sa.func.coalesce(previous.task_id, parent.task_id))
            .outerjoin(parent, parent.digest == Task.forked_from_digest)
            .outerjoin(previous, previous.superseded_by_task_id == Task.task_id)
            .where(
                sa.or_(
                    Task.forked_from_digest.is_not(None),
                    previous.forked_from_digest.is_not(None),
                    assigned_task(previous.task_id),
                ),
                ~assigned_task(),
            )
            .order_by(Task.task_id)
        )
    ).all()
    skipped: list[UUID] = []
    # One pass and per-row reads stand: this is a one-off over a few hundred rows. Each
    # run labels one more step of a chain; repeat until `selected` equals `skipped`.
    for task, source_id in rows:
        if source_id is None or not (
            await inherit_task_taxonomy(session, source_id, task)
            if apply
            else await inheritable_labels(session, source_id)
        ):
            skipped.append(task.task_id)
    return ForkTaxonomyBackfillReport(apply, len(rows), tuple(skipped))


__all__ = ["ForkTaxonomyBackfillReport", "backfill_fork_taxonomy"]
