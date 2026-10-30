"""Read-only coverage status for the controlled benchmark taxonomy."""

from __future__ import annotations

from decimal import Decimal
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    Task,
    TaskTaxonomyAssignment,
    TaskTaxonomyClassificationRun,
)
from ge_api.services.controlled_taxonomy_reports import ControlledTaxonomyStatus
from ge_api.services.dataset_filters import current_publication_ids
from ge_core.models.task import TaskProvenance
from ge_core.task_taxonomy import TAXONOMY_CLASSIFIER_VERSION, TAXONOMY_REGISTRY


def reachable_task() -> sa.ColumnElement[bool]:
    return sa.exists(
        sa.select(1)
        .select_from(CanonicalDatasetTask)
        .join(
            CanonicalDatasetPublication,
            CanonicalDatasetPublication.dataset_id == CanonicalDatasetTask.dataset_id,
        )
        .where(CanonicalDatasetTask.task_id == Task.task_id)
    )


def current_task() -> sa.ColumnElement[bool]:
    return sa.exists(
        sa.select(1)
        .select_from(CanonicalDatasetTask)
        .where(
            CanonicalDatasetTask.task_id == Task.task_id,
            CanonicalDatasetTask.dataset_id.in_(current_publication_ids()),
        )
    )


def assigned_task(
    task_id: InstrumentedAttribute[UUID] = Task.task_id,
) -> sa.ColumnElement[bool]:
    """Whether the task `task_id` names, the query's `Task` unless an alias's column is
    given, holds any label at the current registry version."""
    return sa.exists().where(
        TaskTaxonomyAssignment.task_id == task_id,
        TaskTaxonomyAssignment.taxonomy_version == TAXONOMY_REGISTRY.version,
    )


async def controlled_taxonomy_status(
    session: AsyncSession,
) -> ControlledTaxonomyStatus:
    async def counts(*, current: bool) -> tuple[int, int]:
        conditions = [
            Task.provenance == TaskProvenance.BENCHMARK_REFERENCE,
            reachable_task(),
        ]
        if current:
            conditions.append(current_task())
        row = (
            await session.execute(
                sa.select(
                    sa.func.count(Task.task_id),
                    sa.func.count(Task.task_id).filter(assigned_task()),
                ).where(*conditions)
            )
        ).one()
        return int(row[0] or 0), int(row[1] or 0)

    current_total, current_assigned = await counts(current=True)
    reachable_total, reachable_assigned = await counts(current=False)
    run_counts = (
        await session.execute(
            sa.select(
                sa.func.count().filter(
                    TaskTaxonomyClassificationRun.status == "accepted"
                ),
                sa.func.count().filter(
                    TaskTaxonomyClassificationRun.status == "unresolved"
                ),
                sa.func.count().filter(
                    sa.and_(
                        TaskTaxonomyClassificationRun.status == "accepted",
                        TaskTaxonomyClassificationRun.cost_usd == 0,
                    )
                ),
                sa.func.count().filter(
                    TaskTaxonomyClassificationRun.fallback_reason.is_not(None)
                ),
                sa.func.count().filter(
                    TaskTaxonomyClassificationRun.cost_usd.is_(None)
                ),
                sa.func.coalesce(
                    sa.func.sum(TaskTaxonomyClassificationRun.cost_usd), 0
                ),
            )
            .select_from(TaskTaxonomyClassificationRun)
            .join(Task, Task.task_id == TaskTaxonomyClassificationRun.task_id)
            .where(
                TaskTaxonomyClassificationRun.taxonomy_version
                == TAXONOMY_REGISTRY.version,
                TaskTaxonomyClassificationRun.classifier_version
                == TAXONOMY_CLASSIFIER_VERSION,
                Task.provenance == TaskProvenance.BENCHMARK_REFERENCE,
                reachable_task(),
            )
        )
    ).one()
    latest = (
        sa.select(
            TaskTaxonomyClassificationRun.status,
            sa.func.row_number()
            .over(
                partition_by=TaskTaxonomyClassificationRun.task_id,
                order_by=(
                    TaskTaxonomyClassificationRun.created_at.desc(),
                    TaskTaxonomyClassificationRun.classification_id.desc(),
                ),
            )
            .label("position"),
        )
        .join(Task, Task.task_id == TaskTaxonomyClassificationRun.task_id)
        .where(
            TaskTaxonomyClassificationRun.taxonomy_version == TAXONOMY_REGISTRY.version,
            TaskTaxonomyClassificationRun.classifier_version
            == TAXONOMY_CLASSIFIER_VERSION,
            Task.provenance == TaskProvenance.BENCHMARK_REFERENCE,
            reachable_task(),
        )
        .subquery()
    )
    latest_unresolved = await session.scalar(
        sa.select(sa.func.count())
        .select_from(latest)
        .where(latest.c.position == 1, latest.c.status == "unresolved")
    )
    return ControlledTaxonomyStatus(
        current_total=current_total,
        current_assigned=current_assigned,
        current_pending=current_total - current_assigned,
        reachable_total=reachable_total,
        reachable_assigned=reachable_assigned,
        reachable_pending=reachable_total - reachable_assigned,
        accepted_runs=int(run_counts[0] or 0),
        unresolved_runs=int(run_counts[1] or 0),
        latest_unresolved=int(latest_unresolved or 0),
        reused_runs=int(run_counts[2] or 0),
        fallback_runs=int(run_counts[3] or 0),
        recorded_cost_usd=Decimal(run_counts[5] or 0),
        unknown_cost_runs=int(run_counts[4] or 0),
    )


__all__ = ["controlled_taxonomy_status", "current_task", "reachable_task"]
