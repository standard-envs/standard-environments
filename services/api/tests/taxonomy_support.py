"""What a publish writes for a task's taxonomy, for tests that start from labels."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import TaskTaxonomyAssignment, TaskTaxonomyClassificationRun
from ge_core.task_taxonomy import TAXONOMY_CLASSIFIER_VERSION, TAXONOMY_REGISTRY


async def label_task(
    session: AsyncSession,
    task: Any,
    *,
    classifier_version: str | None = None,
    fallback_reason: str | None = None,
    primary_confidence: float = 1.0,
    secondary_confidence: float = 0.94,
    taxonomy_version: str | None = None,
) -> Any:
    """Give `task` the accepted run, assignments and scalars a publish writes for it;
    returns the run."""
    run = TaskTaxonomyClassificationRun(
        task_id=task.task_id,
        evidence_digest="sha256:" + "3" * 64,
        taxonomy_version=taxonomy_version or TAXONOMY_REGISTRY.version,
        classifier_version=classifier_version or TAXONOMY_CLASSIFIER_VERSION,
        provider="openrouter",
        requested_model="typesafe/jev-1.13",
        resolved_model="typesafe/jev-1.13",
        status="accepted",
        fallback_reason=fallback_reason,
        decision='{"harbor_name":"parent"}',
        cost_usd=Decimal("0.0002"),
        report_digest="sha256:" + "4" * 64,
    )
    session.add(run)
    await session.flush()
    for axis, key, confidence, primary in (
        ("domain", "finance_accounting", primary_confidence, True),
        ("capability", "data_analysis_modeling", 0.98, True),
        ("capability", "analysis_reasoning", secondary_confidence, False),
    ):
        session.add(
            TaskTaxonomyAssignment(
                task_id=task.task_id,
                taxonomy_version=run.taxonomy_version,
                axis=axis,
                term_key=key,
                classification_id=run.classification_id,
                confidence=confidence,
                is_primary=primary,
            )
        )
    task.domain = "Finance & Accounting"
    task.category = "Data Analysis & Modeling"
    await session.flush()
    return run


async def task_labels(session: AsyncSession, task_id: Any) -> set[tuple]:
    """The `(axis, term_key, confidence, is_primary)` rows a task holds."""
    rows = await session.execute(
        sa.select(
            TaskTaxonomyAssignment.axis,
            TaskTaxonomyAssignment.term_key,
            TaskTaxonomyAssignment.confidence,
            TaskTaxonomyAssignment.is_primary,
        ).where(TaskTaxonomyAssignment.task_id == task_id)
    )
    return {tuple(row) for row in rows}
