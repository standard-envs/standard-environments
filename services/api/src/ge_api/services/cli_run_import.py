"""Project accepted historical CLI trials into ordinary durable run records."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import tarfile
from collections.abc import Callable, Iterable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

import sqlalchemy as sa
from google.api_core.exceptions import GoogleAPIError
from google.auth.exceptions import GoogleAuthError
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    CLI_TASK_RUN,
    CLI_TRIAL_ANALYSIS,
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    CliJobImport,
    Job,
    JobSubmission,
    Task,
    Trial,
    TrialAnalysis,
)
from ge_api.services.cli_evidence_policy import (
    PROJECTION_KEY,
    EvidencePolicy,
    EvidenceRole,
    numeric_analysis_report,
    numeric_rewards,
)
from ge_api.services.cli_run_artifact_storage import (
    StoredCliTrialArtifacts,
    store_cli_trial_artifacts,
)
from ge_api.services.cli_run_artifacts import (
    CliAnalysisArtifact,
    CliTrialArtifact,
    DatasetRunInventory,
    _scored_error,
    _validate_completed_grade,
)
from ge_api.services.payload_patch import patch_payload
from ge_api.services.results import (
    _TrialEvidence,
    ingest_job_result,
    prelock_trial_identities,
)
from ge_api.services.retained_metrics import RetainedPricingCache
from ge_api.services.runs import HARBOR_RUN_KIND
from ge_api.services.trial_analysis import TRIAL_ANALYZE_KIND
from ge_api.services.trial_artifacts import (
    DEFAULT_ARTIFACT_SNAPSHOT_MAX_BYTES,
    DEFAULT_ARTIFACT_SNAPSHOT_MAX_FILES,
)
from ge_api.services.trial_policy import timeout_grade_evidence
from ge_cli_core.scrubber import scrub
from ge_core.adapters.model_catalogs import ModelCatalogService
from ge_core.bundle import task_reference_digest
from ge_core.harbor.attempt_outcome import (
    classify_agent_phase,
    classify_collection_lost,
    classify_grader_attestation,
    classify_grader_refusal,
    classify_step_failures,
    classify_team_checkout_failure,
    classify_verifier_phase,
)
from ge_core.harbor.harness_releases import harness_release, pinned_version
from ge_core.harbor.trajectory_metrics import RETAINED_METRICS_KEY
from ge_core.harbor.verifier_details import VERIFIER_DETAIL_FORMATS
from ge_core.layer_manifest import decode_layer_manifest, read_layer_manifest
from ge_core.models.market import CredentialSource
from ge_core.ports.identity import Principal
from ge_core.ports.model_gateway import ModelCatalog
from ge_core.ports.runner import RunStatus
from ge_core.ports.storage import ObjectStorage

logger = logging.getLogger(__name__)

IMPORTER_VERSION = "ge.cli-run-import/v1"
CLI_IMPORT_NAMESPACE = uuid5(NAMESPACE_URL, "general-environments/ge.cli-run-import/v1")


class CliRunImportConflict(RuntimeError):
    """The selected evidence cannot be projected without changing identity."""


class CliRunTaskNotPublished(CliRunImportConflict):
    """One run cannot be attributed in the pinned publication; the dataset goes on."""

    code = "task_not_published"


class CliRunAttachedElsewhere(CliRunTaskNotPublished):
    """The run is already imported against another publication of this dataset."""

    code = "attached_to_other_publication"


class CliRunArtifactError(RuntimeError):
    """One dataset's retained artifacts could not be preserved durably."""


@dataclass(frozen=True, slots=True)
class CanonicalTarget:
    publication: CanonicalDatasetPublication
    membership: CanonicalDatasetTask
    task: Task
    matched_by_name: bool = False


@dataclass(frozen=True, slots=True)
class CliRunImportIssue:
    code: str
    detail: str
    artifact_ref: str | None = None


@dataclass(frozen=True, slots=True)
class CliRunImportReport:
    catalog_dataset_id: str
    verification_run_id: str
    dry_run: bool
    candidate_runs: int
    candidate_analyses: int
    would_create_runs: int
    would_create_analyses: int
    created_runs: int
    created_analyses: int
    already_present: int
    artifact_snapshots_attached: int
    conflicts: int
    quarantined: tuple[CliRunImportIssue, ...]
    observed_task_run_count: int
    attached_by_name: int = 0
    skipped: tuple[CliRunImportIssue, ...] = ()


def projected_job_id(kind: str, source_job_id: UUID, source_trial_id: UUID) -> UUID:
    """Stable platform identity for one source trial projection."""
    return uuid5(CLI_IMPORT_NAMESPACE, f"{kind}:{source_job_id}:{source_trial_id}")


async def resolve_canonical_target(
    session: AsyncSession,
    artifact: CliTrialArtifact,
    *,
    publication_dataset_id: UUID | None = None,
    attach_by_name: bool = True,
) -> CanonicalTarget:
    publication = await _resolve_canonical_publication(
        session,
        artifact.catalog_dataset_id,
        publication_dataset_id=publication_dataset_id,
    )
    await _refuse_run_imported_elsewhere(session, publication, artifact)
    if artifact.source_task_id_hint is not None:
        named_source_ids = set(
            (
                await session.scalars(
                    sa.select(CanonicalDatasetTask.source_task_id).where(
                        CanonicalDatasetTask.dataset_id == publication.dataset_id,
                        CanonicalDatasetTask.harbor_name == artifact.task_name,
                    )
                )
            ).all()
        )
        if named_source_ids and named_source_ids != {artifact.source_task_id_hint}:
            raise CliRunImportConflict(
                "verification task id disagrees with canonical membership"
            )
    task_identity = CanonicalDatasetTask.harbor_name == artifact.task_name
    if artifact.source_task_id_hint is not None:
        task_identity = sa.or_(
            task_identity,
            CanonicalDatasetTask.source_task_id == artifact.source_task_id_hint,
        )
    rows = list(
        (
            await session.execute(
                sa.select(CanonicalDatasetTask, Task)
                .join(
                    Task,
                    sa.and_(
                        Task.task_id == CanonicalDatasetTask.task_id,
                        Task.digest == CanonicalDatasetTask.task_digest,
                    ),
                )
                .where(
                    CanonicalDatasetTask.dataset_id == publication.dataset_id,
                    task_identity,
                    CanonicalDatasetTask.task_digest == artifact.executed_task_digest,
                )
            )
        ).all()
    )
    matched_by_name = False
    if not rows:
        if not attach_by_name:
            raise CliRunImportConflict("canonical task attribution is missing")
        rows = await _published_task_by_name(session, publication, artifact)
        matched_by_name = True
    if len(rows) > 1:
        raise CliRunImportConflict("canonical task attribution is not unique")
    membership, task = rows[0]
    if (
        artifact.source_task_id_hint is not None
        and membership.source_task_id != artifact.source_task_id_hint
    ):
        raise CliRunImportConflict(
            "verification task id disagrees with canonical membership"
        )
    return CanonicalTarget(publication, membership, task, matched_by_name)


