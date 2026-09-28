"""Persist one validated controlled-taxonomy report inside publication."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from decimal import Decimal
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    Task,
    TaskTaxonomyAssignment,
    TaskTaxonomyClassificationRun,
)
from ge_core.task_taxonomy import (
    TAXONOMY_REGISTRY,
    FallbackReason,
    TaxonomyAssignment,
    TaxonomyAxis,
    assignments_are_valid,
)
from ge_core.taxonomy_report import TaxonomyReportInvalid, taxonomy_report_from_document


class ControlledTaxonomyReportInvalid(ValueError):
    pass


def _task_documents(report: Mapping[str, object]) -> dict[str, Mapping[str, object]]:
    tasks = report.get("tasks")
    if not isinstance(tasks, list):
        raise ControlledTaxonomyReportInvalid
    result: dict[str, Mapping[str, object]] = {}
    for task in tasks:
        if not isinstance(task, Mapping):
            raise ControlledTaxonomyReportInvalid
        name = task.get("harbor_name")
        if not isinstance(name, str) or not name or name in result:
            raise ControlledTaxonomyReportInvalid
        result[name] = task
    return result


def require_controlled_taxonomy_evidence(
    report: Mapping[str, object],
    expected: Mapping[str, tuple[str, str]],
) -> None:
    """Require an exact task-identity and evidence-digest match."""
    try:
        validated = taxonomy_report_from_document(report)
    except TaxonomyReportInvalid as exc:
        raise ControlledTaxonomyReportInvalid from exc
    documents = _task_documents(validated.document)
    if set(documents) != set(expected):
        raise ControlledTaxonomyReportInvalid
    for harbor_name, (source_task_id, evidence_digest) in expected.items():
        document = documents[harbor_name]
        if (
            document.get("source_task_id") != source_task_id
            or document.get("evidence_digest") != evidence_digest
        ):
            raise ControlledTaxonomyReportInvalid


async def persist_controlled_taxonomy(
    session: AsyncSession,
    *,
    tasks: Sequence[tuple[str, Task]],
    report: Mapping[str, object],
    report_digest: str,
    cost_usd_by_task: Mapping[UUID, Decimal | None] | None = None,
    reuse_existing_runs: bool = True,
    rollout_operation_id: UUID | None = None,
) -> dict[UUID, UUID]:
    try:
        validated = taxonomy_report_from_document(report)
    except TaxonomyReportInvalid as exc:
        raise ControlledTaxonomyReportInvalid from exc
    report = validated.document
    taxonomy_version = validated.taxonomy_version
    classifier_version = validated.classifier_version
    documents = _task_documents(report)
    if set(documents) != {name for name, _ in tasks}:
        raise ControlledTaxonomyReportInvalid
    # One array bind, not an expanding IN: asyncpg refuses over 32,767 arguments.
    any_task_id = sa.any_(
        sa.literal([task.task_id for _, task in tasks], ARRAY(sa.Uuid))
    )
    classifications = (
        {
            row.task_id: row
            for row in (
                await session.scalars(
                    sa.select(TaskTaxonomyClassificationRun).where(
                        TaskTaxonomyClassificationRun.task_id == any_task_id,
                        (
                            TaskTaxonomyClassificationRun.rollout_operation_id
                            == rollout_operation_id
                            if rollout_operation_id is not None
                            else TaskTaxonomyClassificationRun.report_digest
                            == report_digest
                        ),
                    )
                )
            ).all()
        }
        if reuse_existing_runs or rollout_operation_id is not None
        else {}
    )
    for harbor_name, task in tasks:
        document = documents[harbor_name]
        assignments = document.get("assignments")
        strings = {
            key: document.get(key)
            for key in (
                "evidence_digest",
                "provider",
                "requested_model",
                "resolved_model",
            )
        }
        if not isinstance(assignments, list) or not all(
            isinstance(value, str) and value for value in strings.values()
        ):
            raise ControlledTaxonomyReportInvalid
        classification = classifications.get(task.task_id)
        if classification is None:
            classification = TaskTaxonomyClassificationRun(
                task_id=task.task_id,
                evidence_digest=strings["evidence_digest"],
                taxonomy_version=taxonomy_version,
                classifier_version=classifier_version,
                provider=strings["provider"],
                requested_model=strings["requested_model"],
                resolved_model=strings["resolved_model"],
                status="accepted",
                fallback_reason=document.get("fallback_reason"),
                decision=json.dumps(document, separators=(",", ":"), sort_keys=True),
                cost_usd=(
                    None
                    if cost_usd_by_task is None
                    else cost_usd_by_task.get(task.task_id)
                ),
                report_digest=report_digest,
                rollout_operation_id=rollout_operation_id,
                created_at=sa.func.clock_timestamp(),
            )
            session.add(classification)
            classifications[task.task_id] = classification
    await session.flush()
    await session.execute(
        sa.delete(TaskTaxonomyAssignment).where(
            TaskTaxonomyAssignment.task_id == any_task_id,
            TaskTaxonomyAssignment.taxonomy_version == taxonomy_version,
        )
    )
    required_primaries = {
        policy.axis for policy in TAXONOMY_REGISTRY.policies if policy.requires_primary
    }
    for harbor_name, task in tasks:
        document = documents[harbor_name]
        assignments = document["assignments"]
        assert isinstance(assignments, list)
        classification = classifications[task.task_id]
        primary_labels: dict[TaxonomyAxis, str] = {}
        materialized: list[TaxonomyAssignment] = []
        seen: set[tuple[TaxonomyAxis, str]] = set()
        for assignment in assignments:
            if not isinstance(assignment, Mapping):
                raise ControlledTaxonomyReportInvalid
            raw_axis = assignment.get("axis")
            if not isinstance(raw_axis, str):
                raise ControlledTaxonomyReportInvalid
            try:
                axis = TaxonomyAxis(raw_axis)
            except (TypeError, ValueError) as exc:
                raise ControlledTaxonomyReportInvalid from exc
            key = assignment.get("key")
            confidence = assignment.get("confidence")
            primary = assignment.get("primary")
            term = TAXONOMY_REGISTRY.term(axis, key) if isinstance(key, str) else None
            if (
                term is None
                or isinstance(confidence, bool)
                or not isinstance(confidence, (int, float))
                or not 0 <= confidence <= 1
                or not isinstance(primary, bool)
                or (axis, term.key) in seen
                or (primary and axis in primary_labels)
            ):
                raise ControlledTaxonomyReportInvalid
            seen.add((axis, term.key))
            if primary:
                primary_labels[axis] = term.label
            materialized.append(
                TaxonomyAssignment(axis, term.key, float(confidence), primary)
            )
            session.add(
                TaskTaxonomyAssignment(
                    task_id=task.task_id,
                    taxonomy_version=taxonomy_version,
                    axis=axis.value,
                    term_key=term.key,
                    classification_id=classification.classification_id,
                    confidence=float(confidence),
                    is_primary=primary,
                )
            )
        if set(primary_labels) != required_primaries or not assignments_are_valid(
            tuple(materialized),
            allow_low_confidence_primary=(
                document.get("fallback_reason")
                == FallbackReason.LOW_CONFIDENCE_BEST_GUESS.value
            ),
        ):
            raise ControlledTaxonomyReportInvalid
        task.domain = primary_labels[TaxonomyAxis.DOMAIN]
        task.category = primary_labels[TaxonomyAxis.CAPABILITY]
    await session.flush()
    return {
        task_id: classification.classification_id
        for task_id, classification in classifications.items()
    }


__all__ = [
    "ControlledTaxonomyReportInvalid",
    "persist_controlled_taxonomy",
    "require_controlled_taxonomy_evidence",
]
