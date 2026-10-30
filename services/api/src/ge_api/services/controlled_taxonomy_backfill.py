"""Resumable controlled-taxonomy backfill for published benchmark tasks."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    Task,
    TaskTaxonomyAssignment,
    TaskTaxonomyClassificationRun,
)
from ge_api.services.application_taxonomy_budget import TaxonomyBudgetExhausted
from ge_api.services.bundles import lock_task_identity
from ge_api.services.controlled_taxonomy import (
    inherit_task_taxonomy,
    inheritable_labels,
    persist_controlled_taxonomy,
)
from ge_api.services.controlled_taxonomy_reports import (
    ControlledBackfillAssignmentReport,
    ControlledBackfillReport,
    ControlledBackfillTaskReport,
    ControlledTaxonomyStatus,
    replay_decision_from_report,
)
from ge_api.services.controlled_taxonomy_status import (
    assigned_task,
    controlled_taxonomy_status,
)
from ge_api.services.controlled_taxonomy_status import (
    current_task as _current_task,
)
from ge_api.services.controlled_taxonomy_status import (
    reachable_task as _reachable_task,
)
from ge_api.services.dataset_filters import current_publication_ids
from ge_core.bundle import TAXONOMY_FILES, bundle_view
from ge_core.layer_manifest import digest_bytes
from ge_core.models.task import TaskProvenance
from ge_core.ports.storage import ObjectStorage
from ge_core.ports.taxonomy_classifier import TaxonomyClassifier
from ge_core.task_taxonomy import (
    OPENROUTER_FALLBACK_MODEL,
    OPENROUTER_JEV_MODEL,
    OPENROUTER_TAXONOMY_PROVIDER,
    TAXONOMY_CLASSIFIER_VERSION,
    TAXONOMY_REGISTRY,
    TAXONOMY_REPORT_FORMAT,
    ClassificationError,
    ClassificationResolution,
    ClassifierUsage,
    FallbackReason,
    TaxonomyAssignment,
    TaxonomyAxis,
    TaxonomyEvidence,
    best_guess_classification,
    resolve_classification,
)
from ge_core.taxonomy_evidence import (
    TaxonomyEvidenceError,
    taxonomy_evidence_digest,
    taxonomy_evidence_from_bundle,
)


class ControlledBackfillRetryableError(RuntimeError):
    """A provider-wide failure that should abort and retry the whole batch."""

    def __init__(
        self,
        message: str,
        *,
        tasks: tuple[ControlledBackfillTaskReport, ...] = (),
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(message)
        self.tasks = tasks
        self.retry_after_seconds = retry_after_seconds
        self.cost_usd = sum((task.cost_usd for task in tasks), start=Decimal(0))
        self.cost_complete = all(task.cost_complete for task in tasks)


class ControlledBackfillInvalidSelection(ValueError):
    """Raised for an invalid controlled taxonomy task selection."""


@dataclass(frozen=True, slots=True)
class _Candidate:
    task: Task
    membership: CanonicalDatasetTask
    dataset_name: str
    evidence: TaxonomyEvidence | None
    evidence_digest: str


@dataclass(frozen=True, slots=True)
class _ResolvedDecision:
    resolution: ClassificationResolution
    fallback_reason: FallbackReason | None
    resolved_model: str
    usages: tuple[ClassifierUsage, ...] = ()
    model_calls: int = 0
    cost_complete: bool = True

    @property
    def cost_usd(self) -> Decimal:
        return sum(
            (usage.cost_usd for usage in self.usages if usage.cost_usd is not None),
            start=Decimal(0),
        )

    @property
    def input_tokens(self) -> int:
        return sum(usage.input_tokens or 0 for usage in self.usages)

    @property
    def output_tokens(self) -> int:
        return sum(usage.output_tokens or 0 for usage in self.usages)

    @property
    def request_ids(self) -> tuple[str, ...]:
        return tuple(
            usage.request_id for usage in self.usages if usage.request_id is not None
        )


def _usage(response) -> tuple[ClassifierUsage, ...]:
    """Return usage produced by this call, excluding replayed responses."""
    return () if response.replayed or response.usage is None else (response.usage,)


def _model_calls(*responses) -> int:
    """Count provider responses that were newly produced for this decision."""
    return sum(not response.replayed for response in responses)


def _resolved_model(response, default: str) -> str:
    """Keep the subscription route that actually answered the request."""
    if response.resolved_model is not None:
        return response.resolved_model
    if response.usage is not None and response.usage.model is not None:
        return response.usage.model
    return default


def _missing_completed_cost(response) -> bool:
    return response.error in {
        None,
        ClassificationError.PERMANENT,
        ClassificationError.SCHEMA,
        ClassificationError.TRANSPORT,
    } and (response.usage is None or response.usage.cost_usd is None)


def _task_report(
    candidate: _Candidate,
    decision: _ResolvedDecision,
    *,
    reused: bool,
    status: str | None = None,
) -> ControlledBackfillTaskReport:
    """Report the task decision with only newly incurred model usage."""
    resolution = decision.resolution
    fallback_reason = decision.fallback_reason
    report_reused = reused or (
        not resolution.requires_fallback and decision.model_calls == 0
    )
    return ControlledBackfillTaskReport(
        task_id=str(candidate.task.task_id),
        evidence_digest=candidate.evidence_digest,
        status=(
            status
            if status is not None
            else ("unresolved" if resolution.requires_fallback else "accepted")
        ),
        resolved_model=decision.resolved_model,
        fallback_reason=(
            resolution.fallback_reason.value
            if resolution.requires_fallback and resolution.fallback_reason is not None
            else (None if fallback_reason is None else fallback_reason.value)
        ),
        reused=report_reused,
        model_calls=0 if report_reused else decision.model_calls,
        input_tokens=0 if report_reused else decision.input_tokens,
        output_tokens=0 if report_reused else decision.output_tokens,
        cost_usd=Decimal(0) if report_reused else decision.cost_usd,
        cost_complete=True if report_reused else decision.cost_complete,
        request_ids=() if report_reused else decision.request_ids,
        assignments=tuple(
            ControlledBackfillAssignmentReport(
                assignment.axis.value,
                assignment.key,
                assignment.confidence,
                assignment.primary,
            )
            for assignment in resolution.assignments
        ),
    )


def _digest(value: object) -> str:
    raw = json.dumps(value, separators=(",", ":"), sort_keys=True).encode()
    return digest_bytes(raw)


async def _evidence(
    task: Task,
    membership: CanonicalDatasetTask,
    dataset_name: str,
    *,
    storage: ObjectStorage,
) -> TaxonomyEvidence:
    if task.archive_digest is None:
        raise TaxonomyEvidenceError("taxonomy_evidence_unavailable")
    source_labels = [("dataset_name", dataset_name)]
    source_labels.extend(("legacy_tag", tag) for tag in task.tags)
    async with AsyncExitStack() as stack:
        try:
            bundle = await stack.enter_async_context(
                bundle_view(storage, task.archive_digest, TAXONOMY_FILES)
            )
        except (EOFError, FileNotFoundError, KeyError, ValueError) as exc:
            raise TaxonomyEvidenceError("taxonomy_evidence_unavailable") from exc
        return await asyncio.to_thread(
            taxonomy_evidence_from_bundle,
            bundle,
            task_id=str(task.task_id),
            benchmark_id=dataset_name,
            title=task.title,
            summary=task.summary or "",
            source_labels=tuple(source_labels),
            declared_tools=tuple(membership.app_identities),
            runtime_shape=(
                ("environment_type", membership.environment_type),
                ("verifier_environment_mode", membership.verifier_environment_mode),
                ("step_count", str(membership.step_count)),
                ("dimensions", ",".join(membership.dimensions)),
            ),
        )


def _cached_resolution(
    decision: object,
) -> tuple[ClassificationResolution, FallbackReason | None, str] | None:
    if not isinstance(decision, dict) or not isinstance(
        decision.get("assignments"), list
    ):
        return None
    assignments: list[TaxonomyAssignment] = []
    for raw in decision["assignments"]:
        if not isinstance(raw, dict):
            return None
        raw_axis = raw.get("axis")
        if not isinstance(raw_axis, str):
            return None
        try:
            axis = TaxonomyAxis(raw_axis)
        except (TypeError, ValueError):
            return None
        key = raw.get("key")
        confidence = raw.get("confidence")
        primary = raw.get("primary")
        if (
            not isinstance(key, str)
            or TAXONOMY_REGISTRY.term(axis, key) is None
            or isinstance(confidence, bool)
            or not isinstance(confidence, (int, float))
            or not isinstance(primary, bool)
        ):
            return None
        assignments.append(TaxonomyAssignment(axis, key, float(confidence), primary))
    try:
        reason = (
            None
            if decision.get("fallback_reason") is None
            else FallbackReason(decision["fallback_reason"])
        )
    except (TypeError, ValueError):
        return None
    model = decision.get("resolved_model")
    if not isinstance(model, str) or not model:
        return None
    return ClassificationResolution(tuple(assignments)), reason, model


async def controlled_taxonomy_candidate_task_ids(
    session: AsyncSession,
    *,
    limit: int | None,
    scope: str,
    sample_seed: int | None = None,
) -> tuple[UUID, ...]:
    """Return the ordered candidate task IDs to freeze in the rollout journal."""
    if (limit is not None and limit < 1) or scope not in {
        "all",
        "current",
        "historical",
    }:
        raise ControlledBackfillInvalidSelection(
            "candidate limit must be positive and scope must be all, current, "
            "or historical"
        )
    if sample_seed is not None and scope != "current":
        raise ControlledBackfillInvalidSelection(
            "seeded sampling is limited to current selections"
        )
    last_unresolved = (
        sa.select(
            TaskTaxonomyClassificationRun.task_id,
            sa.func.max(TaskTaxonomyClassificationRun.created_at).label("attempted_at"),
        )
        .where(
            TaskTaxonomyClassificationRun.taxonomy_version == TAXONOMY_REGISTRY.version,
            TaskTaxonomyClassificationRun.classifier_version
            == TAXONOMY_CLASSIFIER_VERSION,
            TaskTaxonomyClassificationRun.status == "unresolved",
        )
        .group_by(TaskTaxonomyClassificationRun.task_id)
        .subquery()
    )
    reachable = _reachable_task()
    current = _current_task()
    unassigned = ~sa.exists().where(
        TaskTaxonomyAssignment.task_id == Task.task_id,
        TaskTaxonomyAssignment.taxonomy_version == TAXONOMY_REGISTRY.version,
    )
    seeded_order = sa.func.md5(
        sa.cast(Task.task_id, sa.String) + sa.literal(f":{sample_seed}")
    )
    sample_priority = None
    if sample_seed is not None:
        ranked_memberships = (
            sa.select(
                CanonicalDatasetTask.task_id,
                sa.func.row_number()
                .over(
                    partition_by=CanonicalDatasetTask.dataset_id,
                    order_by=seeded_order,
                )
                .label("benchmark_position"),
            )
            .join(Task, Task.task_id == CanonicalDatasetTask.task_id)
            .where(
                CanonicalDatasetTask.dataset_id.in_(current_publication_ids()),
                Task.provenance == TaskProvenance.BENCHMARK_REFERENCE,
                reachable,
                unassigned,
            )
            .subquery()
        )
        sample_priority = (
            sa.select(
                ranked_memberships.c.task_id,
                sa.func.min(ranked_memberships.c.benchmark_position).label(
                    "benchmark_position"
                ),
            )
            .group_by(ranked_memberships.c.task_id)
            .subquery()
        )
    query = (
        sa.select(Task.task_id)
        .outerjoin(last_unresolved, last_unresolved.c.task_id == Task.task_id)
        .where(
            Task.provenance == TaskProvenance.BENCHMARK_REFERENCE,
            reachable,
            unassigned,
            (
                current
                if scope == "current"
                else ~current
                if scope == "historical"
                else sa.true()
            ),
        )
    )
    order: list[Any] = [
        sa.desc(current),
        last_unresolved.c.attempted_at.asc().nulls_first(),
        Task.task_id,
    ]
    if sample_priority is not None:
        query = query.outerjoin(
            sample_priority,
            sample_priority.c.task_id == Task.task_id,
        )
        order[0:0] = [
            sample_priority.c.benchmark_position.asc().nulls_last(),
            seeded_order,
        ]
    return tuple(await session.scalars(query.order_by(*order).limit(limit)))


async def backfill_controlled_taxonomy(
    session: AsyncSession,
    *,
    storage: ObjectStorage,
    bundle_root: Path,
    primary: TaxonomyClassifier,
    fallback: TaxonomyClassifier | None,
    apply: bool,
    limit: int = 100,
    concurrency: int = 4,
    task_ids: tuple[UUID, ...] | None = None,
    candidate_task_ids: tuple[UUID, ...] | None = None,
    exclude_task_ids: tuple[UUID, ...] = (),
    scope: str = "all",
    sample_seed: int | None = None,
    max_cost_usd: Decimal | None = None,
    include_remaining: bool = True,
    before_model_calls: Callable[[tuple[str, ...]], Awaitable[None]] | None = None,
    resume_tasks: tuple[ControlledBackfillTaskReport, ...] = (),
    rollout_operation_id: UUID | None = None,
) -> ControlledBackfillReport:
    """Honor requested concurrency and stop new work at the recorded cost threshold."""
    if limit < 1 or concurrency < 1:
        raise ControlledBackfillInvalidSelection(
            "limit and concurrency must be positive"
        )
    if task_ids is not None and (
        not task_ids or len(set(task_ids)) != len(task_ids) or len(task_ids) > limit
    ):
        raise ControlledBackfillInvalidSelection(
            "correction task IDs must be unique and fit within the limit"
        )
    if candidate_task_ids is not None and (
        task_ids is not None
        or not candidate_task_ids
        or len(set(candidate_task_ids)) != len(candidate_task_ids)
        or len(candidate_task_ids) > limit
    ):
        raise ControlledBackfillInvalidSelection(
            "candidate task IDs must be unique and fit within the limit"
        )
    if (task_ids is not None or candidate_task_ids is not None) and exclude_task_ids:
        raise ControlledBackfillInvalidSelection(
            "explicit task IDs cannot be combined with exclusions"
        )
    resume_by_id = {UUID(report.task_id): report for report in resume_tasks}
    if len(resume_by_id) != len(resume_tasks) or len(resume_tasks) > limit:
        raise ControlledBackfillInvalidSelection(
            "resumed task reports must be unique and fit within the limit"
        )
    explicit_task_ids = task_ids or candidate_task_ids
    if explicit_task_ids is not None and not set(resume_by_id).issubset(
        explicit_task_ids
    ):
        raise ControlledBackfillInvalidSelection(
            "resumed task IDs must belong to the selected tasks"
        )
    if scope not in {"all", "current", "historical"}:
        raise ControlledBackfillInvalidSelection(
            "scope must be all, current, or historical"
        )
    if task_ids is not None and scope != "all":
        raise ControlledBackfillInvalidSelection(
            "correction task IDs cannot be combined with a scope"
        )
    if sample_seed is not None and (task_ids is not None or scope != "current"):
        raise ControlledBackfillInvalidSelection(
            "seeded sampling is limited to current broad selections"
        )
    if max_cost_usd is not None and (not max_cost_usd.is_finite() or max_cost_usd <= 0):
        raise ControlledBackfillInvalidSelection(
            "max_cost_usd must be finite and positive"
        )
    last_unresolved = (
        sa.select(
            TaskTaxonomyClassificationRun.task_id,
            sa.func.max(TaskTaxonomyClassificationRun.created_at).label("attempted_at"),
        )
        .where(
            TaskTaxonomyClassificationRun.taxonomy_version == TAXONOMY_REGISTRY.version,
            TaskTaxonomyClassificationRun.classifier_version
            == TAXONOMY_CLASSIFIER_VERSION,
            TaskTaxonomyClassificationRun.status == "unresolved",
        )
        .group_by(TaskTaxonomyClassificationRun.task_id)
        .subquery()
    )
    reachable = _reachable_task()
    current = _current_task()
    excluded_task = (
        Task.task_id
        != sa.all_(
            sa.bindparam(
                "controlled_taxonomy_excluded_task_ids",
                value=list(exclude_task_ids),
                type_=postgresql.ARRAY(sa.Uuid()),
            )
        )
        if exclude_task_ids
        else sa.true()
    )
    unassigned_filter = sa.and_(
        ~sa.exists().where(
            TaskTaxonomyAssignment.task_id == Task.task_id,
            TaskTaxonomyAssignment.taxonomy_version == TAXONOMY_REGISTRY.version,
        ),
        excluded_task,
    )
    candidate_filter = (
        Task.task_id.in_(task_ids)
        if task_ids is not None
        else sa.and_(Task.task_id.in_(candidate_task_ids), unassigned_filter)
        if candidate_task_ids is not None
        else sa.or_(Task.task_id.in_(tuple(resume_by_id)), unassigned_filter)
        if resume_by_id
        else unassigned_filter
    )
    resume_priority = sa.case(
        (Task.task_id.in_(tuple(resume_by_id)), 0),
        else_=1,
    )
    sample_priority = None
    seeded_order = sa.func.md5(
        sa.cast(Task.task_id, sa.String) + sa.literal(f":{sample_seed}")
    )
    if sample_seed is not None:
        ranked_sample_memberships = (
            sa.select(
                CanonicalDatasetTask.task_id,
                sa.func.row_number()
                .over(
                    partition_by=CanonicalDatasetTask.dataset_id,
                    order_by=seeded_order,
                )
                .label("benchmark_position"),
            )
            .join(Task, Task.task_id == CanonicalDatasetTask.task_id)
            .where(
                CanonicalDatasetTask.dataset_id.in_(current_publication_ids()),
                Task.provenance == TaskProvenance.BENCHMARK_REFERENCE,
                reachable,
                candidate_filter,
            )
            .subquery()
        )
        sample_priority = (
            sa.select(
                ranked_sample_memberships.c.task_id,
                sa.func.min(ranked_sample_memberships.c.benchmark_position).label(
                    "benchmark_position"
                ),
            )
            .group_by(ranked_sample_memberships.c.task_id)
            .subquery()
        )
    sample_position = (
        sample_priority.c.benchmark_position
        if sample_priority is not None
        else sa.cast(sa.null(), sa.Integer)
    )
    sample_order = (
        seeded_order
        if sample_priority is not None
        else sa.cast(Task.task_id, sa.String)
    )
    candidate_query = (
        sa.select(
            Task.task_id,
            last_unresolved.c.attempted_at,
            current.label("is_current"),
            sample_position.label("sample_position"),
            sample_order.label("sample_order"),
        )
        .outerjoin(last_unresolved, last_unresolved.c.task_id == Task.task_id)
        .where(
            Task.provenance == TaskProvenance.BENCHMARK_REFERENCE,
            reachable,
            candidate_filter,
            (
                sa.true()
                if candidate_task_ids is not None
                else current
                if scope == "current"
                else ~current
                if scope == "historical"
                else sa.true()
            ),
        )
    )
    if sample_priority is not None:
        candidate_query = candidate_query.outerjoin(
            sample_priority,
            sample_priority.c.task_id == Task.task_id,
        )
    candidate_order = [
        resume_priority,
        sa.desc("is_current"),
        last_unresolved.c.attempted_at.asc().nulls_first(),
        Task.task_id,
    ]
    if sample_priority is not None:
        candidate_order[1:1] = [
            sample_position.asc().nulls_last(),
            sample_order,
        ]
    candidate_tasks = (
        candidate_query.order_by(*candidate_order)
        .limit(limit)
        .cte("controlled_taxonomy_candidate_tasks")
    )
    ranked_memberships = (
        sa.select(
            CanonicalDatasetTask.task_id,
            CanonicalDatasetTask.dataset_id,
            sa.func.row_number()
            .over(
                partition_by=CanonicalDatasetTask.task_id,
                order_by=(
                    CanonicalDatasetPublication.created_at.desc(),
                    CanonicalDatasetPublication.dataset_id.desc(),
                ),
            )
            .label("position"),
        )
        .join(
            candidate_tasks,
            candidate_tasks.c.task_id == CanonicalDatasetTask.task_id,
        )
        .join(
            CanonicalDatasetPublication,
            CanonicalDatasetPublication.dataset_id == CanonicalDatasetTask.dataset_id,
        )
        .subquery()
    )
    rows = (
        await session.execute(
            sa.select(Task, CanonicalDatasetTask, CanonicalDatasetPublication.name)
            .join(candidate_tasks, candidate_tasks.c.task_id == Task.task_id)
            .join(
                ranked_memberships,
                ranked_memberships.c.task_id == Task.task_id,
            )
            .join(
                CanonicalDatasetTask,
                sa.and_(
                    CanonicalDatasetTask.task_id == ranked_memberships.c.task_id,
                    CanonicalDatasetTask.dataset_id == ranked_memberships.c.dataset_id,
                ),
            )
            .join(
                CanonicalDatasetPublication,
                CanonicalDatasetPublication.dataset_id
                == CanonicalDatasetTask.dataset_id,
            )
            .where(ranked_memberships.c.position == 1)
            .order_by(
                *(
                    (
                        candidate_tasks.c.sample_position.asc().nulls_last(),
                        candidate_tasks.c.sample_order,
                    )
                    if sample_priority is not None
                    else ()
                ),
                candidate_tasks.c.is_current.desc(),
                candidate_tasks.c.attempted_at.asc().nulls_first(),
                Task.task_id,
            )
        )
    ).all()
    if task_ids is not None and {task.task_id for task, _, _ in rows} != set(task_ids):
        raise ControlledBackfillInvalidSelection(
            "correction tasks must be reachable benchmark references"
        )
    evidence_semaphore = asyncio.Semaphore(concurrency)

    async def build_candidate(task, membership, dataset_name: str) -> _Candidate:
        async with evidence_semaphore:
            try:
                evidence = await _evidence(
                    task,
                    membership,
                    dataset_name,
                    storage=storage,
                )
            except TaxonomyEvidenceError:
                evidence = None
                evidence_digest = _digest(
                    {
                        "archive_digest": task.archive_digest,
                        "reason": FallbackReason.EVIDENCE_UNAVAILABLE.value,
                        "task_digest": task.digest,
                    }
                )
            else:
                assert evidence is not None
                evidence_digest = taxonomy_evidence_digest(evidence)
            return _Candidate(
                task,
                membership,
                dataset_name,
                evidence,
                evidence_digest,
            )

    evidence_tasks = [
        asyncio.create_task(build_candidate(task, membership, dataset_name))
        for task, membership, dataset_name in rows
    ]
    try:
        candidates = list(await asyncio.gather(*evidence_tasks))
    except BaseException as exc:
        for evidence_task in evidence_tasks:
            evidence_task.cancel()
        await asyncio.gather(*evidence_tasks, return_exceptions=True)
        if isinstance(exc, (OSError, TimeoutError)) or (
            isinstance(exc, Exception) and storage.is_transient(exc)
        ):
            raise ControlledBackfillRetryableError(
                "taxonomy evidence storage is unavailable"
            ) from exc
        raise
    semaphore = asyncio.Semaphore(concurrency)
    pending: dict[
        str,
        asyncio.Task[_ResolvedDecision | None],
    ] = {}
    resolved: dict[str, _ResolvedDecision] = {}
    replayed_decisions: dict[UUID, _ResolvedDecision] = {}
    reused_digests: set[str] = set()
    replayed_task_ids: set[UUID] = set()

    for candidate in candidates:
        replay = resume_by_id.get(candidate.task.task_id)
        if replay is None:
            continue
        if replay.evidence_digest != candidate.evidence_digest:
            continue
        replayed = replay_decision_from_report(replay)
        replayed_decision = _ResolvedDecision(
            resolution=replayed.resolution,
            fallback_reason=replayed.fallback_reason,
            resolved_model=replayed.resolved_model,
            usages=replayed.usages,
            model_calls=replayed.model_calls,
            cost_complete=replayed.cost_complete,
        )
        replayed_decisions[candidate.task.task_id] = replayed_decision
        resolved.setdefault(candidate.evidence_digest, replayed_decision)
        reused_digests.add(candidate.evidence_digest)
        replayed_task_ids.add(candidate.task.task_id)

    async def classify_one(
        candidate: _Candidate,
    ) -> _ResolvedDecision:
        if candidate.evidence is None:
            return _ResolvedDecision(
                ClassificationResolution(
                    fallback_reason=FallbackReason.EVIDENCE_UNAVAILABLE
                ),
                None,
                OPENROUTER_JEV_MODEL,
            )
        primary_response = await primary.classify(candidate.evidence)
        if primary_response.credits_exhausted:
            raise ControlledBackfillRetryableError(
                "taxonomy provider credits exhausted"
            )
        if primary_response.error is ClassificationError.RATE_LIMIT:
            raise ControlledBackfillRetryableError(
                "taxonomy classifier rate limited the batch",
                retry_after_seconds=primary_response.retry_after_seconds,
            )
        if primary_response.error is ClassificationError.PERMANENT:
            return _ResolvedDecision(
                ClassificationResolution(
                    fallback_reason=FallbackReason.PROVIDER_REJECTED
                ),
                None,
                _resolved_model(primary_response, OPENROUTER_JEV_MODEL),
                _usage(primary_response),
                _model_calls(primary_response),
                not _missing_completed_cost(primary_response),
            )
        if primary_response.error is None and _missing_completed_cost(primary_response):
            return _ResolvedDecision(
                ClassificationResolution(
                    fallback_reason=FallbackReason.ACCOUNTING_ERROR
                ),
                None,
                _resolved_model(primary_response, OPENROUTER_JEV_MODEL),
                _usage(primary_response),
                _model_calls(primary_response),
                False,
            )
        first = resolve_classification(primary_response)
        if not first.requires_fallback:
            return _ResolvedDecision(
                first,
                None,
                _resolved_model(primary_response, OPENROUTER_JEV_MODEL),
                _usage(primary_response),
                _model_calls(primary_response),
            )
        if _missing_completed_cost(primary_response):
            return _ResolvedDecision(
                ClassificationResolution(
                    fallback_reason=FallbackReason.ACCOUNTING_ERROR
                ),
                first.fallback_reason,
                _resolved_model(primary_response, OPENROUTER_JEV_MODEL),
                _usage(primary_response),
                _model_calls(primary_response),
                False,
            )
        if fallback is None:
            guess = best_guess_classification((primary_response,))
            # An outright Jev failure stays unresolved; --retry-unresolved asks again.
            return _ResolvedDecision(
                first
                if guess is None
                else ClassificationResolution(assignments=guess[1]),
                first.fallback_reason
                if guess is None
                else FallbackReason.LOW_CONFIDENCE_BEST_GUESS,
                _resolved_model(primary_response, OPENROUTER_JEV_MODEL),
                _usage(primary_response),
                _model_calls(primary_response),
            )
        # A transport failure here is an unresolved row, re-selected by the retry mode.
        fallback_response = await fallback.classify(candidate.evidence)
        if (
            fallback_response.error is ClassificationError.RATE_LIMIT
            or fallback_response.credits_exhausted
        ):
            partial = _ResolvedDecision(
                first,
                first.fallback_reason,
                _resolved_model(fallback_response, OPENROUTER_FALLBACK_MODEL),
                _usage(primary_response) + _usage(fallback_response),
                _model_calls(primary_response, fallback_response),
                not _missing_completed_cost(primary_response),
            )
            raise ControlledBackfillRetryableError(
                "taxonomy provider credits exhausted"
                if fallback_response.credits_exhausted
                else "taxonomy classifier rate limited the batch",
                tasks=(
                    _task_report(
                        candidate,
                        partial,
                        reused=False,
                        status="rolled_back",
                    ),
                ),
                retry_after_seconds=fallback_response.retry_after_seconds,
            )
        if fallback_response.error is ClassificationError.PERMANENT:
            return _ResolvedDecision(
                ClassificationResolution(
                    fallback_reason=FallbackReason.PROVIDER_REJECTED
                ),
                first.fallback_reason,
                _resolved_model(fallback_response, OPENROUTER_FALLBACK_MODEL),
                _usage(primary_response) + _usage(fallback_response),
                _model_calls(primary_response, fallback_response),
                not (
                    _missing_completed_cost(primary_response)
                    or _missing_completed_cost(fallback_response)
                ),
            )
        if _missing_completed_cost(fallback_response):
            return _ResolvedDecision(
                ClassificationResolution(
                    fallback_reason=FallbackReason.ACCOUNTING_ERROR
                ),
                first.fallback_reason,
                _resolved_model(fallback_response, OPENROUTER_FALLBACK_MODEL),
                _usage(primary_response) + _usage(fallback_response),
                _model_calls(primary_response, fallback_response),
                False,
            )
        second = resolve_classification(fallback_response)
        if second.requires_fallback:
            if second.fallback_reason is FallbackReason.TRANSPORT_ERROR:
                raise ControlledBackfillRetryableError(
                    "taxonomy subscription fallback is unavailable"
                )
            guess = best_guess_classification((primary_response, fallback_response))
            if guess is not None:
                index, assignments = guess
                response = (primary_response, fallback_response)[index]
                return _ResolvedDecision(
                    ClassificationResolution(assignments=assignments),
                    FallbackReason.LOW_CONFIDENCE_BEST_GUESS,
                    _resolved_model(
                        response,
                        (OPENROUTER_JEV_MODEL, OPENROUTER_FALLBACK_MODEL)[index],
                    ),
                    _usage(primary_response) + _usage(fallback_response),
                    _model_calls(primary_response, fallback_response),
                    True,
                )
        return _ResolvedDecision(
            second,
            first.fallback_reason,
            _resolved_model(fallback_response, OPENROUTER_FALLBACK_MODEL),
            _usage(primary_response) + _usage(fallback_response),
            _model_calls(primary_response, fallback_response),
            not _missing_completed_cost(primary_response),
        )

    scheduled_cost = Decimal(0)
    scheduling_stopped = False

    async def classify(candidate: _Candidate) -> _ResolvedDecision | None:
        nonlocal scheduled_cost, scheduling_stopped
        async with semaphore:
            if scheduling_stopped or (
                max_cost_usd is not None and scheduled_cost >= max_cost_usd
            ):
                return None
            try:
                decision = await classify_one(candidate)
            except TaxonomyBudgetExhausted:
                return None
            except ControlledBackfillRetryableError:
                scheduling_stopped = True
                raise
            if not decision.cost_complete and max_cost_usd is not None:
                scheduled_cost = max_cost_usd
            else:
                scheduled_cost += decision.cost_usd
            return decision

    digests = {candidate.evidence_digest for candidate in candidates}
    ranked = (
        sa.select(
            TaskTaxonomyClassificationRun.classification_id,
            sa.func.row_number()
            .over(
                partition_by=TaskTaxonomyClassificationRun.evidence_digest,
                order_by=TaskTaxonomyClassificationRun.created_at.desc(),
            )
            .label("position"),
        )
        .where(
            TaskTaxonomyClassificationRun.evidence_digest.in_(digests),
            TaskTaxonomyClassificationRun.taxonomy_version == TAXONOMY_REGISTRY.version,
            TaskTaxonomyClassificationRun.classifier_version
            == TAXONOMY_CLASSIFIER_VERSION,
            TaskTaxonomyClassificationRun.status == "accepted",
        )
        .subquery()
    )
    previous_rows = (
        []
        if task_ids is not None
        else (
            await session.scalars(
                sa.select(TaskTaxonomyClassificationRun)
                .join(
                    ranked,
                    ranked.c.classification_id
                    == TaskTaxonomyClassificationRun.classification_id,
                )
                .where(ranked.c.position == 1)
            )
        ).all()
    )
    for previous in previous_rows:
        try:
            cached = _cached_resolution(json.loads(previous.decision))
        except (json.JSONDecodeError, TypeError):
            cached = None
        if cached is not None:
            reused_digests.add(previous.evidence_digest)
            resolution, fallback_reason, resolved_model = cached
            resolved[previous.evidence_digest] = _ResolvedDecision(
                resolution,
                fallback_reason,
                resolved_model,
            )

    if before_model_calls is not None and candidates:
        await before_model_calls(tuple(str(item.task.task_id) for item in candidates))
    for candidate in candidates:
        digest = candidate.evidence_digest
        if digest in resolved or digest in pending:
            continue
        pending[digest] = asyncio.create_task(classify(candidate))
    if pending:
        try:
            decisions = await asyncio.gather(*pending.values())
        except ControlledBackfillRetryableError as exc:
            outcomes = await asyncio.gather(*pending.values(), return_exceptions=True)
            completed = {
                digest: outcome
                for digest, outcome in zip(pending, outcomes, strict=True)
                if isinstance(outcome, _ResolvedDecision)
            }
            charged: set[str] = set()
            tasks = list(exc.tasks)
            reported_task_ids = {task.task_id for task in tasks}
            retry_after_seconds = exc.retry_after_seconds
            for outcome in outcomes:
                if not isinstance(outcome, ControlledBackfillRetryableError):
                    continue
                if outcome.retry_after_seconds is not None:
                    retry_after_seconds = max(
                        retry_after_seconds or 0,
                        outcome.retry_after_seconds,
                    )
                for task_report in outcome.tasks:
                    if task_report.task_id not in reported_task_ids:
                        tasks.append(task_report)
                        reported_task_ids.add(task_report.task_id)
            for candidate in candidates:
                decision = completed.get(candidate.evidence_digest)
                if decision is None or str(candidate.task.task_id) in reported_task_ids:
                    continue
                reused = candidate.evidence_digest in charged
                charged.add(candidate.evidence_digest)
                tasks.append(
                    _task_report(
                        candidate,
                        decision,
                        reused=reused,
                        status="rolled_back",
                    )
                )
            raise ControlledBackfillRetryableError(
                str(exc),
                tasks=tuple(tasks),
                retry_after_seconds=retry_after_seconds,
            ) from exc
        except BaseException:
            for task in pending.values():
                task.cancel()
            await asyncio.gather(*pending.values(), return_exceptions=True)
            raise
        resolved.update(
            (digest, decision)
            for digest, decision in zip(pending, decisions, strict=True)
            if decision is not None
        )
    candidates = [
        candidate for candidate in candidates if candidate.evidence_digest in resolved
    ]
    assigned_task_ids: set[UUID] = set()
    if apply:
        for candidate in sorted(
            candidates, key=lambda item: (item.task.org, item.task.name)
        ):
            await lock_task_identity(session, candidate.task.org, candidate.task.name)
        if task_ids is None:
            assigned_task_ids = set(
                await session.scalars(
                    sa.select(TaskTaxonomyAssignment.task_id).where(
                        TaskTaxonomyAssignment.task_id.in_(
                            candidate.task.task_id for candidate in candidates
                        ),
                        TaskTaxonomyAssignment.taxonomy_version
                        == TAXONOMY_REGISTRY.version,
                    )
                )
            )
    classified = 0
    fallback_total = 0
    unresolved = 0
    task_reports: list[ControlledBackfillTaskReport] = []
    accepted_tasks: list[tuple[str, Task]] = []
    accepted_documents: list[dict[str, object]] = []
    accepted_costs: dict[UUID, Decimal] = {}
    classification_ids: dict[UUID, UUID] = {}
    charged_digests: set[str] = set()
    for candidate in candidates:
        digest = candidate.evidence_digest
        decision = replayed_decisions.get(
            candidate.task.task_id,
            resolved[digest],
        )
        reused = digest in reused_digests or digest in charged_digests
        charged_digests.add(digest)
        concurrently_assigned = candidate.task.task_id in assigned_task_ids
        task_report = _task_report(
            candidate,
            decision,
            reused=reused,
            status="already_assigned" if concurrently_assigned else None,
        )
        task_reports.append(task_report)
        if concurrently_assigned:
            continue
        resolution = decision.resolution
        fallback_reason = decision.fallback_reason
        resolved_model = decision.resolved_model
        task_cost = task_report.cost_usd
        persistence_cost = (
            decision.cost_usd
            if candidate.task.task_id in replayed_task_ids
            else task_cost
        )
        cost_complete = task_report.cost_complete
        if resolution.requires_fallback:
            unresolved += 1
            if apply:
                unresolved_reason = resolution.fallback_reason
                assert unresolved_reason is not None
                unresolved_document: dict[str, object] = {
                    "harbor_name": candidate.membership.harbor_name,
                    "source_task_id": candidate.membership.source_task_id,
                    "evidence_digest": digest,
                    "provider": OPENROUTER_TAXONOMY_PROVIDER,
                    "requested_model": OPENROUTER_JEV_MODEL,
                    "resolved_model": resolved_model,
                    "fallback_reason": unresolved_reason.value,
                    "assignments": [],
                }
                classification = TaskTaxonomyClassificationRun(
                    task_id=candidate.task.task_id,
                    evidence_digest=digest,
                    taxonomy_version=TAXONOMY_REGISTRY.version,
                    classifier_version=TAXONOMY_CLASSIFIER_VERSION,
                    provider=OPENROUTER_TAXONOMY_PROVIDER,
                    requested_model=OPENROUTER_JEV_MODEL,
                    resolved_model=resolved_model,
                    status="unresolved",
                    fallback_reason=unresolved_reason.value,
                    decision=json.dumps(
                        unresolved_document, separators=(",", ":"), sort_keys=True
                    ),
                    cost_usd=(persistence_cost if cost_complete else None),
                    report_digest=_digest(unresolved_document),
                    rollout_operation_id=rollout_operation_id,
                    created_at=sa.func.clock_timestamp(),
                )
                session.add(classification)
                await session.flush()
                classification_ids[candidate.task.task_id] = (
                    classification.classification_id
                )
            continue
        classified += 1
        if fallback_reason is not None:
            fallback_total += 1
        task_document: dict[str, object] = {
            "harbor_name": candidate.membership.harbor_name,
            "source_task_id": candidate.membership.source_task_id,
            "evidence_digest": candidate.evidence_digest,
            "provider": OPENROUTER_TAXONOMY_PROVIDER,
            "requested_model": OPENROUTER_JEV_MODEL,
            "resolved_model": resolved_model,
            "fallback_reason": (
                None if fallback_reason is None else fallback_reason.value
            ),
            "assignments": [
                {
                    "axis": item.axis.value,
                    "key": item.key,
                    "confidence": item.confidence,
                    "primary": item.primary,
                }
                for item in resolution.assignments
            ],
        }
        if apply:
            accepted_tasks.append((candidate.membership.harbor_name, candidate.task))
            accepted_documents.append(task_document)
            accepted_costs[candidate.task.task_id] = persistence_cost
    if apply:
        if accepted_tasks:
            name_occurrences: dict[str, int] = {}
            groups: list[tuple[list[tuple[str, Task]], list[dict[str, object]]]] = []
            for accepted_task, document in zip(
                accepted_tasks, accepted_documents, strict=True
            ):
                name = accepted_task[0]
                group_index = name_occurrences.get(name, 0)
                name_occurrences[name] = group_index + 1
                if group_index == len(groups):
                    groups.append(([], []))
                group_tasks, group_documents = groups[group_index]
                group_tasks.append(accepted_task)
                group_documents.append(document)
            for group_tasks, group_documents in groups:
                report = {
                    "format_version": TAXONOMY_REPORT_FORMAT,
                    "taxonomy_version": TAXONOMY_REGISTRY.version,
                    "classifier_version": TAXONOMY_CLASSIFIER_VERSION,
                    "tasks": group_documents,
                }
                classification_ids.update(
                    await persist_controlled_taxonomy(
                        session,
                        tasks=group_tasks,
                        report=report,
                        report_digest=_digest(report),
                        cost_usd_by_task=accepted_costs,
                        reuse_existing_runs=task_ids is None,
                        rollout_operation_id=rollout_operation_id,
                    )
                )
        await session.flush()
        task_reports = [
            replace(
                task_report,
                classification_id=(
                    str(classification_ids[UUID(task_report.task_id)])
                    if UUID(task_report.task_id) in classification_ids
                    else None
                ),
            )
            for task_report in task_reports
        ]
    remaining = 0
    if include_remaining:
        remaining = int(
            await session.scalar(
                sa.select(sa.func.count(sa.distinct(Task.task_id)))
                .select_from(Task)
                .join(
                    CanonicalDatasetTask, CanonicalDatasetTask.task_id == Task.task_id
                )
                .join(
                    CanonicalDatasetPublication,
                    CanonicalDatasetPublication.dataset_id
                    == CanonicalDatasetTask.dataset_id,
                )
                .where(
                    Task.provenance == TaskProvenance.BENCHMARK_REFERENCE,
                    ~sa.exists().where(
                        TaskTaxonomyAssignment.task_id == Task.task_id,
                        TaskTaxonomyAssignment.taxonomy_version
                        == TAXONOMY_REGISTRY.version,
                    ),
                )
            )
            or 0
        )
    return ControlledBackfillReport(
        apply=apply,
        selected=len(candidates),
        classified=classified,
        fallback=fallback_total,
        reused=sum(task.reused for task in task_reports),
        unresolved=unresolved,
        remaining=remaining,
        model_calls=sum(task.model_calls for task in task_reports),
        input_tokens=sum(task.input_tokens for task in task_reports),
        output_tokens=sum(task.output_tokens for task in task_reports),
        cost_usd=sum((task.cost_usd for task in task_reports), start=Decimal(0)),
        cost_complete=all(task.cost_complete for task in task_reports),
        tasks=tuple(task_reports),
    )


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
    # run labels one more step of a push chain, so repeat until `selected` stops moving.
    for task, source_id in rows:
        if source_id is None or not (
            await inherit_task_taxonomy(session, source_id, task)
            if apply
            else await inheritable_labels(session, source_id)
        ):
            skipped.append(task.task_id)
    return ForkTaxonomyBackfillReport(apply, len(rows), tuple(skipped))


__all__ = [
    "ControlledBackfillAssignmentReport",
    "ControlledBackfillReport",
    "ControlledBackfillRetryableError",
    "ControlledBackfillTaskReport",
    "ControlledTaxonomyStatus",
    "ForkTaxonomyBackfillReport",
    "backfill_controlled_taxonomy",
    "backfill_fork_taxonomy",
    "controlled_taxonomy_candidate_task_ids",
    "controlled_taxonomy_status",
]