async def _refuse_run_imported_elsewhere(
    session: AsyncSession,
    publication: CanonicalDatasetPublication,
    artifact: CliTrialArtifact,
) -> None:
    """A run already imported against another publication is skipped, never moved."""
    row = (
        await session.execute(
            sa.select(CliJobImport, CanonicalDatasetPublication.name)
            .join(
                CanonicalDatasetPublication,
                CanonicalDatasetPublication.dataset_id == CliJobImport.dataset_id,
            )
            .where(
                CliJobImport.source_trial_id == artifact.source_trial_id,
                CliJobImport.projection_kind == CLI_TASK_RUN,
                CliJobImport.dataset_id != publication.dataset_id,
            )
        )
    ).first()
    if row is None:
        return
    record, name = row
    if name != publication.name:
        raise CliRunImportConflict("source trial identity is already occupied")
    source_identity = {
        "source_harbor_job_id": artifact.source_harbor_job_id,
        "source_job_digest": artifact.job_digest,
        "source_trial_digest": artifact.trial_digest,
        "executed_task_digest": artifact.executed_task_digest,
        "artifact_ref": artifact.trial_ref,
    }
    if not _record_matches(record, source_identity):
        raise CliRunImportConflict("source trial changed or attribution differs")
    recorded_hint = await session.scalar(
        sa.select(CanonicalDatasetTask.source_task_id).where(
            CanonicalDatasetTask.dataset_id == record.dataset_id,
            CanonicalDatasetTask.task_id == record.canonical_task_id,
        )
    )
    if artifact.source_task_id_hint not in (None, recorded_hint):
        raise CliRunImportConflict(
            "verification task id disagrees with canonical membership"
        )
    raise CliRunAttachedElsewhere(
        f"run of {artifact.task_name} is already imported against another "
        "publication of this dataset"
    )


async def _published_task_by_name(
    session: AsyncSession,
    publication: CanonicalDatasetPublication,
    artifact: CliTrialArtifact,
) -> list[sa.Row[tuple[CanonicalDatasetTask, Task]]]:
    """The published task of this exact name, whatever its digest; none is guessed."""
    if await session.scalar(
        sa.select(CanonicalDatasetTask.harbor_name).where(
            CanonicalDatasetTask.dataset_id == publication.dataset_id,
            CanonicalDatasetTask.task_digest == artifact.executed_task_digest,
        )
    ):
        raise CliRunImportConflict(
            "executed task digest belongs to another published task"
        )
    rows = list(
        (
            await session.execute(
                sa.select(CanonicalDatasetTask, Task)
                .join(
                    Task,
                    sa.and_(
                        Task.task_id == CanonicalDatasetTask.task_id,
                        Task.digest == CanonicalDatasetTask.task_digest,
                    ),
                )
                .where(
                    CanonicalDatasetTask.dataset_id == publication.dataset_id,
                    CanonicalDatasetTask.harbor_name == artifact.task_name,
                )
            )
        ).all()
    )
    if not rows:
        if artifact.source_task_id_hint is not None and await session.scalar(
            sa.select(CanonicalDatasetTask.source_task_id).where(
                CanonicalDatasetTask.dataset_id == publication.dataset_id,
                CanonicalDatasetTask.source_task_id == artifact.source_task_id_hint,
            )
        ):
            raise CliRunImportConflict(
                "verification task id disagrees with canonical membership"
            )
        if await session.scalar(
            sa.select(CliJobImport.job_id).where(
                CliJobImport.source_trial_id == artifact.source_trial_id,
                CliJobImport.projection_kind == CLI_TASK_RUN,
            )
        ):
            raise CliRunImportConflict("source trial changed or attribution differs")
        raise CliRunTaskNotPublished(
            f"task {artifact.task_name} is not published in this dataset"
        )
    return rows


async def _resolve_canonical_publication(
    session: AsyncSession,
    catalog_dataset_id: str,
    *,
    publication_dataset_id: UUID | None = None,
) -> CanonicalDatasetPublication:
    statement = sa.select(CanonicalDatasetPublication).where(
        CanonicalDatasetPublication.name == catalog_dataset_id
    )
    if publication_dataset_id is None:
        statement = statement.order_by(
            CanonicalDatasetPublication.created_at.desc(),
            CanonicalDatasetPublication.dataset_id.desc(),
        ).limit(1)
    else:
        statement = statement.where(
            CanonicalDatasetPublication.dataset_id == publication_dataset_id
        )
    publication = await session.scalar(statement)
    if publication is None:
        raise CliRunImportConflict("canonical publication is missing")
    return publication


def _candidate_payload(artifact: CliTrialArtifact | CliAnalysisArtifact) -> dict:
    result = artifact.trial_candidate.result
    if not isinstance(result, dict):
        raise CliRunImportConflict("selected trial payload is not an object")
    return result


def _payload_uuid(payload: dict, field: str) -> UUID | None:
    try:
        return UUID(str(payload.get(field)))
    except (TypeError, ValueError, AttributeError):
        return None


def _status(payload: dict, *, evidence: _TrialEvidence | None = None) -> RunStatus:
    """Successful grading makes an agent error Harbor counts (a time limit, a refusal)
    a completed imported run."""
    agent_record = evidence.agent_record if evidence else None
    reward_errors = evidence.reward_errors if evidence else None
    if classify_step_failures(
        payload,
        agent_record=agent_record,
        reward_errors=reward_errors,
        allow_budget_zero=evidence is None or evidence.allow_budget_zero,
    ):
        return RunStatus.FAILED
    scored_error = _scored_error(payload, evidence)
    if scored_error:
        failure = classify_agent_phase(
            evidence.agent_record
            if evidence and evidence.agent_record is not None
            else payload,
            # All callers follow immutable admin import validation, which also
            # authorizes these retained typed calls for trial ingestion.
            trajectory_model_calls=evidence.agent_model_calls if evidence else None,
            graded_error=True,
        )
        if evidence:
            failure = (
                failure
                or classify_verifier_phase(payload, evidence.verifier_stdout)
                or classify_grader_refusal(evidence.reward_details)
                or classify_team_checkout_failure(evidence.team_checkout_failure)
                or classify_collection_lost(evidence.collection_lost)
                or classify_grader_attestation(evidence.reason)
            )
        return (
            RunStatus.FAILED
            if failure or evidence and not timeout_grade_evidence(evidence.authority)
            else RunStatus.SUCCEEDED
        )
    exception = payload.get("exception_info")
    if not exception and agent_record is not None:
        # A split run's grader holds no agent error; its agent record's uncounted one
        # fails the run, as trial ingestion reads it (`classify_agent_record`).
        exception = agent_record.get("exception_info")
    if not isinstance(exception, dict) or not exception:
        # A grader's refusal or a lost artifact copy fails a run with no agent error
        # too, as live ingest does.
        attempt_failure = evidence and (
            classify_grader_refusal(evidence.reward_details)
            or classify_team_checkout_failure(evidence.team_checkout_failure)
            or classify_collection_lost(evidence.collection_lost)
        )
        return RunStatus.FAILED if attempt_failure else RunStatus.SUCCEEDED
    exception_type = str(exception.get("exception_type") or "")
    if "cancel" in exception_type.lower():
        return RunStatus.CANCELLED
    return RunStatus.FAILED


def _timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _safe_job_config(payload: dict) -> dict:
    agent_info = payload.get("agent_info")
    if not isinstance(agent_info, dict):
        agent_info = {}
    model_info = agent_info.get("model_info")
    if not isinstance(model_info, dict):
        model_info = {}
    provider = model_info.get("provider")
    model_name = model_info.get("name")
    qualified_model = (
        f"{provider}/{model_name}" if provider and model_name else model_name
    )
    return {
        "agents": [
            {
                "name": str(agent_info.get("name") or "unknown"),
                "model_name": str(qualified_model or "unknown"),
            }
        ],
        "tasks": [{"name": str(payload.get("task_name") or "unknown")}],
    }


