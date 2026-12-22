"""Persist controlled-taxonomy labels: one validated report inside publication, or a
copy onto a task derived from a labelled one."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    CustomBenchmark,
    CustomBenchmarkTask,
    Task,
    TaskTaxonomyAssignment,
    TaskTaxonomyClassificationRun,
)
from ge_api.services.custom_benchmarks import refresh_listings
from ge_core.task_taxonomy import (
    TAXONOMY_REGISTRY,
    FallbackReason,
    TaxonomyAssignment,
    TaxonomyAxis,
    assignments_are_valid,
)
from ge_core.taxonomy_report import TaxonomyReportInvalid, taxonomy_report_from_document

logger = logging.getLogger(__name__)

_REQUIRED_PRIMARIES = {
    policy.axis for policy in TAXONOMY_REGISTRY.policies if policy.requires_primary
}


class ControlledTaxonomyReportInvalid(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class _Labels:
    """One task's validated assignments and the primary label of each axis."""

    assignments: tuple[TaxonomyAssignment, ...]
    primary_labels: Mapping[TaxonomyAxis, str]


@dataclass(frozen=True, slots=True)
class InheritableLabels:
    """The accepted run a task's labels came from, and those labels."""

    source: TaskTaxonomyClassificationRun
    labels: _Labels


def _validated_labels(
    assignments: Sequence[object], *, fallback_reason: object
) -> _Labels:
    """Check one task's assignments against the registry and its confidence bars."""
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
    if set(primary_labels) != _REQUIRED_PRIMARIES or not assignments_are_valid(
        tuple(materialized),
        allow_low_confidence_primary=(
            fallback_reason == FallbackReason.LOW_CONFIDENCE_BEST_GUESS.value
        ),
    ):
        raise ControlledTaxonomyReportInvalid
    return _Labels(tuple(materialized), primary_labels)


async def _reload(session: AsyncSession, task_ids: list[UUID]) -> None:
    """Reload flushed task rows into their objects, so a label write compares against
    the stored labels and not ones read before its writer's lock."""
    await session.execute(
        sa.select(Task)
        .where(Task.task_id == sa.any_(sa.literal(task_ids, ARRAY(sa.Uuid))))
        .execution_options(populate_existing=True)
    )


def _write_labels(
    session: AsyncSession,
    task: Task,
    classification: TaskTaxonomyClassificationRun,
    labels: _Labels,
) -> bool:
    """Add a task's assignments under one run and set the scalars task tables render;
    True when those scalars changed."""
    for assignment in labels.assignments:
        session.add(
            TaskTaxonomyAssignment(
                task_id=task.task_id,
                taxonomy_version=classification.taxonomy_version,
                axis=assignment.axis.value,
                term_key=assignment.key,
                classification_id=classification.classification_id,
                confidence=assignment.confidence,
                is_primary=assignment.primary,
            )
        )
    shown = (
        labels.primary_labels[TaxonomyAxis.DOMAIN],
        labels.primary_labels[TaxonomyAxis.CAPABILITY],
    )
    moved = (task.domain, task.category) != shown
    task.domain, task.category = shown
    return moved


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


async def mark_taxonomy_boards(
    session: AsyncSession, families: Iterable[tuple[str, str]]
) -> None:
    """Mark every app Analyze board holding *families* after task-write locks,
    locking owners sorted once through `project_then_mark`."""
    changed = set(families)
    if not changed:
        return
    from ge_api.services.analyze_rebuild import request_rebuilds
    from ge_api.services.analyze_stats import (
        family_owners,
        lock_family_owners,
        mark_family_boards,
        with_returned_parents,
    )
    from ge_api.services.score_projection import project_then_mark

    owners = {
        owner
        for _, owner in await family_owners(
            session, await with_returned_parents(session, changed)
        )
    }

    async def _mark() -> None:
        """Lock all holding owners sorted before writing any board mark."""
        await lock_family_owners(session, changed)
        if marked := await mark_family_boards(session, changed):
            request_rebuilds(session, marked, cause="taxonomy")

    await project_then_mark(session, _mark, owners=owners)


