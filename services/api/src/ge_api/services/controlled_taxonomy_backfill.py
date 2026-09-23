"""Resumable controlled-taxonomy backfill for published benchmark tasks."""

from __future__ import annotations

import asyncio
import gzip
import json
import tarfile
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    Task,
    TaskTaxonomyAssignment,
    TaskTaxonomyClassificationRun,
)
from ge_api.services.bundles import lock_task_identity
from ge_api.services.controlled_taxonomy import persist_controlled_taxonomy
from ge_core.bundle import materialise_bundle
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
    FallbackReason,
    TaxonomyAssignment,
    TaxonomyAxis,
    TaxonomyEvidence,
    resolve_classification,
)
from ge_core.taxonomy_evidence import (
    TaxonomyEvidenceError,
    taxonomy_evidence_digest,
    taxonomy_evidence_from_bundle,
)


@dataclass(frozen=True, slots=True)
class ControlledBackfillReport:
    apply: bool
    selected: int
    classified: int
    fallback: int
    reused: int
    unresolved: int
    remaining: int


class ControlledBackfillRetryableError(RuntimeError):
    """A provider-wide failure that should abort and retry the whole batch."""


@dataclass(frozen=True, slots=True)
class _Candidate:
    task: Task
    membership: CanonicalDatasetTask
    dataset_name: str
    evidence: TaxonomyEvidence | None
    evidence_digest: str


def _digest(value: object) -> str:
    raw = json.dumps(value, separators=(",", ":"), sort_keys=True).encode()
    return digest_bytes(raw)


async def _evidence(
    task: Task,
    membership: CanonicalDatasetTask,
    dataset_name: str,
    *,
    storage: ObjectStorage,
    bundle_root: Path,
) -> TaxonomyEvidence:
    if task.archive_digest is None:
        raise TaxonomyEvidenceError("taxonomy_evidence_unavailable")
    try:
        bundle = await materialise_bundle(storage, task.archive_digest, bundle_root)
    except (
        EOFError,
        FileNotFoundError,
        KeyError,
        ValueError,
        gzip.BadGzipFile,
        tarfile.TarError,
    ) as exc:
        raise TaxonomyEvidenceError("taxonomy_evidence_unavailable") from exc
    source_labels = [("dataset_name", dataset_name)]
    source_labels.extend(("legacy_tag", tag) for tag in task.tags)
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