def _one_trial_job_payload(source: dict, *, status: RunStatus) -> dict:
    payload = {
        key: value
        for key, value in source.items()
        if key not in {"id", "stats", "trial_results", "n_total_trials"}
    }
    payload["n_total_trials"] = 1
    payload["stats"] = {
        "n_completed_trials": int(status is RunStatus.SUCCEEDED),
        "n_errored_trials": int(status is RunStatus.FAILED),
        "n_running_trials": 0,
        "n_pending_trials": 0,
        "n_cancelled_trials": int(status is RunStatus.CANCELLED),
        "n_retries": 0,
    }
    return payload


def _scrubbed_report(report: dict) -> dict:
    try:
        value = json.loads(scrub(json.dumps(report, ensure_ascii=False)))
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise CliRunImportConflict("analysis report is invalid") from exc
    if not isinstance(value, dict):
        raise CliRunImportConflict("analysis report is not an object")
    return value


def _expected_run_record(
    artifact: CliTrialArtifact, target: CanonicalTarget
) -> dict[str, object]:
    return {
        "projection_kind": CLI_TASK_RUN,
        "source_harbor_job_id": artifact.source_harbor_job_id,
        "source_trial_id": artifact.source_trial_id,
        "source_job_digest": artifact.job_digest,
        "source_trial_digest": artifact.trial_digest,
        "source_report_digest": None,
        "executed_task_digest": artifact.executed_task_digest,
        "canonical_task_id": target.task.task_id,
        "canonical_task_digest": target.task.digest,
        "dataset_id": target.publication.dataset_id,
        "artifact_ref": artifact.trial_ref,
        "importer_version": IMPORTER_VERSION,
    }


def _expected_analysis_record(
    artifact: CliAnalysisArtifact,
    target: CanonicalTarget,
) -> dict[str, object]:
    return {
        "projection_kind": CLI_TRIAL_ANALYSIS,
        "source_harbor_job_id": artifact.source_harbor_job_id,
        "source_trial_id": artifact.source_analysis_trial_id,
        "source_job_digest": artifact.job_digest,
        "source_trial_digest": artifact.trial_digest,
        "source_report_digest": artifact.report_digest,
        "executed_task_digest": None,
        "canonical_task_id": target.task.task_id,
        "canonical_task_digest": target.task.digest,
        "dataset_id": target.publication.dataset_id,
        "artifact_ref": artifact.trial_ref,
        "importer_version": IMPORTER_VERSION,
    }


def _record_matches(record: CliJobImport, expected: dict[str, object]) -> bool:
    return all(getattr(record, key) == value for key, value in expected.items())


@dataclass(frozen=True, slots=True)
class _PlannedTrial:
    artifact: CliTrialArtifact
    target: CanonicalTarget
    run_job_id: UUID
    analysis_job_id: UUID
    run_exists: bool
    analysis_exists: bool
    evidence_policy: EvidencePolicy = "full"


async def _existing_projection(
    session: AsyncSession,
    *,
    source_trial_id: UUID,
    projected_id: UUID,
    expected: dict[str, object],
    changed_message: str,
) -> bool:
    record = await session.scalar(
        sa.select(CliJobImport).where(CliJobImport.source_trial_id == source_trial_id)
    )
    if record is None:
        if await session.get(JobSubmission, projected_id) is not None:
            raise CliRunImportConflict("projected job identity is already occupied")
        if await session.get(Trial, source_trial_id) is not None:
            raise CliRunImportConflict("source trial identity is already occupied")
        return False
    if record.job_id != projected_id or not _record_matches(record, expected):
        raise CliRunImportConflict(changed_message)
    if await session.get(JobSubmission, record.job_id) is None:
        raise CliRunImportConflict("projection provenance has no durable job")
    return True


def _validate_projection_policy(
    submission, policy: EvidencePolicy, role: EvidenceRole
) -> None:
    metadata = (submission.harbor_job_config or {}).get(PROJECTION_KEY)
    actual = metadata.get("policy") if isinstance(metadata, dict) else "full"
    if actual != policy:
        raise CliRunImportConflict("historical evidence projection policy changed")
    if policy != "full":
        if not isinstance(metadata, dict):
            raise CliRunImportConflict(
                "historical evidence projection provenance missing"
            )
        if metadata.get("role") != role:
            raise CliRunImportConflict("historical evidence projection policy changed")
        if "private_storage_scope" in metadata and not isinstance(
            metadata["private_storage_scope"], str
        ):
            raise CliRunImportConflict(
                "historical evidence storage identity is invalid"
            )
        if not isinstance(
            metadata.get("private_snapshot_digest"), str
        ) or not isinstance(metadata.get("public_snapshot_digest"), str):
            raise CliRunImportConflict(
                "historical evidence projection provenance missing"
            )


def _resolve_evidence_policy(
    inventory: DatasetRunInventory, policy: EvidencePolicy | None
) -> EvidencePolicy:
    if policy is None:
        return "full"
    if policy == "full":
        return "full"
    if policy == "numeric-grading-v1":
        return "numeric-grading-v1"
    raise CliRunImportConflict("unknown evidence policy")


def _validate_batch_call_sources(
    artifacts: Iterable[CliTrialArtifact | CliAnalysisArtifact],
) -> None:
    from ge_api.services.results import _read_trial_results

    groups: dict[
        tuple[Path, tuple[str | None, str | None] | None, str | None],
        list[CliTrialArtifact | CliAnalysisArtifact],
    ] = {}
    for artifact in artifacts:
        evidence = artifact.trial_candidate.evidence
        key = (
            artifact.source_trial_dir.parent,
            evidence.batch_phase_digests,
            evidence.receipt_digest,
        )
        groups.setdefault(key, []).append(artifact)
    for (root, _, _), group in groups.items():
        names = frozenset(artifact.source_trial_dir.name for artifact in group)
        batch = _read_trial_results(root, included_directories=names)
        fresh_by_name = {
            candidate.result_path.parent.name: candidate.evidence
            for candidate in batch.candidates
            if candidate.result_path is not None
        }
        if len(fresh_by_name) != len(names):
            raise CliRunImportConflict("retained Batch model-call evidence changed")
        for artifact in group:
            fresh = fresh_by_name[artifact.source_trial_dir.name]
            cached = artifact.trial_candidate.evidence
            if (
                fresh.authority != "batch_attested"
                or cached.authority != "batch_attested"
                or fresh.receipt_digest != cached.receipt_digest
                or fresh.batch_phase_digests != cached.batch_phase_digests
                or fresh.agent_model_calls != cached.agent_model_calls
                or fresh.agent_model_calls_digest != cached.agent_model_calls_digest
                or fresh.agent_record != cached.agent_record
            ):
                raise CliRunImportConflict("retained Batch model-call evidence changed")


def _validate_batch_call_source(artifact) -> None:
    _validate_batch_call_sources((artifact,))


def _typed_calls_rescue_usage(candidate) -> bool:
    """Bind retained typed calls whenever they rescue a model-free source record."""
    evidence = candidate.evidence
    if not (evidence.agent_model_calls or 0) > 0:
        return False
    scored_error = _scored_error(candidate.result, evidence)
    payload = (
        evidence.agent_record if evidence.agent_record is not None else candidate.result
    )
    return bool(
        isinstance(payload, Mapping)
        and classify_agent_phase(payload, graded_error=scored_error) is not None
    )


def _batch_pre_upload_validation(artifact) -> Callable[[], None] | None:
    if (
        artifact.trial_candidate.evidence.authority == "batch_attested"
        and _typed_calls_rescue_usage(artifact.trial_candidate)
    ):
        return lambda: _validate_batch_call_source(artifact)
    return None