async def persist_controlled_taxonomy(
    session: AsyncSession,
    *,
    tasks: Sequence[tuple[str, Task]],
    report: Mapping[str, object],
    report_digest: str,
    cost_usd_by_task: Mapping[UUID, Decimal | None] | None = None,
    reuse_existing_runs: bool = True,
    rollout_operation_id: UUID | None = None,
    mark_boards: bool = True,
    changed_families: set[tuple[str, str]] | None = None,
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
    new_runs: list[dict[str, object]] = []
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
        # Review finding shown invalid: no caller passes a task twice.
        # Manifest validation refuses a repeated `harbor_name`, and the taxonomy
        # backfill sends each repeat in its own call, so `new_runs` needs no dedupe.
        if task.task_id not in classifications:
            new_runs.append(
                {
                    "task_id": task.task_id,
                    "evidence_digest": strings["evidence_digest"],
                    "taxonomy_version": taxonomy_version,
                    "classifier_version": classifier_version,
                    "provider": strings["provider"],
                    "requested_model": strings["requested_model"],
                    "resolved_model": strings["resolved_model"],
                    "status": "accepted",
                    "fallback_reason": document.get("fallback_reason"),
                    "decision": json.dumps(
                        document, separators=(",", ":"), sort_keys=True
                    ),
                    "cost_usd": (
                        None
                        if cost_usd_by_task is None
                        else cost_usd_by_task.get(task.task_id)
                    ),
                    "report_digest": report_digest,
                    "rollout_operation_id": rollout_operation_id,
                }
            )
    await session.flush()
    if new_runs:
        # A `clock_timestamp()` in each row's values makes SQLAlchemy send one INSERT a
        # row; set once on the statement, it renders into every row of one INSERT.
        inserted = await session.scalars(
            sa.insert(TaskTaxonomyClassificationRun)
            .values(created_at=sa.func.clock_timestamp())
            .returning(TaskTaxonomyClassificationRun, sort_by_parameter_order=True)
            # A bulk insert drops None keys, so each change in which columns are NULL
            # would start a new INSERT; sent as NULL, every row has the same columns.
            .execution_options(render_nulls=True),
            new_runs,
        )
        classifications.update((run.task_id, run) for run in inserted)
    deleted = await session.execute(
        sa.delete(TaskTaxonomyAssignment)
        .where(
            TaskTaxonomyAssignment.task_id == any_task_id,
            TaskTaxonomyAssignment.taxonomy_version == taxonomy_version,
        )
        .returning(
            TaskTaxonomyAssignment.task_id,
            TaskTaxonomyAssignment.axis,
            TaskTaxonomyAssignment.term_key,
            TaskTaxonomyAssignment.is_primary,
        )
    )
    prior_assignments: dict[UUID, set[tuple[str, str, bool]]] = {}
    for task_id, axis, term_key, is_primary in deleted.all():
        prior_assignments.setdefault(task_id, set()).add((axis, term_key, is_primary))
    await _reload(session, [task.task_id for _, task in tasks])
    relabeled: list[UUID] = []
    families: set[tuple[str, str]] = set()
    for harbor_name, task in tasks:
        document = documents[harbor_name]
        assignments = document["assignments"]
        assert isinstance(assignments, list)
        validated_labels = _validated_labels(
            assignments, fallback_reason=document.get("fallback_reason")
        )
        new_assignments = {
            (item.axis.value, item.key, item.primary)
            for item in validated_labels.assignments
        }
        moved = _write_labels(
            session,
            task,
            classifications[task.task_id],
            validated_labels,
        )
        if moved or prior_assignments.get(task.task_id, set()) != new_assignments:
            relabeled.append(task.task_id)
            org = getattr(task, "org", None)
            name = getattr(task, "name", None)
            if org is not None and name is not None:
                families.add((org, name))
    await session.flush()
    if relabeled:
        # A listed benchmark's task list copies these labels, and no score moves.
        members = sa.select(CustomBenchmarkTask.benchmark_id).where(
            CustomBenchmarkTask.task_id
            == sa.any_(sa.literal(relabeled, ARRAY(sa.Uuid)))
        )
        await refresh_listings(session, CustomBenchmark.benchmark_id.in_(members))
    if changed_families is not None:
        changed_families.update(families)
    if mark_boards and families:
        await mark_taxonomy_boards(session, families)
    return {
        task_id: classification.classification_id
        for task_id, classification in classifications.items()
    }


async def inheritable_labels(
    session: AsyncSession, source_task_id: UUID
) -> InheritableLabels | None:
    """A task's labels in force, read through its assignments since its newest run may
    be a failed correction; None when it has none that still validate."""
    rows = (
        await session.execute(
            sa.select(TaskTaxonomyAssignment, TaskTaxonomyClassificationRun)
            .join(
                TaskTaxonomyClassificationRun,
                TaskTaxonomyClassificationRun.classification_id
                == TaskTaxonomyAssignment.classification_id,
            )
            .where(
                TaskTaxonomyAssignment.task_id == source_task_id,
                TaskTaxonomyAssignment.taxonomy_version == TAXONOMY_REGISTRY.version,
            )
        )
    ).all()
    if not rows:
        return None
    source = rows[0][1]
    try:
        labels = _validated_labels(
            [
                {
                    "axis": assignment.axis,
                    "key": assignment.term_key,
                    "confidence": assignment.confidence,
                    "primary": assignment.is_primary,
                }
                for assignment, _ in rows
            ],
            fallback_reason=source.fallback_reason,
        )
    except ControlledTaxonomyReportInvalid:
        logger.warning("task %s holds invalid taxonomy labels", source_task_id)
        return None
    return InheritableLabels(source, labels)


async def inherit_task_taxonomy(
    session: AsyncSession, source_task_id: UUID, task: Task
) -> bool:
    """Copy a task's labels onto one derived from it, as a free run of its own keeping
    the source's evidence and classifier; False leaves `task` as it was."""
    inheritable = await inheritable_labels(session, source_task_id)
    if inheritable is None:
        return False
    source = inheritable.source
    classification = TaskTaxonomyClassificationRun(
        task_id=task.task_id,
        evidence_digest=source.evidence_digest,
        taxonomy_version=source.taxonomy_version,
        classifier_version=source.classifier_version,
        provider=source.provider,
        requested_model=source.requested_model,
        resolved_model=source.resolved_model,
        status="accepted",
        fallback_reason=source.fallback_reason,
        decision=source.decision,
        cost_usd=Decimal(0),
        report_digest=source.report_digest,
        created_at=sa.func.clock_timestamp(),
    )
    session.add(classification)
    await session.flush()
    await _reload(session, [task.task_id])
    _write_labels(session, task, classification, inheritable.labels)
    await session.flush()
    return True


__all__ = [
    "ControlledTaxonomyReportInvalid",
    "InheritableLabels",
    "inherit_task_taxonomy",
    "inheritable_labels",
    "mark_taxonomy_boards",
    "persist_controlled_taxonomy",
    "require_controlled_taxonomy_evidence",
]