async def backfill_controlled_taxonomy(
    session: AsyncSession,
    *,
    storage: ObjectStorage,
    bundle_root: Path,
    primary: TaxonomyClassifier,
    fallback: TaxonomyClassifier,
    apply: bool,
    limit: int = 100,
    concurrency: int = 4,
) -> ControlledBackfillReport:
    if limit < 1 or concurrency < 1:
        raise ValueError("limit and concurrency must be positive")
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
    reachable = sa.exists(
        sa.select(1)
        .select_from(CanonicalDatasetTask)
        .join(
            CanonicalDatasetPublication,
            CanonicalDatasetPublication.dataset_id == CanonicalDatasetTask.dataset_id,
        )
        .where(CanonicalDatasetTask.task_id == Task.task_id)
    )
    candidate_tasks = (
        sa.select(
            Task.task_id,
            last_unresolved.c.attempted_at,
        )
        .outerjoin(last_unresolved, last_unresolved.c.task_id == Task.task_id)
        .where(
            Task.provenance == TaskProvenance.BENCHMARK_REFERENCE,
            reachable,
            ~sa.exists().where(
                TaskTaxonomyAssignment.task_id == Task.task_id,
                TaskTaxonomyAssignment.taxonomy_version == TAXONOMY_REGISTRY.version,
            ),
        )
        .order_by(last_unresolved.c.attempted_at.asc().nulls_first(), Task.task_id)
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
            .order_by(candidate_tasks.c.attempted_at.asc().nulls_first(), Task.task_id)
        )
    ).all()
    candidates: list[_Candidate] = []
    for task, membership, dataset_name in rows:
        try:
            evidence = await _evidence(
                task,
                membership,
                dataset_name,
                storage=storage,
                bundle_root=bundle_root,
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
        candidates.append(
            _Candidate(
                task,
                membership,
                dataset_name,
                evidence,
                evidence_digest,
            )
        )
    semaphore = asyncio.Semaphore(concurrency)
    pending: dict[
        str,
        asyncio.Task[tuple[ClassificationResolution, FallbackReason | None, str]],
    ] = {}
    resolved: dict[
        str, tuple[ClassificationResolution, FallbackReason | None, str]
    ] = {}
    reused_digests: set[str] = set()

    async def classify(
        candidate: _Candidate,
    ) -> tuple[ClassificationResolution, FallbackReason | None, str]:
        async with semaphore:
            if candidate.evidence is None:
                return (
                    ClassificationResolution(
                        fallback_reason=FallbackReason.EVIDENCE_UNAVAILABLE
                    ),
                    None,
                    OPENROUTER_JEV_MODEL,
                )
            primary_response = await primary.classify(candidate.evidence)
            if primary_response.error is ClassificationError.RATE_LIMIT:
                raise ControlledBackfillRetryableError(
                    "taxonomy classifier rate limited the batch"
                )
            if primary_response.error is ClassificationError.PERMANENT:
                return (
                    ClassificationResolution(
                        fallback_reason=FallbackReason.PROVIDER_REJECTED
                    ),
                    None,
                    OPENROUTER_JEV_MODEL,
                )
            first = resolve_classification(primary_response)
            if not first.requires_fallback:
                return first, None, OPENROUTER_JEV_MODEL
            fallback_response = await fallback.classify(candidate.evidence)
            if fallback_response.error is ClassificationError.RATE_LIMIT:
                raise ControlledBackfillRetryableError(
                    "taxonomy classifier rate limited the batch"
                )
            if (
                primary_response.error is ClassificationError.TRANSPORT
                and fallback_response.error is ClassificationError.TRANSPORT
            ):
                raise ControlledBackfillRetryableError(
                    "taxonomy classifier routes are unavailable"
                )
            if fallback_response.error is ClassificationError.PERMANENT:
                return (
                    ClassificationResolution(
                        fallback_reason=FallbackReason.PROVIDER_REJECTED
                    ),
                    first.fallback_reason,
                    OPENROUTER_FALLBACK_MODEL,
                )
            second = resolve_classification(fallback_response)
            return second, first.fallback_reason, OPENROUTER_FALLBACK_MODEL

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
    for previous in previous_rows:
        try:
            cached = _cached_resolution(json.loads(previous.decision))
        except (json.JSONDecodeError, TypeError):
            cached = None
        if cached is not None:
            reused_digests.add(previous.evidence_digest)
            resolved[previous.evidence_digest] = cached

    for candidate in candidates:
        digest = candidate.evidence_digest
        if digest in resolved or digest in pending:
            continue
        pending[digest] = asyncio.create_task(classify(candidate))
    if pending:
        try:
            decisions = await asyncio.gather(*pending.values())
        except ControlledBackfillRetryableError:
            for task in pending.values():
                task.cancel()
            await asyncio.gather(*pending.values(), return_exceptions=True)
            raise
        resolved.update(zip(pending, decisions, strict=True))
    assigned_task_ids: set[UUID] = set()
    if apply:
        for candidate in sorted(
            candidates, key=lambda item: (item.task.org, item.task.name)
        ):
            await lock_task_identity(session, candidate.task.org, candidate.task.name)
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
    for candidate in candidates:
        if candidate.task.task_id in assigned_task_ids:
            continue
        digest = candidate.evidence_digest
        decision = resolved[digest]
        resolution, fallback_reason, resolved_model = decision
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
                session.add(
                    TaskTaxonomyClassificationRun(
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
                        cost_usd=None,
                        report_digest=_digest(unresolved_document),
                    )
                )
            continue
        classified += 1
        if fallback_reason is not None:
            fallback_total += 1
        task_document = {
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
        report = {
            "format_version": TAXONOMY_REPORT_FORMAT,
            "taxonomy_version": TAXONOMY_REGISTRY.version,
            "classifier_version": TAXONOMY_CLASSIFIER_VERSION,
            "tasks": [task_document],
        }
        if apply:
            await persist_controlled_taxonomy(
                session,
                tasks=[(candidate.membership.harbor_name, candidate.task)],
                report=report,
                report_digest=_digest(report),
            )
    if apply:
        await session.flush()
    remaining = await session.scalar(
        sa.select(sa.func.count(sa.distinct(Task.task_id)))
        .select_from(Task)
        .join(CanonicalDatasetTask, CanonicalDatasetTask.task_id == Task.task_id)
        .join(
            CanonicalDatasetPublication,
            CanonicalDatasetPublication.dataset_id == CanonicalDatasetTask.dataset_id,
        )
        .where(
            Task.provenance == TaskProvenance.BENCHMARK_REFERENCE,
            ~sa.exists().where(
                TaskTaxonomyAssignment.task_id == Task.task_id,
                TaskTaxonomyAssignment.taxonomy_version == TAXONOMY_REGISTRY.version,
            ),
        )
    )
    return ControlledBackfillReport(
        apply=apply,
        selected=len(candidates),
        classified=classified,
        fallback=fallback_total,
        reused=sum(
            candidate.evidence_digest in reused_digests for candidate in candidates
        ),
        unresolved=unresolved,
        remaining=int(remaining or 0),
    )


__all__ = [
    "ControlledBackfillReport",
    "ControlledBackfillRetryableError",
    "backfill_controlled_taxonomy",
]