def _validate_typed_call_source(artifact, *, validate_batch: bool = True) -> str | None:
    evidence = artifact.trial_candidate.evidence
    if not _typed_calls_rescue_usage(artifact.trial_candidate):
        return None
    if evidence.authority == "batch_attested":
        if validate_batch:
            _validate_batch_call_source(artifact)
        return None
    # Batch already uses its independently attested source-agent phase tree;
    # never substitute the grader trial's trajectory for that different source.
    if (
        evidence.authority not in {"legacy_unverified", "host_attested"}
        or not evidence.agent_model_calls
    ):
        return None
    from ge_core.harbor.attempt_outcome import collect_agent_model_call_evidence

    trajectory_path = artifact.source_trial_dir / "agent" / "trajectory.json"
    if trajectory_path.is_symlink():
        raise CliRunImportConflict("retained typed model-call evidence changed")
    actual = collect_agent_model_call_evidence(artifact.source_trial_dir)
    if not evidence.agent_model_calls_digest or actual != (
        evidence.agent_model_calls,
        evidence.agent_model_calls_digest,
    ):
        raise CliRunImportConflict("retained typed model-call evidence changed")
    return evidence.agent_model_calls_digest


async def _plan(
    session: AsyncSession,
    inventory: DatasetRunInventory,
    *,
    evidence_policy: EvidencePolicy | None = None,
    check_sources: bool = True,
) -> tuple[list[_PlannedTrial], int, UUID | None, tuple[CliRunImportIssue, ...]]:
    """Resolve each trial's writes; *check_sources* also re-reads its files on disk."""
    evidence_policy = _resolve_evidence_policy(inventory, evidence_policy)
    if (
        inventory.existing_publication_evidence
        and inventory.publication_dataset_id is None
    ):
        raise CliRunImportConflict(
            "existing-publication evidence requires a pinned publication"
        )
    source_ids = [artifact.source_trial_id for artifact in inventory.trials]
    analysis_ids = [
        artifact.analysis.source_analysis_trial_id for artifact in inventory.trials
    ]
    if len(source_ids) != len(set(source_ids)) or len(analysis_ids) != len(
        set(analysis_ids)
    ):
        raise CliRunImportConflict("inventory contains duplicate source identities")
    if set(source_ids) & set(analysis_ids):
        raise CliRunImportConflict("run and analyzer source identities overlap")
    publication_dataset_id: UUID | None = None
    if inventory.trials or inventory.publication_dataset_id is not None:
        publication = await _resolve_canonical_publication(
            session,
            inventory.catalog_dataset_id,
            publication_dataset_id=inventory.publication_dataset_id,
        )
        publication_dataset_id = publication.dataset_id

    trials: list[CliTrialArtifact] = []
    targets: list[CanonicalTarget] = []
    skipped: list[CliRunImportIssue] = []
    for artifact in inventory.trials:
        try:
            target = await resolve_canonical_target(
                session,
                artifact,
                publication_dataset_id=publication_dataset_id,
                attach_by_name=not inventory.existing_publication_evidence,
            )
        except CliRunTaskNotPublished as exc:
            skipped.append(CliRunImportIssue(exc.code, str(exc), artifact.trial_ref))
            continue
        trials.append(artifact)
        targets.append(target)
    # Each target resolves the same pinned dataset ID or raises before this check.
    if any(
        target.publication.dataset_id != publication_dataset_id for target in targets
    ):
        raise CliRunImportConflict("planned trials span canonical publications")
    _validate_batch_call_sources(
        source
        for artifact in trials
        for source in (artifact, artifact.analysis)
        if check_sources and _batch_pre_upload_validation(source) is not None
    )
    planned: list[_PlannedTrial] = []
    already_present = 0
    for artifact, target in zip(trials, targets, strict=True):
        payload = _candidate_payload(artifact)
        if _payload_uuid(payload, "id") != artifact.source_trial_id:
            raise CliRunImportConflict("source trial identity disagrees with payload")
        if artifact.analysis.target_trial_name != artifact.trial_name:
            raise CliRunImportConflict("analyzer target mismatch")
        if check_sources:
            _validate_typed_call_source(artifact, validate_batch=False)
            _validate_typed_call_source(artifact.analysis, validate_batch=False)
        analysis_payload = _candidate_payload(artifact.analysis)
        if (
            _payload_uuid(analysis_payload, "id")
            != artifact.analysis.source_analysis_trial_id
        ):
            raise CliRunImportConflict("analysis trial identity disagrees with payload")

        run_job_id = projected_job_id(
            CLI_TASK_RUN, artifact.source_harbor_job_id, artifact.source_trial_id
        )
        analysis_job_id = projected_job_id(
            CLI_TRIAL_ANALYSIS,
            artifact.analysis.source_harbor_job_id,
            artifact.analysis.source_analysis_trial_id,
        )
        run_exists = await _existing_projection(
            session,
            source_trial_id=artifact.source_trial_id,
            projected_id=run_job_id,
            expected=_expected_run_record(artifact, target),
            changed_message="source trial changed or attribution differs",
        )
        analysis_exists = await _existing_projection(
            session,
            source_trial_id=artifact.analysis.source_analysis_trial_id,
            projected_id=analysis_job_id,
            expected=_expected_analysis_record(artifact.analysis, target),
            changed_message="source analysis changed",
        )
        projections: tuple[tuple[bool, UUID, EvidenceRole], ...] = (
            (run_exists, run_job_id, "real_agent"),
            (analysis_exists, analysis_job_id, "analysis"),
        )
        for exists, job_id, role in projections:
            if exists:
                submission = await session.get(JobSubmission, job_id)
                _validate_projection_policy(submission, evidence_policy, role)
        if inventory.existing_publication_evidence or evidence_policy != "full":
            try:
                _validate_completed_grade(artifact.trial_candidate)
                _validate_completed_grade(artifact.analysis.trial_candidate)
                numeric_analysis_report(artifact.analysis.report)
                if evidence_policy != "full":
                    numeric_rewards(payload)
                    numeric_rewards(analysis_payload)
            except ValueError as exc:
                raise CliRunImportConflict(
                    "protected evidence grading is invalid"
                ) from exc
        already_present += int(run_exists) + int(analysis_exists)
        planned.append(
            _PlannedTrial(
                artifact,
                target,
                run_job_id,
                analysis_job_id,
                run_exists,
                analysis_exists,
                evidence_policy,
            )
        )
    return planned, already_present, publication_dataset_id, tuple(skipped)


async def _observed_count(session: AsyncSession, dataset_id: UUID) -> int:
    value = await session.scalar(
        sa.select(sa.func.count(sa.distinct(JobSubmission.job_id)))
        .select_from(JobSubmission)
        .join(
            CliJobImport,
            CliJobImport.job_id == JobSubmission.job_id,
        )
        .where(
            JobSubmission.kind == HARBOR_RUN_KIND,
            CliJobImport.dataset_id == dataset_id,
            CliJobImport.projection_kind == CLI_TASK_RUN,
        )
    )
    return int(value or 0)


def _report(
    inventory: DatasetRunInventory,
    *,
    dry_run: bool,
    planned: list[_PlannedTrial],
    already_present: int,
    created_runs: int,
    created_analyses: int,
    artifact_snapshots_attached: int,
    observed_task_run_count: int,
    skipped: tuple[CliRunImportIssue, ...] = (),
) -> CliRunImportReport:
    return CliRunImportReport(
        catalog_dataset_id=inventory.catalog_dataset_id,
        verification_run_id=inventory.verification_run_id,
        dry_run=dry_run,
        candidate_runs=len(planned),
        candidate_analyses=len(planned),
        would_create_runs=sum(not item.run_exists for item in planned),
        would_create_analyses=sum(not item.analysis_exists for item in planned),
        created_runs=created_runs,
        created_analyses=created_analyses,
        already_present=already_present,
        artifact_snapshots_attached=artifact_snapshots_attached,
        conflicts=0,
        quarantined=(),
        observed_task_run_count=observed_task_run_count,
        attached_by_name=sum(item.target.matched_by_name for item in planned),
        skipped=skipped,
    )


async def plan_cli_run_import(
    session: AsyncSession,
    inventory: DatasetRunInventory,
    principal: Principal,
    *,
    evidence_policy: EvidencePolicy | None = None,
) -> CliRunImportReport:
    """Validate and report the exact writes without mutating the database."""
    del (
        principal
    )  # authorization happens at the CLI/API boundary; planning is read-only.
    planned, already_present, publication_dataset_id, skipped = await _plan(
        session, inventory, evidence_policy=evidence_policy
    )
    observed = (
        await _observed_count(session, publication_dataset_id)
        if publication_dataset_id
        else 0
    )
    return _report(
        inventory,
        dry_run=True,
        planned=planned,
        already_present=already_present,
        created_runs=0,
        created_analyses=0,
        artifact_snapshots_attached=0,
        observed_task_run_count=observed,
        skipped=skipped,
    )


def _submission(
    *,
    job_id: UUID,
    kind: str,
    task_id: UUID | None,
    payload: dict,
    principal: Principal,
    status: RunStatus,
) -> JobSubmission:
    started_at = _timestamp(payload.get("started_at"))
    finished_at = _timestamp(payload.get("finished_at"))
    return JobSubmission(
        job_id=job_id,
        kind=kind,
        submitted_by=principal.user_id,
        task_id=task_id,
        status=status,
        terminal_status=status,
        orchestration="external",
        environment="docker",
        harbor_job_config=_safe_job_config(payload),
        attempts=1,
        max_attempts=1,
        started_at=started_at,
        finished_at=finished_at,
        submitted_at=started_at or datetime.now(UTC),
        last_error=(
            str(payload.get("exception_info")) if status is RunStatus.FAILED else None
        ),
    )


async def _set_one_trial_stats(
    session: AsyncSession, job_id: UUID, status: RunStatus, trial_id: UUID
) -> None:
    """Copy one imported trial's counters, cost and retained coverage to its job."""
    job = await session.get(Job, job_id)
    trial = await session.get(Trial, trial_id)
    if job is None or trial is None:
        raise CliRunImportConflict("projected result ingest was incomplete")
    job.n_total_trials = 1
    job.n_completed_trials = int(status is RunStatus.SUCCEEDED)
    job.n_errored_trials = int(status is RunStatus.FAILED)
    job.n_running_trials = 0
    job.n_pending_trials = 0
    job.n_cancelled_trials = int(status is RunStatus.CANCELLED)
    job.n_retries = 0
    job.n_input_tokens = trial.n_input_tokens
    job.n_cache_tokens = trial.n_cache_tokens
    job.n_output_tokens = trial.n_output_tokens
    job.cost_usd = trial.cost_usd
    job.cost_measurement_source = trial.cost_measurement_source
    if trial.retained_metrics is not None:
        await patch_payload(
            session, job, {RETAINED_METRICS_KEY: trial.retained_metrics}
        )
    job.started_at = trial.started_at
    job.finished_at = trial.finished_at
    job.updated_at = trial.finished_at


async def _create_run(
    session: AsyncSession,
    item: _PlannedTrial,
    principal: Principal,
    model_catalogs: ModelCatalogService | None = None,
    catalog_cache: dict[str, ModelCatalog | None] | None = None,
) -> None:
    """Import one planned run, sharing catalog pricing and its per-import cache."""
    artifact = item.artifact
    payload = _candidate_payload(artifact)
    status = _status(payload, evidence=artifact.trial_candidate.evidence)
    session.add(
        _submission(
            job_id=item.run_job_id,
            kind=HARBOR_RUN_KIND,
            task_id=item.target.task.task_id,
            payload=payload,
            principal=principal,
            status=status,
        )
    )
    await session.flush()
    await _ingest_run(session, item, model_catalogs, catalog_cache)
    session.add(
        CliJobImport(
            job_id=item.run_job_id, **_expected_run_record(artifact, item.target)
        )
    )
    await session.flush()


def _projection_candidate(candidate, policy: EvidencePolicy, role: EvidenceRole):
    """Apply the evidence policy and role while preserving retained usage coverage."""
    if policy == "full":
        return candidate
    payload = candidate.result
    projected = {
        key: payload[key]
        for key in (
            "id",
            "task_name",
            "trial_name",
            "started_at",
            "finished_at",
            "_lock_task_digest",
        )
        if key in payload
    }
    agent = payload.get("agent_info")
    agent = agent if isinstance(agent, dict) else {}
    model = agent.get("model_info")
    model = model if isinstance(model, dict) else {}
    projected["agent_info"] = {
        key: agent[key] for key in ("name", "version") if key in agent
    }
    projected["agent_info"]["model_info"] = {
        key: model[key] for key in ("name", "provider") if key in model
    }
    raw_metrics = payload.get("agent_result") or {}
    if isinstance(raw_metrics, dict):
        metrics = {}
        for key in ("n_input_tokens", "n_cache_tokens", "n_output_tokens", "cost_usd"):
            value = raw_metrics.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                try:
                    if math.isfinite(value) and value >= 0:
                        metrics[key] = value
                except OverflowError:
                    pass
        if metrics:
            projected["agent_result"] = metrics
    projected["verifier_result"] = {"rewards": numeric_rewards(payload)}
    projected["exception_info"] = None
    config = payload.get("config")
    agent_config = config.get("agent") if isinstance(config, dict) else None
    name = agent.get("name")
    # As ingest reads it: a config.agent with no name is the trial's own CLI.
    own = isinstance(agent_config, dict) and agent_config.get("name") in (None, name)
    release = (
        harness_release(name)
        if own and isinstance(name, str) and role != "analysis"
        else None
    )
    pinned = (
        pinned_version(release.harness, agent_config.get("kwargs"))
        if release is not None and isinstance(agent_config, dict)
        else None
    )
    if release is not None and pinned is not None:
        # Only the admitted pin, so the stored verdict matches the launch.
        projected["config"] = {
            "agent": {"name": name, "kwargs": {release.version_kwarg: pinned}}
        }
    evidence = replace(
        candidate.evidence,
        reward_details={},
        reward_details_present=False,
        reward_errors=None,
        verifier_stdout=None,
        agent_record=None,
        resolved_model_name=None
        if role == "analysis"
        else candidate.evidence.resolved_model_name,
        reported_agent_version=None
        if role == "analysis"
        else candidate.evidence.reported_agent_version,
        agent_final_message=None
        if role == "analysis"
        else candidate.evidence.agent_final_message,
        agent_model_calls=None
        if role == "analysis"
        else candidate.evidence.agent_model_calls,
        retained_metrics=None
        if role == "analysis"
        else candidate.evidence.retained_metrics,
        atif_final_metrics=None
        if role == "analysis"
        else candidate.evidence.atif_final_metrics,
    )
    return replace(candidate, result=projected, evidence=evidence)


def _admin_projection_candidate(candidate, policy: EvidencePolicy, role: EvidenceRole):
    """Authorize retained typed calls at the immutable admin import boundary.

    Keep the count internally for classification even when the public analysis
    projection withholds trajectory diagnostics. Neither authority nor original
    recorded usage is promoted or rewritten.
    """
    projected = _projection_candidate(candidate, policy, role)
    return replace(
        projected,
        evidence=replace(
            projected.evidence,
            agent_model_calls=candidate.evidence.agent_model_calls,
            agent_model_calls_trusted=True,
        ),
    )


async def _ingest_run(
    session: AsyncSession,
    item: _PlannedTrial,
    model_catalogs: ModelCatalogService | None = None,
    catalog_cache: dict[str, ModelCatalog | None] | None = None,
) -> None:
    """Project the retained real-agent trial and repair graded timeout failures."""
    artifact = item.artifact
    payload = _candidate_payload(artifact)
    status = _status(payload, evidence=artifact.trial_candidate.evidence)
    submission = await session.get(JobSubmission, item.run_job_id)
    if submission is None:
        raise CliRunImportConflict("run submission is missing")
    # This admin-only import has already matched the immutable source job,
    # trial, task digest, publication, and durable CliJobImport provenance.
    # That explicit operator boundary is what authorizes historical
    # subscription-CLI trajectory evidence; ordinary filesystem ingest does not.
    candidate = _admin_projection_candidate(
        artifact.trial_candidate, item.evidence_policy, "real_agent"
    )
    summary = await ingest_job_result(
        session,
        item.run_job_id,
        _one_trial_job_payload(
            artifact.job_payload if item.evidence_policy == "full" else {},
            status=status,
        ),
        submitted_by=submission.submitted_by,
        credential_source=CredentialSource.UNKNOWN,
        resolve_task_by_digest=False,
        _trial_candidates=[candidate],
        model_catalogs=model_catalogs,
        catalog_cache=catalog_cache,
        _record_harbor_job_id=False,
        _task_id_overrides={artifact.source_trial_id: item.target.task.task_id},
    )
    if summary.n_trials != 1 or summary.n_quarantined:
        raise CliRunImportConflict("source trial could not be projected")
    if (
        status is RunStatus.SUCCEEDED
        and submission.status is RunStatus.FAILED
        and _scored_error(payload, artifact.trial_candidate.evidence)
    ):
        submission.status = status
        submission.terminal_status = status
        submission.last_error = None
        submission.failure_stage = None
        submission.failure_reason = None
        submission.failure_retryable = None
    await _set_one_trial_stats(
        session, item.run_job_id, submission.status, artifact.source_trial_id
    )


async def _create_analysis(
    session: AsyncSession, item: _PlannedTrial, principal: Principal
) -> None:
    artifact = item.artifact.analysis
    payload = _candidate_payload(artifact)
    status = _status(payload, evidence=artifact.trial_candidate.evidence)
    if status is not RunStatus.SUCCEEDED:
        raise CliRunImportConflict("selected analyzer trial did not succeed")
    session.add(
        _submission(
            job_id=item.analysis_job_id,
            kind=TRIAL_ANALYZE_KIND,
            task_id=item.target.task.task_id,
            payload=payload,
            principal=principal,
            status=status,
        )
    )
    await session.flush()
    analysis = TrialAnalysis(
        job_id=item.analysis_job_id,
        source_trial_id=item.artifact.source_trial_id,
        agent=artifact.agent,
        model=artifact.model,
    )
    session.add(analysis)
    await session.flush()
    await _ingest_analysis(session, item)
    session.add(
        CliJobImport(
            job_id=item.analysis_job_id,
            **_expected_analysis_record(artifact, item.target),
        )
    )
    await session.flush()


async def _ingest_analysis(session: AsyncSession, item: _PlannedTrial) -> None:
    """Project the retained analyzer trial and repair graded timeout failures."""
    artifact = item.artifact.analysis
    payload = _candidate_payload(artifact)
    status = _status(payload, evidence=artifact.trial_candidate.evidence)
    if status is not RunStatus.SUCCEEDED:
        raise CliRunImportConflict("selected analyzer trial did not succeed")
    submission = await session.get(JobSubmission, item.analysis_job_id)
    analysis = await session.get(TrialAnalysis, item.analysis_job_id)
    if submission is None or analysis is None:
        raise CliRunImportConflict("analysis projection is missing")
    recorded_at = analysis.result_recorded_at
    summary = await ingest_job_result(
        session,
        item.analysis_job_id,
        _one_trial_job_payload(
            artifact.job_payload if item.evidence_policy == "full" else {},
            status=status,
        ),
        submitted_by=submission.submitted_by,
        credential_source=CredentialSource.UNKNOWN,
        resolve_task_by_digest=False,
        _trial_candidates=[
            _admin_projection_candidate(
                artifact.trial_candidate, item.evidence_policy, "analysis"
            )
        ],
        _record_harbor_job_id=False,
    )
    if summary.n_trials != 1 or summary.n_quarantined:
        raise CliRunImportConflict("analysis trial could not be projected")
    if (
        status is RunStatus.SUCCEEDED
        and submission.status is RunStatus.FAILED
        and _scored_error(payload, artifact.trial_candidate.evidence)
    ):
        submission.status = status
        submission.terminal_status = status
        submission.last_error = None
        submission.failure_stage = None
        submission.failure_reason = None
        submission.failure_retryable = None
    await _set_one_trial_stats(
        session,
        item.analysis_job_id,
        submission.status,
        artifact.source_analysis_trial_id,
    )
    analysis.analysis_trial_id = artifact.source_analysis_trial_id
    report = (
        _scrubbed_report(artifact.report)
        if item.evidence_policy == "full"
        else numeric_analysis_report(artifact.report)
    )
    if analysis.report != report:
        analysis.report_digest = None
    analysis.report = report
    analysis.result_recorded_at = (
        recorded_at or _timestamp(payload.get("finished_at")) or datetime.now(UTC)
    )


def attach_stored_cli_artifacts(
    job: JobSubmission,
    trial: Trial,
    stored: StoredCliTrialArtifacts,
    *,
    previous_snapshot_files: dict[str, str] | None = None,
) -> bool:
    """Attach an immutable snapshot while retaining the trial-tree digest.
    The output path separately content-addresses the outer stored snapshot."""
    digest_changed = (
        trial.artifacts_digest is not None
        and trial.artifacts_digest != stored.trial_digest
    )
    current_snapshot_digest = (
        task_reference_digest(job.output_dir) if job.output_dir else None
    )
    snapshot_changed = (
        current_snapshot_digest is not None
        and current_snapshot_digest != stored.snapshot_digest
    )
    if digest_changed or snapshot_changed:
        legacy_outer_digest = trial.artifacts_digest == stored.snapshot_digest
        new_files = getattr(stored, "snapshot_files", None)
        aggregate_upgrade = _aggregate_details_only_upgrade(
            previous_snapshot_files,
            new_files,
            historical_aggregate_details=stored.historical_aggregate_details,
            historical_aggregate_payloads=stored.historical_aggregate_payloads or {},
        )
        if not legacy_outer_digest and not aggregate_upgrade:
            raise CliRunImportConflict("historical artifact snapshot changed")
    changed = False
    if trial.artifacts_digest != stored.trial_digest:
        trial.artifacts_digest = stored.trial_digest
        changed = True
    output_dir = str(stored.output_dir)
    if job.output_dir != output_dir:
        job.output_dir = output_dir
        changed = True
    return changed


def _aggregate_details_only_upgrade(
    old_files: dict[str, str] | None,
    new_files: dict[str, str] | None,
    *,
    historical_aggregate_details: frozenset[str],
    historical_aggregate_payloads: dict[str, str],
) -> bool:
    """Permit the one declared v1 snapshot repair and no other byte drift."""
    if old_files is None or new_files is None:
        return False
    added = set(new_files) - set(old_files)
    removed = set(old_files) - set(new_files)
    if removed:
        return _synthetic_sidecar_replaced(
            old_files, new_files, historical_aggregate_payloads, added, removed
        )
    if len(added) != 1:
        return False
    if any(new_files[name] != digest for name, digest in old_files.items()):
        return False
    [details_name] = added
    if not details_name.endswith("/verifier/reward-details.json"):
        return False
    return details_name in historical_aggregate_details


def _synthetic_sidecar_replaced(
    old_files: dict[str, str],
    new_files: dict[str, str],
    new_payloads: dict[str, str],
    added: set[str],
    removed: set[str],
) -> bool:
    """The second declared repair: a synthetic sidecar gives way to a registered
    details file, and the sidecar's old bytes still reconstruct from result.json."""
    if len(removed) != 1:
        return False
    [sidecar] = removed
    suffix = "verifier/reward-details.json"
    if not sidecar.endswith("/" + suffix):
        return False
    prefix = sidecar[: -len(suffix)]
    registered = {
        f"{prefix}verifier/{row.filename}"
        for row in VERIFIER_DETAIL_FORMATS
        if row.filename != "reward-details.json"
    }
    # The full-evidence copy already carried the grader's own file, so the
    # registered details file is usually present on both sides, not added.
    if not added <= registered or not any(name in new_files for name in registered):
        return False
    if any(
        new_files[name] != digest
        for name, digest in old_files.items()
        if name != sidecar
    ):
        return False
    payload = new_payloads.get(prefix)
    if payload is None:
        return False
    return hashlib.sha256(payload.encode()).hexdigest() == old_files[sidecar]


async def _recover_snapshot_files(
    output_dir: str | None, *, storage: ObjectStorage
) -> dict[str, str] | None:
    """The previous snapshot's files and their sha256 hex digests, read from its
    stored manifest alone; None when there is none or it cannot be read."""
    digest = task_reference_digest(output_dir) if output_dir else None
    if digest is None:
        return None
    try:
        raw = await read_layer_manifest(storage, digest)
        entries = await asyncio.to_thread(decode_layer_manifest, raw)
    except Exception:  # noqa: BLE001 -- an unreadable snapshot only blocks a change
        logger.warning("previous CLI snapshot manifest unreadable", exc_info=True)
        return None
    return {
        entry.path: entry.digest.removeprefix("sha256:")
        for entry in entries
        if not entry.directory and entry.digest is not None
    }


@dataclass(frozen=True, slots=True)
class _RecordedSnapshot:
    """What a job's row named before the upload; empty for a job not yet imported."""

    output_dir: str | None = None
    projection: dict | None = None


@dataclass(frozen=True, slots=True)
class _StoredEvidence:
    """One uploaded snapshot, with the recorded one it may replace."""

    stored: StoredCliTrialArtifacts
    recorded: _RecordedSnapshot
    previous_snapshot_files: dict[str, str] | None


async def _recorded_snapshots(
    session: AsyncSession, planned: list[_PlannedTrial]
) -> dict[UUID, _RecordedSnapshot]:
    """The snapshot each planned job's row names now, by job ID."""
    recorded: dict[UUID, _RecordedSnapshot] = {}
    for item in planned:
        for job_id in (item.run_job_id, item.analysis_job_id):
            job = await session.get(JobSubmission, job_id)
            recorded[job_id] = (
                _RecordedSnapshot()
                if job is None
                else _RecordedSnapshot(
                    job.output_dir, (job.harbor_job_config or {}).get(PROJECTION_KEY)
                )
            )
    return recorded


async def _store_artifacts(
    *,
    job_id: UUID,
    trial_id: UUID,
    trial_name: str,
    source_job_dir: Path,
    source_trial_dir: Path,
    recorded: _RecordedSnapshot,
    evidence_policy: EvidencePolicy = "full",
    private_storage: ObjectStorage | None = None,
    evidence_role: EvidenceRole | None = None,
    agent_name: str | None = None,
    analysis_report: dict | None = None,
    source_analysis_report_path: Path | None = None,
    expected_analysis_report_digest: str | None = None,
    expected_trial_digest: str | None = None,
    expected_job_digest: str | None = None,
    expected_trajectory_digest: str | None = None,
    before_upload: Callable[[], None] | None = None,
    storage: ObjectStorage,
    snapshot_root: Path,
    max_snapshot_bytes: int = DEFAULT_ARTIFACT_SNAPSHOT_MAX_BYTES,
    max_snapshot_files: int = DEFAULT_ARTIFACT_SNAPSHOT_MAX_FILES,
) -> _StoredEvidence:
    """Upload one trial's evidence; it takes no session, so none can be held open."""
    try:
        previous_snapshot_files = await _recover_snapshot_files(
            recorded.output_dir, storage=storage
        )
        stored = await store_cli_trial_artifacts(
            storage,
            snapshot_root,
            projected_job_id=job_id,
            trial_name=trial_name,
            source_job_dir=source_job_dir,
            source_trial_dir=source_trial_dir,
            evidence_policy=evidence_policy,
            private_storage=private_storage,
            evidence_role=evidence_role,
            agent_name=agent_name,
            analysis_report=analysis_report,
            source_analysis_report_path=source_analysis_report_path,
            expected_analysis_report_digest=expected_analysis_report_digest,
            expected_trial_digest=expected_trial_digest,
            expected_job_digest=expected_job_digest,
            expected_trajectory_digest=expected_trajectory_digest,
            before_upload=before_upload,
            expected_projection=recorded.projection
            if evidence_policy != "full"
            else None,
            max_snapshot_bytes=max_snapshot_bytes,
            max_snapshot_files=max_snapshot_files,
        )
    except CliRunImportConflict:
        raise
    except (
        GoogleAPIError,
        GoogleAuthError,
        EOFError,
        OSError,
        tarfile.TarError,
        ValueError,
    ) as exc:
        raise CliRunArtifactError(
            f"artifact preservation failed for trial {trial_id}: {exc}"
        ) from exc
    return _StoredEvidence(stored, recorded, previous_snapshot_files)


async def _attach_artifacts(
    session: AsyncSession,
    *,
    job_id: UUID,
    trial_id: UUID,
    evidence: _StoredEvidence,
    evidence_role: EvidenceRole | None = None,
) -> bool:
    """Record an uploaded snapshot on its projected job and trial rows."""
    job = await session.get(JobSubmission, job_id)
    trial = await session.get(Trial, trial_id)
    if job is None or trial is None:
        raise CliRunImportConflict("projected artifact owner is incomplete")
    stored = evidence.stored
    if stored.evidence_policy != "full":
        metadata = {
            "policy": stored.evidence_policy,
            "role": evidence_role,
            "private_snapshot_digest": stored.private_snapshot_digest,
            "private_storage_scope": stored.private_storage_scope,
            "public_snapshot_digest": stored.snapshot_digest,
        }
        previous = (job.harbor_job_config or {}).get(PROJECTION_KEY)
        if isinstance(previous, dict) and "private_storage_scope" not in previous:
            metadata.pop("private_storage_scope")
        if previous is not None and previous != metadata:
            raise CliRunImportConflict(
                "historical evidence projection provenance changed"
            )
    # The recovered files describe only the snapshot the row named before the upload.
    # A row another importer wrote meanwhile keeps its snapshot, and different evidence
    # is a conflict: test_run_imported_by_another_importer_during_the_upload.
    unmoved = job.output_dir == evidence.recorded.output_dir
    changed = attach_stored_cli_artifacts(
        job,
        trial,
        stored,
        previous_snapshot_files=evidence.previous_snapshot_files if unmoved else None,
    )
    if stored.evidence_policy != "full" and previous is None:
        job.harbor_job_config = {**job.harbor_job_config, PROJECTION_KEY: metadata}
        changed = True
    await session.flush()
    return changed


async def _store_planned_evidence(
    planned: list[_PlannedTrial],
    recorded: dict[UUID, _RecordedSnapshot],
    **options: Any,
) -> dict[UUID, _StoredEvidence]:
    """Upload every planned run's and analysis's evidence, by projected job ID."""
    evidence: dict[UUID, _StoredEvidence] = {}
    for item in planned:
        run, analysis = item.artifact, item.artifact.analysis
        evidence[item.run_job_id] = await _store_artifacts(
            job_id=item.run_job_id,
            trial_id=run.source_trial_id,
            trial_name=run.trial_name,
            source_job_dir=run.source_job_dir,
            source_trial_dir=run.source_trial_dir,
            recorded=recorded[item.run_job_id],
            evidence_policy=item.evidence_policy,
            evidence_role="real_agent",
            expected_trial_digest=run.trial_digest,
            expected_job_digest=run.job_digest,
            expected_trajectory_digest=_validate_typed_call_source(
                run, validate_batch=False
            ),
            before_upload=_batch_pre_upload_validation(run),
            agent_name=_safe_job_config(_candidate_payload(run))["agents"][0]["name"],
            **options,
        )
        evidence[item.analysis_job_id] = await _store_artifacts(
            job_id=item.analysis_job_id,
            trial_id=analysis.source_analysis_trial_id,
            trial_name=str(_candidate_payload(analysis).get("trial_name") or ""),
            source_job_dir=analysis.source_job_dir,
            source_trial_dir=analysis.source_trial_dir,
            recorded=recorded[item.analysis_job_id],
            evidence_policy=item.evidence_policy,
            evidence_role="analysis",
            expected_trial_digest=analysis.trial_digest,
            expected_job_digest=analysis.job_digest,
            expected_trajectory_digest=_validate_typed_call_source(
                analysis, validate_batch=False
            ),
            before_upload=_batch_pre_upload_validation(analysis),
            analysis_report=analysis.report,
            source_analysis_report_path=analysis.source_report_path,
            expected_analysis_report_digest=analysis.report_digest,
            **options,
        )
    return evidence


async def apply_cli_run_import(
    sessions: Callable[[], AbstractAsyncContextManager[AsyncSession]],
    inventory: DatasetRunInventory,
    principal: Principal,
    *,
    storage: ObjectStorage,
    snapshot_root: Path,
    evidence_policy: EvidencePolicy | None = None,
    private_storage: ObjectStorage | None = None,
    max_snapshot_bytes: int = DEFAULT_ARTIFACT_SNAPSHOT_MAX_BYTES,
    max_snapshot_files: int = DEFAULT_ARTIFACT_SNAPSHOT_MAX_FILES,
    model_catalogs: ModelCatalogService | None = None,
) -> CliRunImportReport:
    """Plan one dataset, upload its evidence with no session open, then write its rows
    in one transaction that *sessions* commits or rolls back."""
    evidence_policy = _resolve_evidence_policy(inventory, evidence_policy)
    async with sessions() as session:
        planned, _, publication_dataset_id, _ = await _plan(
            session, inventory, evidence_policy=evidence_policy
        )
        recorded = await _recorded_snapshots(session, planned)
    evidence = await _store_planned_evidence(
        planned,
        recorded,
        private_storage=private_storage,
        storage=storage,
        snapshot_root=snapshot_root,
        max_snapshot_bytes=max_snapshot_bytes,
        max_snapshot_files=max_snapshot_files,
    )
    async with sessions() as session:
        return await _write_cli_run_import(
            session,
            # A publication made during the upload must not move the planned runs.
            replace(inventory, publication_dataset_id=publication_dataset_id),
            principal,
            evidence,
            evidence_policy=evidence_policy,
            model_catalogs=model_catalogs,
        )


async def _write_cli_run_import(
    session: AsyncSession,
    inventory: DatasetRunInventory,
    principal: Principal,
    evidence: dict[UUID, _StoredEvidence],
    *,
    evidence_policy: EvidencePolicy,
    model_catalogs: ModelCatalogService | None,
) -> CliRunImportReport:
    """Write one dataset's rows from uploaded evidence, planned again as rows may
    have changed during the upload."""
    planned, already_present, publication_dataset_id, skipped = await _plan(
        session, inventory, evidence_policy=evidence_policy, check_sources=False
    )
    if any(
        job_id not in evidence
        for item in planned
        for job_id in (item.run_job_id, item.analysis_job_id)
    ):
        raise CliRunImportConflict(
            "the import plan changed during the upload; run the import again"
        )
    created_runs = 0
    created_analyses = 0
    artifact_snapshots_attached = 0
    async with session.begin_nested():
        pending_payloads = [
            payload
            for item in planned
            for payload, exists in (
                (_candidate_payload(item.artifact), item.run_exists),
                (_candidate_payload(item.artifact.analysis), item.analysis_exists),
            )
            if not exists
        ]
        await prelock_trial_identities(session, pending_payloads)
        catalog_cache = RetainedPricingCache()
        for item in planned:
            if not item.run_exists:
                await _create_run(
                    session, item, principal, model_catalogs, catalog_cache
                )
                created_runs += 1
            else:
                await _ingest_run(session, item, model_catalogs, catalog_cache)
            artifact_snapshots_attached += int(
                await _attach_artifacts(
                    session,
                    job_id=item.run_job_id,
                    trial_id=item.artifact.source_trial_id,
                    evidence=evidence[item.run_job_id],
                    evidence_role="real_agent",
                )
            )
            if not item.analysis_exists:
                await _create_analysis(session, item, principal)
                created_analyses += 1
            else:
                await _ingest_analysis(session, item)
            artifact_snapshots_attached += int(
                await _attach_artifacts(
                    session,
                    job_id=item.analysis_job_id,
                    trial_id=item.artifact.analysis.source_analysis_trial_id,
                    evidence=evidence[item.analysis_job_id],
                    evidence_role="analysis",
                )
            )
    if planned:
        from ge_api.services.canonical_task_counts import (
            lock_canonical_members,
            refresh_canonical_task_counts,
        )
        from ge_api.services.publication_ranking import refresh_publication_run_counts
        from ge_api.services.score_projection import project_then_mark

        imported_families = [
            (item.target.task.org, item.target.task.name) for item in planned
        ]
        dataset_scope = [publication_dataset_id] if publication_dataset_id else ()
        await lock_canonical_members(
            session, families=imported_families, dataset_ids=dataset_scope
        )

        async def _refresh_counts() -> None:
            """Refresh stored publication and task counts after queued scores settle."""
            await refresh_publication_run_counts(
                session,
                families=imported_families,
                dataset_ids=dataset_scope,
            )
            await refresh_canonical_task_counts(
                session,
                families=imported_families,
                dataset_ids=dataset_scope,
            )

        await project_then_mark(session, _refresh_counts)
    observed = (
        await _observed_count(session, publication_dataset_id)
        if publication_dataset_id
        else 0
    )
    return _report(
        inventory,
        dry_run=False,
        planned=planned,
        already_present=already_present,
        created_runs=created_runs,
        created_analyses=created_analyses,
        artifact_snapshots_attached=artifact_snapshots_attached,
        observed_task_run_count=observed,
        skipped=skipped,
    )


__all__ = [
    "CLI_IMPORT_NAMESPACE",
    "IMPORTER_VERSION",
    "CanonicalTarget",
    "CliRunArtifactError",
    "CliRunImportConflict",
    "CliRunImportIssue",
    "CliRunImportReport",
    "attach_stored_cli_artifacts",
    "apply_cli_run_import",
    "plan_cli_run_import",
    "projected_job_id",
    "resolve_canonical_target",
]
