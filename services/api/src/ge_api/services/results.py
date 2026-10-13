"""Results ingestion: Harbor's `JobResult` -> category A tables (SPEC 8.7 item 3).

This module reads Harbor's output and writes it down. That is the whole
contract, and the discipline it implies is worth stating plainly:

**Nothing here computes a metric.** Not pass@k -- Harbor computes it in
`utils/pass_at_k.py` and it arrives inside `JobStats`, where it stays. Not
reward aggregation -- rewardkit does that and emits the result. Not success
rates. If a number can be derived from what Harbor already sent, deriving it
here creates a second answer that will eventually disagree with theirs, and the
customer will be reading both (D11, SPEC 8.7).

The one aggregation performed is token and cost totals, and it is a
transcription of `TrialResult.compute_token_cost_totals()` rather than a
judgement of our own: single-step trials carry one `AgentContext`, multi-step
trials carry one per step, and the totals are the sum. Harbor's semantics are
preserved exactly, `n_input_tokens` included -- that is total input *including*
cache, not input minus cache.

**Ingest is idempotent.** `trials.trial_id` is Harbor's own `TrialResult.id`,
so re-reading a `result.json` after a crash upserts the same rows rather than
double-counting. That property is what makes at-least-once delivery safe, and
at-least-once is the only guarantee that survives a hard kill.

**Trials are read off disk, not out of the job document.** Verified against a
real `harbor run`: the persisted job `result.json` carries `id`, `stats`, and
the trial counts, and **omits `trial_results` entirely** -- each trial is
written to `<job_dir>/<trial_name>/result.json` beside its own `lock.json`.
Trusting the in-memory `JobResult` shape would ingest a job with zero trials and
report success, which is exactly what happened before this was fixed.

**The join key is the lock digest, not `task_checksum`.** Harbor emits three
different hashes for one task directory and only one of them is the durable
content digest:

    lock.json  task.digest      sha256:b7dd55d0...   durable; == our tasks.digest
    result.json task_checksum   000d03d9...          deprecated dirhash, bare hex
    (ours)     archive_digest   d656a0b4...          the tar.gz we store

`task_checksum` is `Task.checksum`, which Harbor has marked deprecated in favour
of `TrialLock.task.digest`. Joining on it would silently never match.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import math
import os
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime
from itertools import islice
from pathlib import Path, PurePath, PurePosixPath
from typing import Any, cast
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONPATH
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    UNKNOWN_PROVIDER,
    Agent,
    CostAttribution,
    DraftQualityCheckRun,
    Job,
    JobCredential,
    JobEnv,
    JobGatewayRoute,
    JobSubmission,
    Model,
    Trial,
    TrialCriterionResult,
    TrialReward,
    UserCredential,
)
from ge_api.services.evaluation_config import (
    JUDGE_ENV_NAMES,
    PUBLIC_REASONING_EFFORTS,
    RETAINED_REASONING_EFFORTS_KEY,
    evaluation_config,
    judge_credential_exposed_to_agent,
    judge_model_exposed_to_agent,
)
from ge_api.services.evaluation_config_lineage import (
    FrozenCompaction,
    ModelParameters,
    route_frozen_compaction,
    route_model_parameters,
    source_agent_quantization,
)
from ge_api.services.retained_metrics import estimate_retained_cost
from ge_api.services.run_outputs import StoredTree
from ge_api.services.transcript_projection import record_projection
from ge_api.services.trial_artifacts import (
    ProjectedTranscriptRead,
    project_oversized_transcript,
    projection_eligible,
)
from ge_api.services.trial_policy import timeout_grade_evidence
from ge_core.adapters.model_catalogs import ModelCatalogService
from ge_core.bundle import task_reference_digest
from ge_core.harbor.attempt_outcome import (
    ATTEMPT_FAILURE_KEY,
    ATTEMPT_OUTCOME_KEY,
    SCORE_REASON_KEY,
    TIMEOUT_ZERO_KEY,
    AttemptFailure,
    classify_agent_phase,
    classify_agent_record,
    classify_grader_attestation,
    classify_score_reason,
    classify_verifier_phase,
    collect_agent_final_message,
    collect_agent_model_call_evidence,
    collect_verifier_stdout,
    graded_agent_timeout,
    timeout_zero_view,
    ungraded_agent_timeout,
)
from ge_core.harbor.batch_evidence import (
    PhaseTree,
    agent_phase_result,
    agent_phase_trial_dir,
    agent_phase_window,
    batch_job_dir,
    inspect_batch_runs,
    read_batch_handle,
)
from ge_core.harbor.evidence import (
    UNPROVEN_EVIDENCE_REASONS,
    EvidenceAuthority,
    EvidenceReason,
    FilesystemEvidence,
    inspect_completed_runs,
    reconcile_completed_runs,
    strip_reserved_fields,
)
from ge_core.harbor.harness_releases import (
    VersionCheck,
    check_reported_version,
    harness_release,
    pinned_version,
)
from ge_core.harbor.reward_details import (
    CriterionResult,
    InvalidRewardDetails,
    merge_reward_detail_document,
    parse_reward_details,
)
from ge_core.harbor.reward_dimensions import collect_reward_dimensions
from ge_core.harbor.reward_errors import (
    collect_reward_errors,
    invalid_reward_errors,
    normalize_reward_error_kind,
)
from ge_core.harbor.trajectory_metrics import (
    RETAINED_METRICS_KEY,
    combine_summaries,
    complete_metrics,
    cost_is_estimated,
    harness_estimate_total,
    summarize_trajectories,
    trajectory_metrics,
    with_recorded_job_cost,
)
from ge_core.harbor.verifier_details import (
    MAX_COMPANION_BYTES,
    InvalidVerifierDetails,
    collect_verifier_details,
    companion_patterns,
)
from ge_core.layer_manifest import LayerManifestError
from ge_core.models.credential import (
    CredentialProvider,
    CredentialRole,
    credential_source_for,
)
from ge_core.models.market import CredentialSource
from ge_core.models.model_shapes import SELF_HOSTED_MODEL_PREFIX
from ge_core.models.trial import CostMeasurementSource, RewardStatus
from ge_core.ports.gateway_route import GatewayUsage
from ge_core.ports.storage import ObjectStorage
from ge_core.scrubber import scrub as shape_scrub
from ge_core.scrubber import scrub_structure
from ge_core.task_tree import ManifestPath, TaskPath, load_manifest_tree

logger = logging.getLogger(__name__)

_MAX_ATIF_BYTES = 64 * 1024 * 1024
_MAX_RETAINED_SESSION_FILES = 1024
_MAX_RETAINED_STEP_ENTRIES = 1024
_AGENT_CREDENTIAL_PROVIDER_UNSET = object()
_JUDGE_CREDENTIAL_SOURCE_UNSET = object()
_JUDGE_CREDENTIAL_PROVIDER_UNSET = object()
_JUDGE_CREDENTIAL_EXPOSURE_UNSET = object()
_USES_GATEWAY_ROUTE_UNSET = object()
_JUDGE_MODEL_EXPOSURE_UNSET = object()


def _scrubbed(
    value: Any, scrub: Callable[[str], str], *, containing_key: str | None = None
) -> Any:
    """Compatibility name for the shared structured artifact scrubber."""
    return scrub_structure(value, scrub, containing_key=containing_key)


def _credential_source(declared: CredentialSource | None) -> CredentialSource:
    """Return the launch snapshot, failing closed when none was recorded."""
    return declared or CredentialSource.UNKNOWN


#: Fields of `JobStats` promoted to columns on `jobs`. Listed rather than
#: reflected so that a Harbor release adding a counter does not silently start
#: writing to a column we have not thought about.
_JOB_STAT_COLUMNS = (
    "n_completed_trials",
    "n_errored_trials",
    "n_running_trials",
    "n_pending_trials",
    "n_cancelled_trials",
    "n_retries",
    "n_input_tokens",
    "n_cache_tokens",
    "n_output_tokens",
    "cost_usd",
)
_EVIDENCE_AUTHORITY = "_ge_evidence_authority"
_GRADER_WINDOW = "_ge_grader_window"
#: 445: the agent VM streams under ITS trial's name; the ingested row is the grader's.
AGENT_TRIAL_NAME_KEY = "_ge_agent_trial_name"
_EVIDENCE_REASON = "_ge_evidence_reason"
#: What the gateway logged against the job's virtual key (166); job-scoped.
GATEWAY_USAGE_KEY = "_ge_gateway_usage"
_EVIDENCE_JOB_HMAC = "_ge_evidence_job_hmac_sha256"
_INVALID_EVIDENCE_REASONS = frozenset(
    {
        "agent_session_absence_unproven",
        "verifier_session_absence_unproven",
        "verifier_isolation_unproven",
        "verifier_resource_bounds_exceeded",
        "observation_failed",
        "isolation_unavailable",
        "artifact_identity_mismatch",
        "artifact_hmac_mismatch",
        "result_identity_mismatch",
        "lock_identity_mismatch",
        "harbor_job_identity_mismatch",
        "batch_handle_missing",
        "batch_phase_not_succeeded",
        "batch_output_digest_mismatch",
        "batch_shim_state_missing",
        "batch_source_trial_mismatch",
        "batch_task_digest_mismatch",
        "batch_grader_incomplete",
        "platform_job_identity_mismatch",
        "output_identity_mismatch",
        "child_exit_unproven",
        "receipt_reconciliation_failed",
        "receipt_bytes_conflict",
        "receipt_temp_conflict",
        "receipt_payload_conflict",
        "receipt_state_conflict",
    }
)


@dataclass(slots=True)
class QuarantinedTrial:
    """A parseable trial refused without exposing any untrusted field value."""

    trial_id: UUID | None
    reason: str


@dataclass(slots=True)
class IngestSummary:
    job_id: UUID
    n_trials: int
    n_rewards: int
    n_cost_records: int
    n_unreadable: int = 0
    quarantined: tuple[QuarantinedTrial, ...] = ()

    @property
    def n_quarantined(self) -> int:
        return len(self.quarantined)


def _reads_verifier_files(
    evidence: FilesystemEvidence, trial: Mapping[str, Any]
) -> bool:
    """Whether ingest reads a trial's verifier files: the classifier allowed them, or
    the task shares its verifier with the agent on purpose, so no isolation was owed."""
    # Review (Codex, PR 745): a shared verifier is read on purpose. The classifier
    # already sends that topology to the compatibility projection, sidecars allowed,
    # (`_declares_unsupported_topology`); this is the same answer for a run that
    # never reaches that branch because no lane writes attestation state.
    return evidence.sidecars_allowed or (
        evidence.reason in UNPROVEN_EVIDENCE_REASONS
        and trial.get("verifier_environment_mode") == "shared"
    )


@dataclass(slots=True)
class _RetainedSessionBudget:
    """Session-object reads remaining across one ingestion's metadata projection."""

    remaining_files: int
    remaining_bytes: int


@dataclass(frozen=True, slots=True)
class _TrialEvidence:
    """Platform-created candidate data that cannot arrive in Harbor mappings."""

    authority: EvidenceAuthority = "legacy_unverified"
    reason: EvidenceReason | None = None
    reward_details: Mapping[str, Any] | None = None
    reward_details_present: bool = False
    reward_errors: Mapping[str, Any] | None = None
    atif_final_metrics: Mapping[str, Any] | None = None
    retained_metrics: Mapping[str, Any] | None = None
    reasoning_efforts: tuple[str, ...] = ()
    #: The CLI's own resolved model name from `trajectory.json` (191).
    resolved_model_name: str | None = None
    #: The trajectory's ``agent.name`` and ``agent.version``, unvalidated.
    reported_agent_name: str | None = None
    reported_agent_version: str | None = None
    #: Last trajectory step text, bounded; detail for a failed attempt (166).
    agent_final_message: str | None = None
    #: Typed ATIF agent steps that prove a subscription CLI called its model.
    agent_model_calls: int | None = None
    #: Whether the phase tree or an explicit admin CLI import vouches for them.
    agent_model_calls_trusted: bool = False
    agent_model_calls_digest: str | None = None
    batch_phase_digests: tuple[str | None, str | None] | None = None
    #: Tail of the verifier's stdout; names a judge that could not grade (166).
    verifier_stdout: str | None = None
    #: The agent VM's own trial record when this is a regrade trial (166).
    agent_record: Mapping[str, Any] | None = None
    receipt_digest: str | None = None
    replay_payload_hmac: Callable[[object], str | None] | None = None
    #: Batch regrade trial's own window; the row carries the agent trial's.
    grader_window: Mapping[str, Any] | None = None
    agent_trial_name: str | None = None
    #: SN-U7b: the transcript re-fold, decided from the tree ingest holds.
    transcript_projection: ProjectedTranscriptRead | None = None
    transcript_projection_decided: bool = False


@dataclass(frozen=True, slots=True)
class _TrialCandidate:
    """One trial's `result.json` and the evidence read beside it."""

    result: object
    evidence: _TrialEvidence
    result_path: TaskPath | None = None


@dataclass(frozen=True, slots=True)
class _TrialReadBatch:
    candidates: list[_TrialCandidate]
    unreadable: int

    @property
    def trials(self) -> list[dict[str, Any]]:
        return [
            candidate.result
            for candidate in self.candidates
            if isinstance(candidate.result, dict)
        ]


def _quarantine_reason(exc: BaseException) -> str:
    """Return a stable, value-free category for an expected trial refusal."""
    message = str(exc)
    if message in {
        "unsupported absent evidence reason",
        "unsupported invalid evidence reason",
    }:
        return "invalid-evidence-authority"
    if "collide after credential redaction" in message:
        return "reward-dimension-collision"
    if "duplicate reward dimension" in message:
        return "reward-dimension-conflict"
    if "TrialResult has no id" in message or "TrialResult must be" in message:
        return "invalid-trial-identity"
    if "credential material" in message or "registered credential" in message:
        return "credential-bearing-identity"
    if "reward" in message:
        return "invalid-reward-evidence"
    return "invalid-trial-structure"


def _strip_job_payload(result: Mapping[str, Any]) -> dict[str, Any]:
    """Strip each root field independently so one excessive branch is contained."""
    payload: dict[str, Any] = {}
    for key, value in result.items():
        if key == "trial_results":
            continue
        try:
            sanitized = strip_reserved_fields({key: value})
        except (ValueError, RecursionError):
            logger.warning("omitting structurally excessive job result field")
            continue
        payload.update(cast(dict[str, Any], sanitized))
    return payload


def read_trial_results(output_dir: Path | str | None) -> list[dict[str, Any]]:
    """Every `TrialResult` Harbor wrote under a job's output directory.

    One `result.json` per trial subdirectory, each paired with a `lock.json`.
    The lock's `task.digest` is merged in under `_lock_task_digest` so the
    caller has the durable join key without re-reading the directory -- an
    underscore-prefixed key because it is ours, not Harbor's, and nothing should
    mistake it for a field of `TrialResult`.

    Unreadable files are skipped rather than fatal: one corrupt trial must not
    cost us the other four thousand.
    """
    return _read_trial_results(output_dir).trials


def _read_trial_results(
    output_dir: Path | ManifestPath | str | None,
    *,
    expected_platform_job_id: UUID | None = None,
    expected_harbor_job_id: UUID | None = None,
    _publish_receipt: bool = False,
    included_directories: frozenset[str] | None = None,
    task_trees: Mapping[str, TaskPath] | None = None,
    task_bundle_root: Path | None = None,
) -> _TrialReadBatch:
    """Read trials and retain an explicit count of files that could not parse."""
    if output_dir is None:
        return _TrialReadBatch([], 0)
    root: TaskPath = (
        output_dir if isinstance(output_dir, ManifestPath) else Path(output_dir)
    )
    if not root.is_dir():
        return _TrialReadBatch([], 0)
    parsed: list[tuple[TaskPath, dict[str, Any], UUID | None]] = []
    unreadable = 0
    result_paths: Iterable[TaskPath] = (
        (root / name / "result.json" for name in sorted(included_directories))
        if included_directories is not None
        else sorted(root.glob("*/result.json"))
    )
    for result_path in result_paths:
        try:
            raw_payload = json.loads(result_path.read_text())
        except (OSError, json.JSONDecodeError, RecursionError):
            logger.warning("skipping unreadable trial result at %s", result_path)
            unreadable += 1
            continue
        if not isinstance(raw_payload, dict):
            logger.warning("skipping non-object trial result at %s", result_path)
            unreadable += 1
            continue
        try:
            payload = cast(dict[str, Any], strip_reserved_fields(raw_payload))
        except (ValueError, RecursionError):
            logger.warning(
                "skipping structurally excessive trial result at %s", result_path
            )
            unreadable += 1
            continue
        parsed.append((result_path, payload, _uuid(payload.get("id"))))

    trial_ids = tuple(trial_id for _, _, trial_id in parsed)
    grader_windows: dict[TaskPath, dict[str, Any]] = {}
    batch_root = batch_job_dir(root)
    batch_tree = batch_root is not None
    batch_handle = read_batch_handle(batch_root) if batch_root is not None else None
    batch_phase_digests = (
        (batch_handle.agent.output_digest, batch_handle.grader.output_digest)
        if batch_handle is not None and batch_handle.grader is not None
        else None
    )
    if batch_tree:
        # A GCP Batch tree (121): its own conjunction, never the local one.
        # The regrade trial's window is the grading; report the agent run's.
        for result_path, payload, _ in parsed:
            window = agent_phase_window(result_path.parent)
            if window:
                grader_windows[result_path] = {
                    k: payload.get(k) for k in ("started_at", "finished_at")
                }
                payload.update(window)
        evidence_by_trial_id = inspect_batch_runs(
            root,
            expected_platform_job_id=expected_platform_job_id,
            trial_ids=trial_ids,
        )
    elif _publish_receipt and expected_platform_job_id is not None:
        assert isinstance(root, Path)  # a stored tree is always a batch tree
        evidence_by_trial_id = reconcile_completed_runs(
            root,
            expected_platform_job_id=expected_platform_job_id,
            expected_harbor_job_id=expected_harbor_job_id,
            trial_ids=trial_ids,
        )
    else:
        assert isinstance(root, Path)
        evidence_by_trial_id = inspect_completed_runs(
            root,
            expected_platform_job_id=expected_platform_job_id,
            expected_harbor_job_id=expected_harbor_job_id,
            trial_ids=trial_ids,
        )
    candidates: list[_TrialCandidate] = []
    session_budget = _RetainedSessionBudget(
        _MAX_RETAINED_SESSION_FILES, _MAX_ATIF_BYTES
    )
    for result_path, payload, trial_id in parsed:
        evidence = evidence_by_trial_id[trial_id]
        digest = _read_lock_digest(result_path.parent / "lock.json")
        if digest:
            payload["_lock_task_digest"] = digest
        reward_errors = None
        reward_details = None
        atif_final_metrics = None
        retained_metrics = None
        reasoning_efforts: tuple[str, ...] = ()
        resolved_model_name = None
        reported_agent = None
        agent_final_message = None
        agent_model_calls = None
        agent_model_calls_digest = None
        verifier_stdout = None
        transcript_projection = None
        projection_decided = False
        agent_record = agent_phase_result(result_path.parent) if batch_tree else None
        agent_trial = agent_phase_trial_dir(result_path.parent) if batch_tree else None
        verifier_files = _reads_verifier_files(evidence, payload)
        if verifier_files:
            try:
                reward_errors = collect_reward_errors(result_path.parent) or None
            except RecursionError:
                logger.warning("invalid reward errors at %s", result_path.parent)
                reward_errors = invalid_reward_errors()
            collected_details = _collect_reward_details(
                result_path.parent,
                task_trees=task_trees,
                task_bundle_root=task_bundle_root,
            )
            # An ordinary completed filesystem snapshot remains authoritative
            # even when no details file exists, so replay clears stale rows.
            reward_details = collected_details or {}
            retained_metrics, reasoning_efforts, trajectory_agent = (
                _collect_retained_agent_evidence(
                    agent_trial or result_path.parent, session_budget=session_budget
                )
            )
            atif_final_metrics = (
                complete_metrics(retained_metrics) if retained_metrics else None
            )
            resolved_model_name = _resolved_model_name(trajectory_agent)
            # A batch grader trial's trajectory is not the agent CLI's own.
            reported_agent = _reported_agent(trajectory_agent)
            agent_final_message = collect_agent_final_message(result_path.parent)
            model_call_trial = (
                agent_phase_trial_dir(result_path.parent)
                if agent_record is not None
                else result_path.parent
            )
            if model_call_trial is not None:
                agent_model_calls, agent_model_calls_digest = (
                    collect_agent_model_call_evidence(model_call_trial)
                )
            verifier_stdout = collect_verifier_stdout(result_path.parent)
            agent_info = payload.get("agent_info")
            harness = agent_info.get("name") if isinstance(agent_info, dict) else None
            if isinstance(harness, str) and projection_eligible(harness):
                # Parsed once here so no page view of this trial parses it again.
                source, stored = _projection_source(result_path.parent)
                transcript_projection = project_oversized_transcript(
                    source, harness, stored
                )
                projection_decided = True
        elif evidence.reason == "batch_grader_incomplete":
            # Diagnosis only: names why the judge did not score; never a score.
            verifier_stdout = collect_verifier_stdout(result_path.parent)
        candidates.append(
            _TrialCandidate(
                result=payload,
                evidence=_TrialEvidence(
                    authority=evidence.authority,
                    reason=evidence.reason,
                    reward_details=reward_details,
                    reward_details_present=verifier_files,
                    reward_errors=reward_errors,
                    atif_final_metrics=atif_final_metrics,
                    retained_metrics=retained_metrics,
                    reasoning_efforts=reasoning_efforts,
                    resolved_model_name=resolved_model_name,
                    reported_agent_name=reported_agent[0] if reported_agent else None,
                    # No digest binding: the trial's own trajectory, which a CLI
                    # import reaches only past the admin boundary that matched its
                    # job, trial and task digest; it feeds an informational verdict,
                    # never grading, spend or access.
                    reported_agent_version=reported_agent[1]
                    if reported_agent
                    else None,
                    agent_final_message=agent_final_message,
                    agent_model_calls=agent_model_calls,
                    agent_model_calls_digest=agent_model_calls_digest,
                    batch_phase_digests=batch_phase_digests,
                    agent_model_calls_trusted=(evidence.authority == "batch_attested"),
                    verifier_stdout=verifier_stdout,
                    agent_record=agent_record,
                    receipt_digest=evidence.receipt_digest,
                    grader_window=grader_windows.get(result_path),
                    agent_trial_name=agent_trial.name if agent_trial else None,
                    transcript_projection=transcript_projection,
                    transcript_projection_decided=projection_decided,
                    replay_payload_hmac=(
                        evidence.protected_payload_hmac
                        if evidence.replay_protected
                        else None
                    ),
                ),
                result_path=result_path,
            )
        )
    return _TrialReadBatch(candidates, unreadable)


async def _task_trees(
    session: AsyncSession, job_id: UUID, storage: ObjectStorage | None
) -> dict[str, TaskPath]:
    """Each task the job names by digest, read from its stored manifest with only
    the verifier companions fetched (SN-U11); a task that cannot be read is absent."""
    job = await session.get(JobSubmission, job_id) if storage is not None else None
    if job is None or storage is None:
        return {}
    trees: dict[str, TaskPath] = {}
    patterns = companion_patterns()
    for task in job.harbor_job_config.get("tasks") or []:
        path = task.get("path") if isinstance(task, Mapping) else None
        digest = task_reference_digest(path) if isinstance(path, str) else None
        if digest is None or digest in trees:
            continue
        try:
            tree = await load_manifest_tree(
                storage,
                digest,
                patterns,
                caps=dict.fromkeys(patterns, MAX_COMPANION_BYTES),
            )
        except (OSError, ValueError, LayerManifestError) as exc:
            logger.warning("task %s unreadable for details: %s", digest, exc)
            continue
        trees[digest] = tree.root
    return trees


def _task_dir(
    trial_dir: TaskPath,
    task_trees: Mapping[str, TaskPath],
    task_bundle_root: Path | None,
) -> TaskPath | None:
    """The trial's task: one of the job's own stored tasks, or a directory under a
    root the caller names; the trial's recorded path only picks among them."""
    try:
        config = json.loads((trial_dir / "config.json").read_text())
        name = Path(config["task"]["path"]).name
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return None
    digest = task_reference_digest(name)
    if digest is not None and digest in task_trees:
        return task_trees[digest]
    root = task_bundle_root
    if root is None or name in {"", ".", ".."}:
        return None
    # Resolved containment: a symlinked bundle must not lead out of our root.
    try:
        bundle = (root / name).resolve(strict=True)
        contained = bundle.is_dir() and bundle.parent == root.resolve(strict=True)
    except OSError:
        return None
    return bundle if contained else None


def _collect_reward_details[P: TaskPath](
    trial_dir: P,
    *,
    task_trees: Mapping[str, TaskPath] | None = None,
    task_bundle_root: Path | None = None,
    task_tree: TaskPath | None = None,
) -> dict[str, Any] | None:
    """Read root and step details, in any registered format, by TrialReward's names."""
    verifiers = [
        trial_dir / "verifier",
        *sorted(path for path in trial_dir.glob("steps/*/verifier") if path.is_dir()),
    ]
    task_dir = (
        task_tree
        if task_tree is not None
        else _task_dir(trial_dir, task_trees or {}, task_bundle_root)
    )
    found = False
    collected: dict[str, Any] = {}
    for verifier in verifiers:
        prefix = None if verifier.parent == trial_dir else verifier.parent.name
        companion_root = (
            task_dir / "steps" / prefix if task_dir is not None and prefix else task_dir
        )
        try:
            document = collect_verifier_details(verifier, task_dir=companion_root)
        except InvalidVerifierDetails:
            logger.warning("invalid verifier details at %s", verifier)
            return {}
        if document is None:
            continue
        found = True
        try:
            merge_reward_detail_document(collected, document, prefix)
        except InvalidRewardDetails:
            logger.warning("invalid reward dimensions at %s", verifier)
            return {}
    return collected if found else None


def _run_scrubbed_projection(
    projected: ProjectedTranscriptRead | None, scrub: Callable[[str], str]
) -> ProjectedTranscriptRead | None:
    """The projection with this run's registered credentials masked too."""
    if projected is None:
        return None
    scrubbed = _scrubbed(projected.model_dump(mode="json"), scrub)
    if not isinstance(scrubbed, dict):
        return None
    return ProjectedTranscriptRead.model_validate(scrubbed)


def _projection_source(trial_dir: TaskPath) -> tuple[PurePath, StoredTree | None]:
    """Where `project_oversized_transcript` reads a trial: its disk path, or, for a
    remote trial (SN-U11), its path inside the phase's stored tree."""
    if isinstance(trial_dir, ManifestPath) and isinstance(trial_dir.tree, PhaseTree):
        job, phase, *rest = trial_dir.parts
        storage, _digest, entries = trial_dir.tree.phases[f"{job}/{phase}"]
        stored = StoredTree(storage, {entry.path: entry for entry in entries}, None)
        return PurePosixPath(*rest), stored
    assert isinstance(trial_dir, Path)
    return trial_dir, None


def _step_entries(trial_dir: TaskPath) -> Iterator[TaskPath]:
    """Stream immediate step entries without glob's unbounded sorting."""
    steps = trial_dir / "steps"
    if isinstance(steps, ManifestPath):
        prefix = steps.as_posix().lstrip("/") + "/"
        for entry in steps.tree.entries:
            if entry.path.startswith(prefix):
                name = entry.path[len(prefix) :]
                if name and "/" not in name:
                    yield steps / name
        return
    assert isinstance(steps, Path)
    try:
        with os.scandir(steps) as entries:
            for disk_entry in entries:
                yield steps / disk_entry.name
    except (FileNotFoundError, NotADirectoryError):
        return


def _agent_directories(trial_dir: TaskPath) -> list[TaskPath]:
    """Bound expected step agents before choosing a single root fallback."""
    entries = list(islice(_step_entries(trial_dir), _MAX_RETAINED_STEP_ENTRIES + 1))
    if len(entries) > _MAX_RETAINED_STEP_ENTRIES:
        return []
    steps = [path for path in sorted(entries) if path.is_dir()]
    if steps:
        return [step / "agent" for step in steps]
    root = trial_dir / "agent"
    return [root] if root.is_dir() else []


def _atif_document(agent_dir: TaskPath) -> Mapping[str, Any] | None:
    """Read one bounded retained trajectory without trusting its shape."""
    path = agent_dir / "trajectory.json"
    try:
        if not path.is_file() or path.stat().st_size > _MAX_ATIF_BYTES:
            return None
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        return None
    return document if isinstance(document, Mapping) else None


def _atif_documents(agents: list[TaskPath]) -> Iterator[Mapping[str, Any] | None]:
    """Bound all retained step trajectories before parsing any of their payloads."""
    remaining = _MAX_ATIF_BYTES
    for agent in agents:
        path = agent / "trajectory.json"
        try:
            if path.is_file():
                remaining -= path.stat().st_size
        except OSError:
            continue
        if remaining < 0:
            yield from (None for _agent in agents)
            return
    for agent in agents:
        yield _atif_document(agent)


def _session_metrics(
    agent_dir: TaskPath,
    paths: list[TaskPath] | None = None,
    *,
    session_budget: _RetainedSessionBudget | None = None,
    efforts: set[str] | None = None,
) -> dict[str, Any]:
    """Read cumulative usage and explicit effort within the shared budget."""
    budget = (
        session_budget
        if session_budget is not None
        else _RetainedSessionBudget(_MAX_RETAINED_SESSION_FILES, _MAX_ATIF_BYTES)
    )
    if budget.remaining_files <= 0 or budget.remaining_bytes <= 0:
        return {}
    if paths is None:
        paths = list(
            islice(agent_dir.glob("sessions/**/*.jsonl"), budget.remaining_files + 1)
        )
    if len(paths) > budget.remaining_files:
        budget.remaining_files = 0
        return {}
    budget.remaining_files -= len(paths)
    sessions: dict[str, dict[str, Any]] = {}
    invalid_usage = False
    for path in sorted(paths):
        latest = None
        session_id = path.name
        try:
            size = path.stat().st_size
            if size > budget.remaining_bytes:
                budget.remaining_bytes = 0
                invalid_usage = True
                break
            budget.remaining_bytes -= size
            with path.open(encoding="utf-8") as session:
                for line in session:
                    try:
                        event = json.loads(line)
                    except (json.JSONDecodeError, RecursionError):
                        invalid_usage = True
                        continue
                    payload = (
                        event.get("payload") if isinstance(event, Mapping) else None
                    )
                    if not isinstance(payload, Mapping):
                        continue
                    if event.get("type") == "session_meta" and isinstance(
                        payload.get("id"), str
                    ):
                        session_id = payload["id"]
                    if efforts is not None and event.get("type") == "turn_context":
                        value = payload.get("effort")
                        if isinstance(value, str) and value in PUBLIC_REASONING_EFFORTS:
                            efforts.add(value)
                    info = (
                        payload.get("info")
                        if payload.get("type") == "token_count"
                        else None
                    )
                    usage = (
                        info.get("total_token_usage")
                        if isinstance(info, Mapping)
                        else None
                    )
                    if isinstance(usage, Mapping):
                        latest = dict(usage)
        except (OSError, UnicodeDecodeError):
            invalid_usage = True
            continue
        if latest is not None:
            previous = sessions.get(session_id)
            if previous is None or (atif_count(latest, "input_tokens") or 0) >= (
                atif_count(previous, "input_tokens") or 0
            ):
                sessions[session_id] = latest
    if invalid_usage:
        return {}
    totals = list(sessions.values())
    result: dict[str, Any] = {}
    for output, source in (
        ("total_prompt_tokens", "input_tokens"),
        ("total_cached_tokens", "cached_input_tokens"),
        ("total_completion_tokens", "output_tokens"),
    ):
        values = [atif_count(usage, source) for usage in totals]
        if values and all(value is not None for value in values):
            result[output] = sum(value for value in values if value is not None)
    writes = [atif_count(usage, "cache_write_input_tokens") for usage in totals]
    if writes and all(value is not None for value in writes):
        result["extra"] = {
            "total_cache_write_input_tokens": sum(
                value for value in writes if value is not None
            )
        }
    return result


def _collect_agent_metadata(
    agents: list[TaskPath],
    documents: Iterable[Mapping[str, Any] | None],
    *,
    session_budget: _RetainedSessionBudget | None = None,
) -> tuple[dict[str, Any] | None, tuple[str, ...], Mapping[str, Any] | None]:
    """Stream bounded files into usage, effort and agent projections."""
    budget = (
        session_budget
        if session_budget is not None
        else _RetainedSessionBudget(_MAX_RETAINED_SESSION_FILES, _MAX_ATIF_BYTES)
    )
    efforts: set[str] = set()
    projections: list[Mapping[str, Any] | None] = []
    metrics: list[dict[str, Any]] = []
    for path, document in zip(agents, documents, strict=True):
        measured = trajectory_metrics(document)
        agent = document.get("agent") if document is not None else None
        projections.append({"agent": agent} if document is not None else None)
        if isinstance(agent, Mapping):
            extra = agent.get("extra")
            effort = (
                extra.get("reasoning_effort") if isinstance(extra, Mapping) else None
            )
            if isinstance(effort, str) and effort in PUBLIC_REASONING_EFFORTS:
                efforts.add(effort)
            if agent.get("name") == "codex":
                usage = _session_metrics(path, session_budget=budget, efforts=efforts)
                for field, value in usage.items():
                    if field == "extra":
                        measured["extra"] = {
                            **value,
                            **(
                                measured["extra"]
                                if isinstance(measured.get("extra"), Mapping)
                                else {}
                            ),
                        }
                    elif atif_count(measured, field) is None:
                        measured[field] = value
        metrics.append(measured)
    if not agents:
        return None, (), None
    summary = summarize_trajectories(projections, metrics)
    summary["trajectories"] = [
        {
            "name": path.parent.name,
            "model_name": agent.get("model_name")
            if isinstance(agent := (projection or {}).get("agent"), Mapping)
            else None,
            "metrics": measured,
        }
        for path, projection, measured in zip(agents, projections, metrics, strict=True)
    ]
    return (
        summary,
        tuple(sorted(efforts)),
        _consistent_trajectory_agent(
            [(projection or {}).get("agent") for projection in projections]
        ),
    )


def _collect_retained_agent_evidence(
    trial_dir: TaskPath, *, session_budget: _RetainedSessionBudget | None = None
) -> tuple[dict[str, Any] | None, tuple[str, ...], Mapping[str, Any] | None]:
    """Enumerate each expected agent once for ingestion's retained projections."""
    agents = _agent_directories(trial_dir)
    return _collect_agent_metadata(
        agents, _atif_documents(agents), session_budget=session_budget
    )


def collect_retained_agent_metrics(trial_dir: TaskPath) -> dict[str, Any] | None:
    """Collect all expected trajectories with honest per-field coverage."""
    return _collect_retained_agent_evidence(trial_dir)[0]


def collect_atif_final_metrics(trial_dir: TaskPath) -> dict[str, Any] | None:
    """Sum a metric only when every expected agent trajectory supplies it."""
    summary = collect_retained_agent_metrics(trial_dir)
    return complete_metrics(summary) or None if summary else None


def collect_reasoning_efforts(trial_dir: TaskPath) -> tuple[str, ...]:
    """Read explicit ATIF effort or Codex turn-context effort, never a default."""
    return _collect_retained_agent_evidence(trial_dir)[1]


def collect_retained_agent_metadata(
    trial_dir: TaskPath, *, session_budget: _RetainedSessionBudget | None = None
) -> tuple[dict[str, Any] | None, tuple[str, ...]]:
    """Read each bounded trajectory once for ingestion's metrics and effort."""
    summary, efforts, _agent = _collect_retained_agent_evidence(
        trial_dir, session_budget=session_budget
    )
    return (complete_metrics(summary) or None if summary else None), efforts


def _collect_reasoning_efforts(
    agents: list[TaskPath],
    documents: Iterable[Mapping[str, Any] | None],
    *,
    session_budget: _RetainedSessionBudget | None = None,
) -> tuple[str, ...]:
    """Read explicit effort from parsed trajectories and bounded Codex sessions."""
    return _collect_agent_metadata(agents, documents, session_budget=session_budget)[1]


#: A model id as CLIs print them; bounded so a hostile trajectory cannot
#: persist megabytes through this column (Codex, PR 262).
_RESOLVED_MODEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/\[\]-]{0,199}")


def _credential_free(value: str | None, scrub: Callable[[str], str]) -> str | None:
    """Drop a sidecar value the run-credential scrubber would alter (Codex, PR 262)."""
    if value is None or scrub(value) != value:
        return None
    return value


def _trajectory_agent(trial_dir: TaskPath) -> Mapping[str, Any] | None:
    """The trajectory's `agent` object, or None when absent, oversized or unreadable."""
    agents = [
        (document or {}).get("agent")
        for document in _atif_documents(_agent_directories(trial_dir))
    ]
    return _consistent_trajectory_agent(agents)


def _consistent_trajectory_agent(agents: list[Any]) -> Mapping[str, Any] | None:
    """Return agent identity only when every expected trajectory agrees."""
    if not agents or not all(isinstance(agent, Mapping) for agent in agents):
        return None
    first = cast(Mapping[str, Any], agents[0])
    return (
        first
        if all(
            all(
                cast(Mapping[str, Any], agent).get(field) == first.get(field)
                for field in ("name", "version", "model_name")
            )
            for agent in agents
        )
        else None
    )


def _reported_agent(agent: Mapping[str, Any] | None) -> tuple[str, str] | None:
    """The trajectory's ``(agent.name, agent.version)``; ingest binds the name."""
    if agent is None:
        return None
    name, version = agent.get("name"), agent.get("version")
    if not isinstance(name, str) or not isinstance(version, str) or len(version) > 64:
        return None
    return name, version


def _resolved_model_name(agent: Mapping[str, Any] | None) -> str | None:
    """The CLI's own ``agent.model_name`` from `trajectory.json` (191): the
    model it actually ran, distinct from the requested alias in `ModelInfo`."""
    if agent is None:
        return None
    name = agent.get("model_name")
    if not isinstance(name, str) or not _RESOLVED_MODEL_NAME.fullmatch(name):
        return None
    return name if shape_scrub(name) == name else None


def _read_lock_digest(lock_path: TaskPath) -> str | None:
    """`task.digest` from a trial's `lock.json`, if present and well-formed."""
    try:
        lock = json.loads(lock_path.read_text())
    except (OSError, json.JSONDecodeError, RecursionError):
        return None
    digest = (lock.get("task") or {}).get("digest")
    return _digest(digest)


def _quality_run_query(job_id: UUID) -> Any:
    return sa.select(DraftQualityCheckRun).filter_by(job_id=job_id).with_for_update()


async def _receipt_replay_outcome(
    session: AsyncSession,
    *,
    job_id: UUID,
    job_payload: object,
    job_replay_hmac: str | None,
    candidates: list[_TrialCandidate],
    n_unreadable: int,
    scrub: Callable[[str], str],
) -> IngestSummary | None:
    """Return a no-write terminal outcome for canonical replay or conflict.

    Receipt identity is a private typed value from deep reconciliation. Raw
    mappings cannot select this policy. Exact replay returns existing counts
    without touching rows or timestamps; any changed receipt-bound payload
    reports one fixed conflict and leaves the prior transaction intact.
    """
    protected = [
        candidate
        for candidate in candidates
        if candidate.evidence.receipt_digest is not None
    ]
    if not protected:
        return None
    existing_job = await session.get(Job, job_id, populate_existing=True)
    if existing_job is None:
        return None
    stored_job_payload = existing_job.harbor_payload
    stored_job_hmac = (
        stored_job_payload.get(_EVIDENCE_JOB_HMAC)
        if isinstance(stored_job_payload, Mapping)
        else None
    )
    if job_replay_hmac is not None and isinstance(stored_job_hmac, str):
        job_conflict = not hmac.compare_digest(stored_job_hmac, job_replay_hmac)
    elif job_replay_hmac is not None and isinstance(job_payload, Mapping):
        bootstrap_payload = dict(job_payload)
        bootstrap_payload.pop(_EVIDENCE_JOB_HMAC, None)
        job_conflict = stored_job_payload != bootstrap_payload
        if not job_conflict:
            # Pre-anchor rows may gain only the keyed identity. Exact equality of
            # the already-scrubbed projection prevents this repair from storing
            # bytes hidden by a changed credential set.
            existing_job.harbor_payload = dict(job_payload)
    else:
        # Conflict evidence has no replay authenticator. The stored platform HMAC
        # keeps this fail-closed without comparing current raw credential bytes.
        job_conflict = existing_job.harbor_payload != job_payload
    identical_ids: list[UUID] = []
    conflicts: list[QuarantinedTrial] = []
    unprotected_changed: list[UUID | None] = []

    def conflict(candidate: _TrialCandidate, trial_id: UUID | None) -> None:
        evidence_reason = candidate.evidence.reason
        reason = (
            evidence_reason
            if isinstance(evidence_reason, str)
            and evidence_reason != "verifier_isolation_unproven"
            else "receipt_payload_conflict"
        )
        conflicts.append(QuarantinedTrial(trial_id=trial_id, reason=reason))

    if job_conflict:
        for candidate in protected:
            result = candidate.result
            trial_id = _uuid(result.get("id")) if isinstance(result, dict) else None
            conflict(candidate, trial_id)
    else:
        for candidate in candidates:
            is_protected = candidate.evidence.receipt_digest is not None
            result = candidate.result
            if not isinstance(result, dict):
                if is_protected:
                    conflict(candidate, None)
                else:
                    unprotected_changed.append(None)
                continue
            trial_id = _uuid(result.get("id"))
            if trial_id is None:
                if is_protected:
                    conflict(candidate, None)
                else:
                    unprotected_changed.append(None)
                continue
            existing = await session.get(Trial, trial_id, populate_existing=True)
            if existing is None:
                if is_protected:
                    conflict(candidate, trial_id)
                else:
                    unprotected_changed.append(trial_id)
                continue
            if is_protected:
                try:
                    expected_projection = _evidence_projection(candidate.evidence)
                except ValueError:
                    conflict(candidate, trial_id)
                    continue
                stored_projection = {
                    key: existing.harbor_payload[key]
                    for key in (_EVIDENCE_AUTHORITY, _EVIDENCE_REASON)
                    if key in existing.harbor_payload
                }
                if stored_projection == expected_projection:
                    # The per-receipt Job HMAC proves the raw job mapping and the
                    # END journal proves this trial result. Mutable scrub output
                    # is neither identity nor safe input to a replay comparison.
                    identical_ids.append(trial_id)
                else:
                    conflict(candidate, trial_id)
                continue
            try:
                sanitized = cast(dict[str, Any], strip_reserved_fields(result))
                incoming_payload = _scrubbed(sanitized, scrub)
                if not isinstance(incoming_payload, dict):
                    raise ValueError("scrubbed trial payload must be an object")
                incoming_payload.update(_evidence_projection(candidate.evidence))
            except (TypeError, ValueError, RecursionError):
                unprotected_changed.append(trial_id)
                continue
            if existing.harbor_payload == incoming_payload:
                identical_ids.append(trial_id)
            else:
                unprotected_changed.append(trial_id)

    if unprotected_changed and not conflicts:
        conflicts.extend(
            QuarantinedTrial(trial_id=trial_id, reason="receipt_payload_conflict")
            for trial_id in dict.fromkeys(unprotected_changed)
        )
    if conflicts:
        return IngestSummary(
            job_id=job_id,
            n_trials=0,
            n_rewards=0,
            n_cost_records=0,
            n_unreadable=n_unreadable,
            quarantined=tuple(conflicts),
        )
    reward_count = await session.scalar(
        sa.select(sa.func.count())
        .select_from(TrialReward)
        .where(TrialReward.trial_id.in_(identical_ids))
    )
    cost_count = await session.scalar(
        sa.select(sa.func.count())
        .select_from(CostAttribution)
        .where(CostAttribution.trial_id.in_(identical_ids))
    )
    return IngestSummary(
        job_id=job_id,
        n_trials=len(identical_ids),
        n_rewards=int(reward_count or 0),
        n_cost_records=int(cost_count or 0),
        n_unreadable=n_unreadable,
    )


async def ingest_job_result(
    session: AsyncSession,
    job_id: UUID,
    result: dict[str, Any],
    *,
    submitted_by: str | None = None,
    litellm_key: str | None = None,
    credential_source: CredentialSource | None = None,
    credential_id: UUID | None = None,
    scrub: Callable[[str], str] = shape_scrub,
    output_dir: Path | ManifestPath | str | None = None,
    resolve_task_by_digest: bool = True,
    task_storage: ObjectStorage | None = None,
    task_bundle_root: Path | None = None,
    _trial_candidates: list[_TrialCandidate] | None = None,
    _record_harbor_job_id: bool = True,
    _task_id_overrides: Mapping[UUID, UUID] | None = None,
    slot_task_id: UUID | None = None,
    gateway_usage: GatewayUsage | None = None,
    canonical_model_name: str | None = None,
    canonical_model_provider: str | None = None,
    model_catalogs: ModelCatalogService | None = None,
    catalog_cache: dict[str, Any] | None = None,
) -> IngestSummary:
    """Write a Harbor `JobResult` into the category A tables.

    `job_id` is *ours* -- the id generated at submit time that already indexes
    `job_submissions`. Harbor's own id is recorded alongside it so a
    `result.json` found on disk can be traced back here, but it is not the key:
    our row exists from the moment a job is queued, before Harbor has produced
    anything at all.

    ``resolve_task_by_digest`` defaults to the historical ingest behavior.
    Draft-gate callers disable it because identical Harbor bytes do not make an
    unminted draft revision the same subject as an immutable ``Task`` row.
    ``slot_task_id`` is the run-group member a draft revision ran for, if any.
    """
    # Raw/programmatic mappings carry Harbor aggregates only. Filesystem
    # sidecars travel separately in private typed candidates so a mapping cannot
    # forge the platform-owned evidence channel.
    raw_trial_results: list[object] = result.get("trial_results") or []
    n_unreadable = 0
    if _trial_candidates is not None:
        trial_candidates = _trial_candidates
    elif raw_trial_results:
        trial_candidates = [
            _TrialCandidate(result=trial, evidence=_TrialEvidence())
            for trial in raw_trial_results
        ]
    else:
        # Filesystem/provider classification may block, but every DB operation
        # below remains on this task and in its original transaction order.
        task_trees = await _task_trees(session, job_id, task_storage)
        batch = await asyncio.to_thread(
            _read_trial_results,
            output_dir,
            expected_platform_job_id=job_id,
            expected_harbor_job_id=_uuid(result.get("id")),
            _publish_receipt=True,
            task_trees=task_trees,
            task_bundle_root=task_bundle_root,
        )
        trial_candidates = batch.candidates
        n_unreadable = batch.unreadable
    effective_source = _credential_source(credential_source)

    # Serialize the compare-and-write boundary even for the first relational
    # ingest, when no Job/Trial row exists yet to lock. Worker leases prevent
    # ordinary duplication, but this row lock also closes concurrent recovery,
    # manual, and cancellation callers around the same platform job identity.
    locked_job = await session.scalar(
        sa.select(JobSubmission).where(JobSubmission.job_id == job_id).with_for_update()
    )
    if locked_job is None:
        raise RuntimeError("result ingest requires a platform job submission")

    # The payload minus `trial_results`: those become rows, and duplicating a
    # 5,000-trial array in a jsonb column makes the row unreadable and the
    # table enormous for no query anyone runs.
    stripped_job_payload = _strip_job_payload(result)
    stats: dict[str, Any] = stripped_job_payload.get("stats") or {}
    replay_authenticator = next(
        (
            candidate.evidence.replay_payload_hmac
            for candidate in trial_candidates
            if candidate.evidence.replay_payload_hmac is not None
        ),
        None,
    )
    replay_job_hmac = (
        replay_authenticator(stripped_job_payload)
        if replay_authenticator is not None
        else None
    )
    payload = _scrubbed(stripped_job_payload, scrub)
    if replay_job_hmac is not None and isinstance(payload, dict):
        # Raw `_ge_*` input was stripped before authentication. Only this
        # platform-created, per-receipt keyed identity can select replay policy.
        payload[_EVIDENCE_JOB_HMAC] = replay_job_hmac
    replay_outcome = await _receipt_replay_outcome(
        session,
        job_id=job_id,
        job_payload=payload,
        job_replay_hmac=replay_job_hmac,
        candidates=trial_candidates,
        n_unreadable=n_unreadable,
        scrub=scrub,
    )
    if replay_outcome is not None:
        return replay_outcome
    if replay_job_hmac is not None and not isinstance(payload, dict):
        raise ValueError("protected job payload scrubbed to a non-object")
    await prelock_trial_identities(
        session,
        [
            candidate.result
            for candidate in trial_candidates
            if isinstance(candidate.result, dict)
            and _uuid(candidate.result.get("id")) is not None
        ],
        scrub=scrub,
    )

    values: dict[str, Any] = {
        "job_id": job_id,
        "harbor_job_id": _uuid(result.get("id")) if _record_harbor_job_id else None,
        "n_total_trials": result.get("n_total_trials") or 0,
        "started_at": _timestamp(result.get("started_at")),
        "updated_at": _timestamp(result.get("updated_at")),
        "finished_at": _timestamp(result.get("finished_at")),
        "harbor_payload": payload,
    }
    for column in _JOB_STAT_COLUMNS:
        if stats.get(column) is not None:
            values[column] = stats[column]

    previous_job = (
        await session.execute(
            sa.select(
                Job.cost_usd,
                Job.harbor_payload["stats"]["cost_usd"].label("reported_cost"),
                Job.harbor_payload[GATEWAY_USAGE_KEY]["spend_usd"].label(
                    "gateway_cost"
                ),
            ).where(Job.job_id == job_id)
        )
    ).one_or_none()
    previous_cost = (
        atif_number({"cost": previous_job.cost_usd}, "cost") if previous_job else None
    )
    previous_reported_cost = (
        atif_number({"cost": previous_job.reported_cost}, "cost")
        if previous_job
        else None
    )
    previous_gateway_cost = (
        atif_number({"cost": previous_job.gateway_cost}, "cost")
        if previous_job
        else None
    )
    reported_cost = atif_number(values, "cost_usd")
    if (
        previous_cost is not None
        and previous_cost > 0
        and (reported_cost is None or reported_cost < previous_cost)
    ):
        values["cost_usd"] = previous_cost

    await session.execute(
        pg_insert(Job)
        .values(**values)
        # Upsert: a job polled twice, or re-ingested after a worker restart,
        # must converge rather than conflict.
        .on_conflict_do_update(index_elements=[Job.job_id], set_=values)
    )

    n_rewards = 0
    n_costs = 0
    n_trials = 0
    quarantined: list[QuarantinedTrial] = []
    quality_run = await session.scalar(_quality_run_query(job_id))
    judge_env: dict[str, str] = {
        name: value
        for name, value in (
            await session.execute(
                sa.select(JobEnv.name, JobEnv.value).where(
                    JobEnv.job_id == job_id,
                    JobEnv.name.in_(JUDGE_ENV_NAMES),
                )
            )
        ).tuples()
    }
    gateway_quantizations_row = (
        await session.execute(
            sa.select(
                JobGatewayRoute.model_quantization,
                JobGatewayRoute.judge_model_quantization,
                # The entry, so a judge on the agent's own model equals it.
                JobGatewayRoute.entry_model.label("model"),
                JobGatewayRoute.judge_model,
            ).where(JobGatewayRoute.job_id == job_id)
        )
    ).one_or_none()
    uses_gateway_route = gateway_quantizations_row is not None
    gateway_quantizations = (
        (
            gateway_quantizations_row.model_quantization,
            gateway_quantizations_row.judge_model_quantization,
        )
        if gateway_quantizations_row is not None
        else (None, None)
    )
    credential_rows = (
        await session.execute(
            sa.select(
                JobCredential.role,
                JobCredential.credential_id,
                UserCredential.kind,
                UserCredential.provider,
            )
            .join(
                JobCredential,
                JobCredential.credential_id == UserCredential.credential_id,
            )
            .where(
                JobCredential.job_id == job_id,
                JobCredential.role.in_((CredentialRole.AGENT, CredentialRole.JUDGE)),
            )
        )
    ).all()
    agent_credential = next(
        (
            (row_credential_id, provider)
            for role, row_credential_id, _, provider in credential_rows
            if role == CredentialRole.AGENT
        ),
        None,
    )
    if agent_credential is None and locked_job.source_agent_job_id is not None:
        agent_credential = (
            (
                await session.execute(
                    sa.select(
                        JobCredential.credential_id,
                        UserCredential.provider,
                    )
                    .join(
                        UserCredential,
                        UserCredential.credential_id == JobCredential.credential_id,
                    )
                    .where(
                        JobCredential.job_id == locked_job.source_agent_job_id,
                        JobCredential.role == CredentialRole.AGENT,
                    )
                )
            )
            .tuples()
            .one_or_none()
        )
    agent_credential_id, agent_credential_provider = (
        agent_credential if agent_credential is not None else (credential_id, None)
    )
    judge_credential = next(
        (
            (row_credential_id, kind, provider)
            for role, row_credential_id, kind, provider in credential_rows
            if role == CredentialRole.JUDGE
        ),
        None,
    )
    judge_credential_id, judge_kind, judge_credential_provider = (
        judge_credential if judge_credential is not None else (None, None, None)
    )
    judge_credential_source = (
        credential_source_for(judge_kind) if judge_kind is not None else None
    )
    judge_credential_exposed = judge_credential_exposed_to_agent(
        locked_job.environment,
        locked_job.submitted_at,
        locked_job.harbor_job_config,
        has_distinct_judge_credential=(
            judge_credential_id is not None
            and judge_credential_id != agent_credential_id
        ),
    )
    judge_model_exposed = (
        judge_model_exposed_to_agent(
            locked_job.harbor_job_config,
            model=gateway_quantizations_row.model,
            judge_model=gateway_quantizations_row.judge_model,
        )
        if gateway_quantizations_row is not None
        else False
    )
    if gateway_usage is not None and len(trial_candidates) != 1:
        logger.info(
            "job %s has %s trials; gateway cost stays at the job level",
            job_id,
            len(trial_candidates),
        )
    if catalog_cache is None:
        catalog_cache = {}
    harbor_replay_costs: dict[UUID, tuple[float, bool] | None] = {}
    for candidate in trial_candidates:
        trial_result = candidate.result
        trial_id = (
            _uuid(trial_result.get("id")) if isinstance(trial_result, dict) else None
        )
        try:
            async with session.begin_nested():
                if not isinstance(trial_result, dict):
                    raise ValueError("TrialResult must be an object")
                rewards, costed = await ingest_trial_result(
                    session,
                    trial_result,
                    job_id=job_id,
                    submitted_by=submitted_by,
                    litellm_key=litellm_key,
                    credential_id=credential_id,
                    credential_source=effective_source,
                    scrub=scrub,
                    resolve_task_by_digest=resolve_task_by_digest,
                    _task_id_override=(
                        _task_id_overrides.get(trial_id)
                        if _task_id_overrides is not None and trial_id is not None
                        else None
                    )
                    or slot_task_id,
                    _quality_run=quality_run,
                    _evidence=candidate.evidence,
                    _model_catalogs=model_catalogs,
                    _catalog_cache=catalog_cache,
                    _harbor_replay_costs=harbor_replay_costs,
                    _gateway_usage=gateway_usage,
                    _trials_in_job=len(trial_candidates),
                    _canonical_model_name=canonical_model_name,
                    _canonical_model_provider=canonical_model_provider,
                    _judge_env=judge_env,
                    _gateway_quantizations=gateway_quantizations,
                    _agent_credential_provider=agent_credential_provider,
                    _judge_credential_source=judge_credential_source,
                    _judge_credential_provider=judge_credential_provider,
                    _uses_gateway_route=uses_gateway_route,
                    _judge_credential_exposed=judge_credential_exposed,
                    _judge_model_exposed=judge_model_exposed,
                )
        except (TypeError, ValueError, OverflowError) as exc:
            # Structural refusal is a property of this one untrusted document,
            # not a reason to roll back thousands of valid siblings.  Keep the
            # report deliberately value-free: an exception can mention a raw
            # credential-shaped field even though no such value reached storage.
            reason = _quarantine_reason(exc)
            quarantined.append(QuarantinedTrial(trial_id=trial_id, reason=reason))
            logger.warning(
                "quarantined structurally invalid trial id=%s reason=%s",
                trial_id or "unknown",
                reason,
            )
            continue
        n_trials += 1
        n_rewards += rewards
        n_costs += int(costed)

    if (
        n_trials == values["n_total_trials"]
        and n_trials
        and not n_unreadable
        and not quarantined
    ):
        retained_trials = (
            await session.execute(
                sa.select(
                    Trial.harbor_payload[RETAINED_METRICS_KEY],
                    Trial.n_input_tokens,
                    Trial.n_cache_tokens,
                    Trial.n_output_tokens,
                    Trial.cost_usd,
                ).where(Trial.job_id == job_id)
            )
        ).all()
        retained_rows = [row[0] for row in retained_trials]
        if len(retained_rows) == n_trials and all(
            isinstance(row, Mapping) for row in retained_rows
        ):
            summary = combine_summaries(retained_rows)
            if summary is not None:
                recorded_cost = atif_number(
                    {
                        "cost": await session.scalar(
                            sa.select(Job.cost_usd).where(Job.job_id == job_id)
                        )
                    },
                    "cost",
                )
                copied_estimates = [
                    harness_estimate_total(candidate.evidence.retained_metrics)
                    if candidate.evidence.retained_metrics is not None
                    else None
                    for candidate in trial_candidates
                    if isinstance(candidate.result, dict)
                ]
                copied_costs = [
                    _token_cost_totals(
                        dict(candidate.evidence.agent_record)
                        if candidate.evidence.agent_record is not None
                        else candidate.result
                    )[3]
                    for candidate in trial_candidates
                    if isinstance(candidate.result, dict)
                ]
                copied_estimate = (
                    reported_cost is not None
                    and recorded_cost is not None
                    and len(copied_costs) == n_trials
                    and not any(
                        candidate.evidence.agent_record is not None
                        for candidate in trial_candidates
                    )
                    and any(
                        estimate is not None
                        and cost is not None
                        and math.isclose(cost, estimate, rel_tol=1e-12, abs_tol=1e-12)
                        for estimate, cost in zip(
                            copied_estimates, copied_costs, strict=True
                        )
                    )
                    and all(value is not None for value in copied_costs)
                    and math.isclose(
                        reported_cost,
                        sum(value for value in copied_costs if value is not None),
                        rel_tol=1e-12,
                        abs_tol=1e-12,
                    )
                )
                placeholder_contexts = [
                    _harbor_cost_evidence(
                        candidate.result, candidate.evidence.retained_metrics
                    )[1]
                    for candidate in trial_candidates
                    if isinstance(candidate.result, dict)
                ]
                copied_partial = (
                    reported_cost is not None
                    and len(copied_costs) == n_trials
                    and not any(
                        candidate.evidence.agent_record is not None
                        for candidate in trial_candidates
                    )
                    and any(placeholder_contexts)
                    and all(value is not None for value in copied_costs)
                    and math.isclose(
                        reported_cost,
                        sum(value for value in copied_costs if value is not None),
                        rel_tol=1e-12,
                        abs_tol=1e-12,
                    )
                )
                previous_partial_copy = (
                    previous_cost is not None
                    and previous_reported_cost is not None
                    and not previous_gateway_cost
                    and len(harbor_replay_costs) == n_trials
                    and all(value is not None for value in harbor_replay_costs.values())
                    and any(
                        value[1]
                        for value in harbor_replay_costs.values()
                        if value is not None
                    )
                    and math.isclose(
                        previous_cost,
                        previous_reported_cost,
                        rel_tol=1e-12,
                        abs_tol=1e-12,
                    )
                    and math.isclose(
                        previous_cost,
                        sum(
                            value[0]
                            for value in harbor_replay_costs.values()
                            if value is not None
                        ),
                        rel_tol=1e-12,
                        abs_tol=1e-12,
                    )
                )
                if copied_partial or (previous_partial_copy and not reported_cost):
                    recorded_cost = (
                        previous_cost
                        if previous_cost is not None
                        and previous_cost > 0
                        and not previous_partial_copy
                        else None
                    )
                if copied_estimate and reported_cost is not None:
                    recorded_cost = (
                        previous_cost
                        if previous_cost is not None
                        and previous_cost > 0
                        and not math.isclose(
                            previous_cost, reported_cost, rel_tol=1e-12, abs_tol=1e-12
                        )
                        else None
                    )
                gateway_cost = (
                    atif_number({"cost": gateway_usage.spend_usd}, "cost")
                    if gateway_usage is not None
                    else None
                )
                if (
                    (recorded_cost is None or recorded_cost == 0)
                    and gateway_cost is not None
                    and gateway_cost > 0
                    and not any(
                        candidate.evidence.agent_record is not None
                        for candidate in trial_candidates
                    )
                ):
                    recorded_cost = gateway_cost
                if recorded_cost is not None and recorded_cost > 0:
                    summary = with_recorded_job_cost(summary, recorded_cost)
                    assert summary is not None
                aggregate_values: dict[str, Any] = {
                    "harbor_payload": {**payload, RETAINED_METRICS_KEY: summary}
                }
                for index, harbor_field in enumerate(
                    ("n_input_tokens", "n_cache_tokens", "n_output_tokens", "cost_usd"),
                    start=1,
                ):
                    measurements = [row[index] for row in retained_trials]
                    aggregate_values[harbor_field] = (
                        sum(measurements)
                        if all(value is not None for value in measurements)
                        else None
                    )
                if summary.get("recorded_cost_scope") == "job":
                    aggregate_values["cost_usd"] = recorded_cost
                await session.execute(
                    sa.update(Job)
                    .where(Job.job_id == job_id)
                    .values(**aggregate_values)
                )
    await session.flush()
    return IngestSummary(
        job_id=job_id,
        n_trials=n_trials,
        n_rewards=n_rewards,
        n_cost_records=n_costs,
        n_unreadable=n_unreadable,
        quarantined=tuple(quarantined),
    )


def _evidence_projection(evidence: _TrialEvidence) -> dict[str, str]:
    """Return the closed set of authority states ingest is allowed to persist."""
    if evidence.authority in ("host_attested", "batch_attested"):
        # Attestation is the absence of any refusal, so a reason alongside it is
        # a contradiction rather than extra detail: quarantine the trial instead
        # of persisting a trusted authority nobody can account for.
        if evidence.reason is not None:
            raise ValueError("unsupported attested evidence reason")
        return {_EVIDENCE_AUTHORITY: evidence.authority}
    if evidence.authority == "absent":
        if evidence.reason != "trial_cancelled":
            raise ValueError("unsupported absent evidence reason")
        return {
            _EVIDENCE_AUTHORITY: "absent",
            _EVIDENCE_REASON: evidence.reason,
        }
    if evidence.authority == "invalid":
        reason = evidence.reason
        if not isinstance(reason, str) or reason not in _INVALID_EVIDENCE_REASONS:
            raise ValueError("unsupported invalid evidence reason")
        return {
            _EVIDENCE_AUTHORITY: "invalid",
            _EVIDENCE_REASON: reason,
        }
    return {_EVIDENCE_AUTHORITY: "legacy_unverified"}


async def ingest_trial_result(
    session: AsyncSession,
    trial_result: dict[str, Any],
    *,
    job_id: UUID | None = None,
    submitted_by: str | None = None,
    litellm_key: str | None = None,
    credential_id: UUID | None = None,
    credential_source: CredentialSource | None = None,
    scrub: Callable[[str], str] = shape_scrub,
    resolve_task_by_digest: bool = True,
    _task_id_override: UUID | None = None,
    _quality_run: DraftQualityCheckRun | None | bool = False,
    _evidence: _TrialEvidence | None = None,
    _model_catalogs: ModelCatalogService | None = None,
    _catalog_cache: dict[str, Any] | None = None,
    _harbor_replay_costs: dict[UUID, tuple[float, bool] | None] | None = None,
    _gateway_usage: GatewayUsage | None = None,
    _trials_in_job: int = 1,
    _canonical_model_name: str | None = None,
    _canonical_model_provider: str | None = None,
    _judge_env: Mapping[str, str] | None = None,
    _gateway_quantizations: tuple[str | None, str | None] | None = None,
    _agent_credential_provider: CredentialProvider | None | object = (
        _AGENT_CREDENTIAL_PROVIDER_UNSET
    ),
    _judge_credential_source: CredentialSource | None | object = (
        _JUDGE_CREDENTIAL_SOURCE_UNSET
    ),
    _judge_credential_provider: CredentialProvider | None | object = (
        _JUDGE_CREDENTIAL_PROVIDER_UNSET
    ),
    _uses_gateway_route: bool | object = _USES_GATEWAY_ROUTE_UNSET,
    _judge_credential_exposed: bool | object = _JUDGE_CREDENTIAL_EXPOSURE_UNSET,
    _judge_model_exposed: bool | object = _JUDGE_MODEL_EXPOSURE_UNSET,
) -> tuple[int, bool]:
    """Write TrialResult; return (reward count, cost recorded).
    Missing durable launch credential ownership is unknown (SPEC 5.3c, D14)."""
    # Disabling digest resolution keeps the lock digest without a Task join
    # for a non-Task execution subject.
    effective_source = _credential_source(credential_source)
    evidence = _evidence or _TrialEvidence()
    evidence_projection = _evidence_projection(evidence)
    trial_result = cast(dict[str, Any], strip_reserved_fields(trial_result))
    try:
        reward_details = cast(
            Mapping[str, Any] | None,
            strip_reserved_fields(evidence.reward_details),
        )
    except (ValueError, RecursionError):
        logger.warning("ignoring structurally excessive reward details")
        reward_details = {} if evidence.reward_details is not None else None
    try:
        reward_errors = cast(
            Mapping[str, Any] | None,
            strip_reserved_fields(evidence.reward_errors),
        )
    except (ValueError, RecursionError):
        logger.warning("replacing structurally excessive reward errors")
        reward_errors = invalid_reward_errors()
    raw_trial_id = trial_result.get("id")
    trial_id = _uuid(raw_trial_id)
    if trial_id is None:
        raise ValueError("TrialResult has no id; refusing to invent one")
    if _quality_run is False and job_id is not None:
        _quality_run = await session.scalar(_quality_run_query(job_id))
    if isinstance(_quality_run, DraftQualityCheckRun) and (
        _quality_run.result_recorded_at is not None
    ):
        rewards = await session.scalar(
            sa.select(sa.func.count())
            .select_from(TrialReward)
            .where(TrialReward.trial_id == trial_id)
        )
        costed = await session.get(CostAttribution, trial_id) is not None
        return int(rewards or 0), costed
    canonical_trial_id = str(trial_id)
    raw_trial_text = (
        raw_trial_id if isinstance(raw_trial_id, str) else canonical_trial_id
    )
    if (
        scrub(raw_trial_text) != raw_trial_text
        or scrub(canonical_trial_id) != canonical_trial_id
    ):
        raise ValueError(
            "TrialResult id contains credential material; refusing structural rewrite"
        )

    # The durable digest is the task join key, so it cannot be replaced by a
    # redaction marker without silently disconnecting the trial from its task.
    # Validate the structural identities first, then use one scrubbed mapping as
    # the sole source for every display/filter string written below.
    task_digest = _digest(trial_result.get("_lock_task_digest"))
    if task_digest is not None and scrub(task_digest) != task_digest:
        raise ValueError(
            "TrialResult task digest contains credential material; "
            "refusing structural rewrite"
        )
    scrubbed_trial = _scrubbed(trial_result, scrub)
    if not isinstance(scrubbed_trial, dict):
        raise ValueError(
            "TrialResult equals registered credential material; refusing ingest"
        )

    agent_info = scrubbed_trial.get("agent_info") or {}
    if not isinstance(agent_info, dict):
        agent_info = {}
    model_info = agent_info.get("model_info") or {}
    if not isinstance(model_info, dict):
        model_info = {}
    if _canonical_model_name is not None:
        model_info = {
            **model_info,
            "name": _canonical_model_name,
            "provider": _canonical_model_provider or "openai",
        }
        agent_info = {**agent_info, "model_info": model_info}
        config = scrubbed_trial.get("config") or {}
        if not isinstance(config, dict):
            config = {}
        agent = config.get("agent") or {}
        if not isinstance(agent, dict):
            agent = {}
        config = {
            **config,
            "agent": {**agent, "model_name": _canonical_model_name},
        }
        scrubbed_trial = {
            **scrubbed_trial,
            "agent_info": agent_info,
            "config": config,
        }
    exception_info = scrubbed_trial.get("exception_info") or {}
    if not isinstance(exception_info, dict):
        exception_info = {
            "exception_type": "[redacted:credential]"
            if trial_result.get("exception_info")
            else None
        }

    # 166: an agent phase that finished without one model call failed before
    # scoring; its verifier output is recorded, never counted as a score.
    # On a regrade, scrubbed_trial is the grader result, not the source agent
    # execution, so classify_agent_phase reads the agent record when present.
    timeout_evidence = timeout_grade_evidence(evidence.authority, evidence.reason)
    # An agent timeout the verifier left without any reward is a finished 0, graded
    # through the same timeout path; the stored payload keeps Harbor's raw result.
    timeout_zero = timeout_evidence and ungraded_agent_timeout(
        scrubbed_trial,
        agent_record=evidence.agent_record,
        reward_errors=reward_errors,
    )
    scored_timeout = timeout_evidence and graded_agent_timeout(
        timeout_zero_view(scrubbed_trial) if timeout_zero else scrubbed_trial,
        agent_record=evidence.agent_record,
        reward_errors=reward_errors,
    )
    attempt_failure = (
        (None if scored_timeout else classify_agent_record(evidence.agent_record))
        or classify_agent_phase(
            evidence.agent_record
            if evidence.agent_record is not None
            else scrubbed_trial,
            final_message=(
                scrub(evidence.agent_final_message)
                if evidence.agent_final_message
                else None
            ),
            gateway_requests=_successful_gateway_requests(_gateway_usage),
            gateway_requests_scope="job",
            graded_timeout=scored_timeout,
            trajectory_model_calls=(
                evidence.agent_model_calls
                if evidence.agent_model_calls_trusted
                else None
            ),
        )
        or classify_verifier_phase(
            scrubbed_trial,
            scrub(evidence.verifier_stdout) if evidence.verifier_stdout else None,
        )
        or classify_grader_attestation(
            evidence.reason,
            verifier_stdout=(
                scrub(evidence.verifier_stdout) if evidence.verifier_stdout else None
            ),
        )
    )
    if attempt_failure is not None and attempt_failure.message:
        attempt_failure = attempt_failure._replace(
            message=scrub(attempt_failure.message)
        )

    effective_exception_type = exception_info.get("exception_type")
    if scored_timeout and attempt_failure is None:
        effective_exception_type = None

    agent_id = await _intern_agent(session, agent_info)
    model_id = await _intern_model(session, model_info)

    # Stored verbatim: this is Harbor's deprecated bare-hex dirhash, not a
    # digest in our sense, and pretending otherwise is what broke the join.
    task_checksum = scrubbed_trial.get("task_checksum")
    if not isinstance(task_checksum, str):
        task_checksum = None

    task_id = _task_id_override
    if task_id is None and task_digest and resolve_task_by_digest:
        task_id = await session.scalar(
            sa.text("SELECT task_id FROM tasks WHERE digest = :digest").bindparams(
                digest=task_digest
            )
        )

    usage_record = (
        dict(evidence.agent_record)
        if evidence.agent_record is not None
        else scrubbed_trial
    )
    n_input, n_cache, n_output, cost = _token_cost_totals(usage_record)
    n_input, n_cache, n_output, cost, cost_source = _merge_atif_metrics(
        n_input,
        n_cache,
        n_output,
        cost,
        evidence.atif_final_metrics,
    )
    _, placeholder_zero = _harbor_cost_evidence(usage_record, evidence.retained_metrics)
    if cost_source is CostMeasurementSource.HARBOR_CONTEXT and placeholder_zero:
        cost, cost_source = None, None
    if (
        cost_source is CostMeasurementSource.HARBOR_CONTEXT
        and evidence.retained_metrics is not None
        and cost is not None
        and (estimate := harness_estimate_total(evidence.retained_metrics)) is not None
        and math.isclose(cost, estimate, rel_tol=1e-12, abs_tol=1e-12)
    ):
        cost, cost_source = None, None
    n_input, n_output, cost, cost_source = _merge_gateway_usage(
        n_input,
        n_output,
        cost,
        cost_source,
        _per_trial_gateway_usage(
            None if evidence.agent_record is not None else _gateway_usage,
            _trials_in_job,
        ),
    )
    if (
        _canonical_model_provider == SELF_HOSTED_MODEL_PREFIX
        and evidence.agent_record is None
    ):
        cost, cost_source = _gateway_metered_cost(_gateway_usage, _trials_in_job)
    harbor_payload = dict(scrubbed_trial)
    harbor_payload.update(evidence_projection)
    harbor_payload.pop(RETAINED_REASONING_EFFORTS_KEY, None)
    if evidence.reasoning_efforts:
        harbor_payload[RETAINED_REASONING_EFFORTS_KEY] = list(
            evidence.reasoning_efforts
        )
    if evidence.grader_window:
        harbor_payload[_GRADER_WINDOW] = dict(evidence.grader_window)
    if evidence.agent_trial_name:
        harbor_payload[AGENT_TRIAL_NAME_KEY] = evidence.agent_trial_name
    if _gateway_usage is not None:
        harbor_payload[GATEWAY_USAGE_KEY] = _gateway_usage.projection()
    if attempt_failure is not None:
        harbor_payload[ATTEMPT_OUTCOME_KEY] = "failed"
        harbor_payload[ATTEMPT_FAILURE_KEY] = attempt_failure.projection()
    else:
        if timeout_zero:
            harbor_payload[TIMEOUT_ZERO_KEY] = True
        # Review (PR 765, a no-answer timeout counted as a scored zero): by design. A
        # graded timeout made model calls and its empty answer is known to be the agent
        # running out of time, so it earns 0; `no_answer` voids an empty answer with no
        # known cause, and a timeout with no model calls still fails above.
        score_reason = (
            None if scored_timeout else classify_score_reason(evidence.reward_details)
        )
        if score_reason is not None:
            harbor_payload[SCORE_REASON_KEY] = score_reason

    judge_env = dict(_judge_env or {})
    gateway_quantizations = _gateway_quantizations
    agent_credential_provider_loaded = (
        _agent_credential_provider is not _AGENT_CREDENTIAL_PROVIDER_UNSET
    )
    judge_credential_source_loaded = (
        _judge_credential_source is not _JUDGE_CREDENTIAL_SOURCE_UNSET
    )
    judge_credential_provider_loaded = (
        _judge_credential_provider is not _JUDGE_CREDENTIAL_PROVIDER_UNSET
    )
    judge_credential_exposure_loaded = (
        _judge_credential_exposed is not _JUDGE_CREDENTIAL_EXPOSURE_UNSET
    )
    uses_gateway_route_loaded = _uses_gateway_route is not _USES_GATEWAY_ROUTE_UNSET
    judge_model_exposure_loaded = (
        _judge_model_exposed is not _JUDGE_MODEL_EXPOSURE_UNSET
    )
    judge_credential_source = (
        cast(CredentialSource | None, _judge_credential_source)
        if judge_credential_source_loaded
        else None
    )
    judge_credential_provider = (
        cast(CredentialProvider | None, _judge_credential_provider)
        if judge_credential_provider_loaded
        else None
    )
    agent_credential_provider = (
        cast(CredentialProvider | None, _agent_credential_provider)
        if agent_credential_provider_loaded
        else None
    )
    uses_gateway_route = (
        bool(_uses_gateway_route) if uses_gateway_route_loaded else False
    )
    if job_id is not None and (
        _judge_env is None
        or _gateway_quantizations is None
        or not agent_credential_provider_loaded
        or not judge_credential_source_loaded
        or not judge_credential_provider_loaded
        or not uses_gateway_route_loaded
        or not judge_credential_exposure_loaded
        or not judge_model_exposure_loaded
    ):
        await session.scalar(
            sa.select(JobSubmission.job_id)
            .where(JobSubmission.job_id == job_id)
            .with_for_update()
        )
    if _judge_env is None and job_id is not None:
        judge_env = {
            name: value
            for name, value in (
                await session.execute(
                    sa.select(JobEnv.name, JobEnv.value).where(
                        JobEnv.job_id == job_id,
                        JobEnv.name.in_(JUDGE_ENV_NAMES),
                    )
                )
            ).tuples()
        }
    route_model: str | None = None
    route_judge_model: str | None = None
    if (
        gateway_quantizations is None
        or not uses_gateway_route_loaded
        or not judge_model_exposure_loaded
    ) and job_id is not None:
        gateway_quantizations_row = (
            await session.execute(
                sa.select(
                    JobGatewayRoute.model_quantization,
                    JobGatewayRoute.judge_model_quantization,
                    # The entry, so a judge on the agent's own model equals it.
                    JobGatewayRoute.entry_model.label("model"),
                    JobGatewayRoute.judge_model,
                ).where(JobGatewayRoute.job_id == job_id)
            )
        ).one_or_none()
        uses_gateway_route = gateway_quantizations_row is not None
        uses_gateway_route_loaded = True
        if gateway_quantizations is None:
            gateway_quantizations = (
                (
                    gateway_quantizations_row.model_quantization,
                    gateway_quantizations_row.judge_model_quantization,
                )
                if gateway_quantizations_row is not None
                else (None, None)
            )
        if gateway_quantizations_row is not None:
            route_model = gateway_quantizations_row.model
            route_judge_model = gateway_quantizations_row.judge_model
    source_quantization_proven = True
    source_agent_job_id: UUID | None = None
    model_parameters: ModelParameters | None = None
    compaction_settings: FrozenCompaction | None = None
    if job_id is not None:
        lineage = (
            await session.execute(
                sa.select(
                    JobSubmission.retry_of_trial_id,
                    JobSubmission.source_agent_job_id,
                ).where(JobSubmission.job_id == job_id)
            )
        ).one_or_none()
        if lineage is not None:
            source_agent_job_id = lineage.source_agent_job_id
        if lineage is not None and lineage.retry_of_trial_id is not None:
            source_quantization = await source_agent_quantization(
                session,
                current_job_id=job_id,
                retry_of_trial_id=lineage.retry_of_trial_id,
                source_agent_job_id=lineage.source_agent_job_id,
            )
            source_quantization_proven = source_quantization.proven
            model_parameters = source_quantization.parameters
            compaction_settings = source_quantization.compaction
            _, judge_model_quantization = gateway_quantizations or (None, None)
            gateway_quantizations = (
                source_quantization.value,
                judge_model_quantization,
            )
        elif uses_gateway_route:
            model_parameters = await route_model_parameters(session, job_id)
            if "compact_at" in (model_parameters or {}):
                compaction_settings = await route_frozen_compaction(session, job_id)
    if (
        not agent_credential_provider_loaded
        or not judge_credential_source_loaded
        or not judge_credential_provider_loaded
        or not judge_credential_exposure_loaded
    ) and job_id is not None:
        credential_rows = (
            await session.execute(
                sa.select(
                    JobCredential.role,
                    JobCredential.credential_id,
                    UserCredential.kind,
                    UserCredential.provider,
                )
                .join(
                    JobCredential,
                    JobCredential.credential_id == UserCredential.credential_id,
                )
                .where(
                    JobCredential.job_id == job_id,
                    JobCredential.role.in_(
                        (CredentialRole.AGENT, CredentialRole.JUDGE)
                    ),
                )
            )
        ).all()
        loaded_agent_credential = next(
            (
                (row_credential_id, provider)
                for role, row_credential_id, _, provider in credential_rows
                if role == CredentialRole.AGENT
            ),
            None,
        )
        if loaded_agent_credential is None and source_agent_job_id is not None:
            loaded_agent_credential = (
                (
                    await session.execute(
                        sa.select(
                            JobCredential.credential_id,
                            UserCredential.provider,
                        )
                        .join(
                            UserCredential,
                            UserCredential.credential_id == JobCredential.credential_id,
                        )
                        .where(
                            JobCredential.job_id == source_agent_job_id,
                            JobCredential.role == CredentialRole.AGENT,
                        )
                    )
                )
                .tuples()
                .one_or_none()
            )
        loaded_agent_credential_id, loaded_agent_provider = (
            loaded_agent_credential
            if loaded_agent_credential is not None
            else (credential_id, None)
        )
        judge_credential = next(
            (
                (row_credential_id, kind, provider)
                for role, row_credential_id, kind, provider in credential_rows
                if role == CredentialRole.JUDGE
            ),
            None,
        )
        judge_credential_id, judge_kind, loaded_provider = (
            judge_credential if judge_credential is not None else (None, None, None)
        )
        if not agent_credential_provider_loaded:
            agent_credential_provider = loaded_agent_provider
            agent_credential_provider_loaded = True
        if not judge_credential_source_loaded:
            judge_credential_source = (
                credential_source_for(judge_kind) if judge_kind is not None else None
            )
            judge_credential_source_loaded = True
        if not judge_credential_provider_loaded:
            judge_credential_provider = loaded_provider
            judge_credential_provider_loaded = True
    else:
        loaded_agent_credential_id = credential_id
        judge_credential_id = None
    judge_credential_exposed = (
        bool(_judge_credential_exposed) if judge_credential_exposure_loaded else False
    )
    judge_model_exposed = (
        bool(_judge_model_exposed) if judge_model_exposure_loaded else False
    )
    job_execution = None
    if (
        not judge_credential_exposure_loaded or not judge_model_exposure_loaded
    ) and job_id is not None:
        job_execution = (
            await session.execute(
                sa.select(
                    JobSubmission.environment,
                    JobSubmission.submitted_at,
                    JobSubmission.harbor_job_config,
                ).where(JobSubmission.job_id == job_id)
            )
        ).one_or_none()
    if not judge_credential_exposure_loaded and job_id is not None:
        judge_credential_exposed = (
            judge_credential_exposed_to_agent(
                job_execution.environment,
                job_execution.submitted_at,
                job_execution.harbor_job_config,
                has_distinct_judge_credential=(
                    judge_credential_id is not None
                    and judge_credential_id != loaded_agent_credential_id
                ),
            )
            if job_execution is not None
            else True
        )
    if not judge_model_exposure_loaded and job_id is not None:
        judge_model_exposed = (
            judge_model_exposed_to_agent(
                job_execution.harbor_job_config,
                model=route_model,
                judge_model=route_judge_model,
            )
            if job_execution is not None
            else True
        )
    model_quantization, judge_model_quantization = gateway_quantizations or (
        None,
        None,
    )
    resolved_model_name = _canonical_model_name or _credential_free(
        evidence.resolved_model_name, scrub
    )
    agent_name = agent_info.get("name") or "unknown"
    agent_config = scrubbed_trial.get("config")
    agent_config = (
        agent_config.get("agent") if isinstance(agent_config, Mapping) else None
    )
    harness = agent_name if isinstance(agent_name, str) else ""
    release = harness_release(harness)
    reported_agent_version = _credential_free(evidence.reported_agent_version, scrub)
    if not (
        release is not None
        and release.self_reports_version
        and evidence.reported_agent_name == harness
        and reported_agent_version is not None
        and release.admits(reported_agent_version)
    ):
        reported_agent_version = None
    # Only this CLI's own config entry can pin it.
    pinned = pinned_version(
        harness,
        agent_config.get("kwargs")
        if isinstance(agent_config, Mapping)
        and agent_config.get("name") in (None, harness)
        else None,
    )
    # The stored agent_version must be the pin the verdict used; Harbor echoes it.
    # A pin it did not echo cannot be checked, but stays flagged: null means unpinned.
    agent_version_check = (
        None
        if pinned is None
        else check_reported_version(
            harness, pinned=pinned, reported=reported_agent_version
        )
        if pinned == agent_info.get("version")
        else VersionCheck.UNVERIFIED
    )
    previous_trial = (
        await session.execute(
            sa.select(
                Trial.credential_source,
                Trial.cost_usd,
                Trial.cost_measurement_source,
                sa.case(
                    (
                        Trial.cost_measurement_source
                        == CostMeasurementSource.HARBOR_CONTEXT,
                        sa.func.jsonb_path_query_array(
                            Trial.harbor_payload,
                            sa.cast(
                                sa.literal(
                                    f"$.step_results[0 to {_MAX_RETAINED_STEP_ENTRIES}]"
                                    '.agent_result.cost_usd ? (@.type() == "number")'
                                ),
                                JSONPATH,
                            ),
                        ),
                    ),
                    else_=None,
                ).label("harbor_step_costs"),
                sa.case(
                    (
                        sa.func.jsonb_typeof(Trial.harbor_payload["step_results"])
                        == "array",
                        sa.func.jsonb_array_length(
                            Trial.harbor_payload["step_results"]
                        ),
                    ),
                    else_=0,
                ).label("harbor_step_count"),
                sa.case(
                    (
                        sa.func.jsonb_typeof(
                            Trial.harbor_payload["agent_result"]["cost_usd"]
                        )
                        == "number",
                        Trial.harbor_payload["agent_result"]["cost_usd"],
                    ),
                    else_=None,
                ).label("harbor_root_cost"),
                CostAttribution.trial_id.label("ledger_trial_id"),
            )
            .outerjoin(CostAttribution, CostAttribution.trial_id == Trial.trial_id)
            .where(Trial.trial_id == trial_id)
            .with_for_update(of=Trial)
        )
    ).one_or_none()
    configuration_source = (
        previous_trial.credential_source
        if previous_trial is not None
        else effective_source
    )
    evaluated = (
        evaluation_config(
            scrubbed_trial,
            judge_env=judge_env,
            credential_source=configuration_source,
            resolved_model_name=resolved_model_name,
            model_quantization=model_quantization,
            judge_model_quantization=judge_model_quantization,
            model_parameters=model_parameters,
            compaction_settings=compaction_settings,
            judge_credential_source=judge_credential_source,
            judge_credential_provider=judge_credential_provider,
            agent_credential_provider=agent_credential_provider,
            uses_gateway_route=uses_gateway_route,
            judge_credential_exposed=judge_credential_exposed,
            judge_model_exposed=judge_model_exposed,
        )
        if source_quantization_proven
        else None
    )

    retained = (
        dict(evidence.retained_metrics)
        if evidence.retained_metrics is not None
        else None
    )
    if (
        retained is not None
        and cost == 0
        and cost_source is CostMeasurementSource.HARBOR_CONTEXT
        and not retained.get("cost_usd_covered_trajectories")
    ):
        cost, cost_source = None, None
    if _harbor_replay_costs is not None:
        _harbor_replay_costs[trial_id] = None
    if previous_trial is not None:
        previous_trial_cost = atif_number({"cost": previous_trial.cost_usd}, "cost")
        previous_trial_source = previous_trial.cost_measurement_source
        copied_previous_estimate = (
            retained is not None
            and previous_trial_source != CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT
            and previous_trial_cost is not None
            and (previous_estimate := harness_estimate_total(retained)) is not None
            and math.isclose(
                previous_trial_cost, previous_estimate, rel_tol=1e-12, abs_tol=1e-12
            )
        )
        previous_harbor: float | None = None
        previous_placeholder = False
        previous_steps = previous_trial.harbor_step_costs
        if (
            previous_trial_source == CostMeasurementSource.HARBOR_CONTEXT
            and isinstance(previous_steps, list)
            and previous_trial.harbor_step_count == len(previous_steps)
            and len(previous_steps) <= _MAX_RETAINED_STEP_ENTRIES
        ):
            previous_harbor, previous_placeholder = _harbor_cost_evidence(
                {
                    "step_results": [
                        {"agent_result": {"cost_usd": value}}
                        for value in previous_steps
                    ],
                    "agent_result": {"cost_usd": previous_trial.harbor_root_cost},
                },
                retained,
            )
        copied_previous_harbor = (
            previous_trial_cost is not None
            and previous_harbor is not None
            and math.isclose(
                previous_trial_cost, previous_harbor, rel_tol=1e-12, abs_tol=1e-12
            )
        )
        copied_previous_partial = copied_previous_harbor and previous_placeholder
        if (
            _harbor_replay_costs is not None
            and copied_previous_harbor
            and previous_trial_cost is not None
        ):
            _harbor_replay_costs[trial_id] = (previous_trial_cost, previous_placeholder)
        preserve_previous_cost = (
            not copied_previous_partial
            and not copied_previous_estimate
            and previous_trial_cost is not None
            and (
                previous_trial_cost > 0
                or previous_trial_source == CostMeasurementSource.ATIF_FINAL_METRICS
            )
            and (
                cost is None
                or (
                    previous_trial_source
                    == CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT
                    and cost_source is not CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT
                )
                or (
                    previous_trial_source == CostMeasurementSource.ATIF_FINAL_METRICS
                    and cost_source is CostMeasurementSource.HARBOR_CONTEXT
                )
            )
        )
        if preserve_previous_cost:
            cost, cost_source = previous_trial_cost, previous_trial_source
    if retained is not None:
        harbor_totals = _token_cost_totals(usage_record)
        if retained.get("total_trajectories", 0) > 1:
            for index, field in enumerate(
                ("prompt_tokens", "cached_tokens", "completion_tokens")
            ):
                if (
                    not harbor_totals[index]
                    and retained.get(f"{field}_covered_trajectories", 0)
                    < retained["total_trajectories"]
                ):
                    if index == 0:
                        n_input = None
                    elif index == 1:
                        n_cache = None
                    else:
                        n_output = None
        if cost is not None:
            retained["known_cost_usd"] = cost
            retained["cost_usd_covered_trajectories"] = retained["total_trajectories"]
            retained["estimated_cost_usd"] = None
            retained["estimated_trajectories"] = 0
            retained["pricing_basis"] = None
        for field, value in (
            ("prompt_tokens", n_input),
            ("cached_tokens", n_cache),
            ("completion_tokens", n_output),
        ):
            if value is not None:
                retained[f"known_{field}"] = value
                retained[f"{field}_covered_trajectories"] = retained[
                    "total_trajectories"
                ]
        harbor_payload[RETAINED_METRICS_KEY] = await estimate_retained_cost(
            session,
            source_agent_job_id or job_id,
            agent_info.get("name", ""),
            model_info.get("name"),
            retained,
            catalogs=_model_catalogs,
            catalog_cache=_catalog_cache,
        )

    values: dict[str, Any] = {
        "trial_id": trial_id,
        "job_id": job_id,
        "trial_name": scrubbed_trial.get("trial_name") or str(trial_id),
        "trial_uri": scrubbed_trial.get("trial_uri"),
        "task_id": task_id,
        "task_name": scrubbed_trial.get("task_name") or "unknown",
        "task_checksum": task_checksum,
        "task_digest": task_digest,
        "dataset_source": scrubbed_trial.get("source"),
        "agent_id": agent_id,
        "agent_name": agent_name,
        "agent_version": agent_info.get("version"),
        "model_id": model_id,
        "model_name": model_info.get("name"),
        "model_provider": model_info.get("provider"),
        "resolved_model_name": resolved_model_name,
        "reported_agent_version": reported_agent_version,
        "agent_version_check": agent_version_check,
        "evaluation_config": evaluated[0] if evaluated is not None else None,
        "evaluation_config_digest": evaluated[1] if evaluated is not None else None,
        "verifier_environment_mode": scrubbed_trial.get("verifier_environment_mode"),
        "exception_type": effective_exception_type,
        "started_at": _timestamp(scrubbed_trial.get("started_at")),
        "finished_at": _timestamp(scrubbed_trial.get("finished_at")),
        "n_input_tokens": n_input,
        "n_cache_tokens": n_cache,
        "n_output_tokens": n_output,
        "cost_usd": cost,
        "cost_measurement_source": cost_source,
        "submitted_by": submitted_by,
        "credential_source": effective_source,
        # All raw `_ge_*` fields are candidate data, never platform authority.
        # Persist only the closed projection rebuilt above.
        "harbor_payload": harbor_payload,
    }

    persisted_source = await session.scalar(
        pg_insert(Trial)
        .values(**values)
        .on_conflict_do_update(
            index_elements=[Trial.trial_id],
            set_={
                key: value
                for key, value in values.items()
                if key != "credential_source"
            },
        )
        .returning(Trial.credential_source)
    )
    if persisted_source is None:  # pragma: no cover -- NOT NULL + RETURNING
        raise RuntimeError("trial credential provenance was not persisted")
    if persisted_source != configuration_source:
        evaluated = (
            evaluation_config(
                scrubbed_trial,
                judge_env=judge_env,
                credential_source=persisted_source,
                resolved_model_name=resolved_model_name,
                model_quantization=model_quantization,
                judge_model_quantization=judge_model_quantization,
                model_parameters=model_parameters,
                compaction_settings=compaction_settings,
                judge_credential_source=judge_credential_source,
                judge_credential_provider=judge_credential_provider,
                agent_credential_provider=agent_credential_provider,
                uses_gateway_route=uses_gateway_route,
                judge_credential_exposed=judge_credential_exposed,
                judge_model_exposed=judge_model_exposed,
            )
            if source_quantization_proven
            else None
        )
        await session.execute(
            sa.update(Trial)
            .where(Trial.trial_id == trial_id)
            .values(
                evaluation_config=evaluated[0] if evaluated is not None else None,
                evaluation_config_digest=(
                    evaluated[1] if evaluated is not None else None
                ),
            )
        )

    # Reward dimensions need their raw identity until collision detection has
    # compared it with the scrubbed key. Passing the already-walked document
    # would replace a second colliding key with a synthetic field name and
    # silently defeat that guard. `_ingest_rewards` scrubs every dimension
    # before persistence and stores no other trial content.
    # Every invalid state is aggregate-only, and both readable states carry
    # their sidecars: the compatibility projection because it claims no
    # provenance for them, and `host_attested` because the receipt is precisely
    # what makes the END-hashed sidecars believable. Keep this guard at ingestion
    # as well as the filesystem reader so a typed internal candidate cannot
    # accidentally carry sidecars across the authority boundary.
    # An unproven Docker-lane trial carries them only when its reader read them.
    sidecars_allowed = evidence.authority in (
        "host_attested",
        "batch_attested",
        "legacy_unverified",
    ) or (
        evidence.reason in UNPROVEN_EVIDENCE_REASONS and evidence.reward_details_present
    )
    if evidence.authority == "absent":
        # Cancellation owns the scope even if Harbor or a partial writer left a
        # numeric aggregate, error document, or criterion document behind.
        await session.execute(
            sa.delete(TrialReward).where(TrialReward.trial_id == trial_id)
        )
        await session.execute(
            sa.delete(TrialCriterionResult).where(
                TrialCriterionResult.trial_id == trial_id
            )
        )
        n_rewards = 0
    else:
        n_rewards = await _ingest_rewards(
            session,
            trial_id,
            timeout_zero_view(trial_result)
            if timeout_zero and attempt_failure is None
            else trial_result,
            reward_errors=reward_errors if sidecars_allowed else None,
            scrub=scrub,
            attempt_failure=attempt_failure,
        )
        # A failed attempt (166) is not a scored result: suppress its criterion
        # sidecar too, so /trials never renders pass/fail rows for it.
        details_allowed = sidecars_allowed and attempt_failure is None
        await _ingest_criterion_results(
            session,
            trial_id,
            trial_result,
            reward_details=reward_details if details_allowed else None,
            has_sidecar=evidence.reward_details_present and details_allowed,
            exception_type=effective_exception_type,
            attempt_failed=attempt_failure is not None,
            scrub=scrub,
        )
        if sidecars_allowed and evidence.transcript_projection_decided:
            await record_projection(
                session,
                trial_id,
                _run_scrubbed_projection(evidence.transcript_projection, scrub),
            )

    costed = False
    if any(v is not None for v in (n_input, n_cache, n_output, cost)) or (
        previous_trial is not None and previous_trial.ledger_trial_id is not None
    ):
        cost_values = {
            "trial_id": trial_id,
            "job_id": job_id,
            "user_id": submitted_by,
            "model_name": model_info.get("name"),
            "n_input_tokens": n_input,
            "n_cache_tokens": n_cache,
            "n_output_tokens": n_output,
            "cost_usd": cost,
            "cost_measurement_source": cost_source,
            "litellm_key": litellm_key,
            "credential_id": credential_id,
            # The trial is authoritative on replay. A costless first ingest
            # may gain a cost row later, but the two provenance facts must not
            # diverge merely because the caller now declares another source.
            "credential_source": persisted_source,
        }
        # Primary-keyed on trial_id, so `CostMeter.record`'s idempotency
        # requirement is enforced by the database rather than remembered.
        await session.execute(
            pg_insert(CostAttribution)
            .values(**cost_values)
            .on_conflict_do_update(
                index_elements=[CostAttribution.trial_id],
                set_={
                    key: value
                    for key, value in cost_values.items()
                    if key != "credential_source"
                },
            )
        )
        costed = True

    return n_rewards, costed


async def storable_criterion_rows(
    session: AsyncSession,
    trial_id: UUID,
    reward_details: Mapping[str, Any] | None,
    *,
    scrub: Callable[[str], str],
) -> list[CriterionResult]:
    """The criterion rows these details would store: parsed, and bound to the
    trial's terminal dimensions. Empty when either check fails."""
    try:
        rows = parse_reward_details(reward_details, scrub=scrub)
    except InvalidRewardDetails:
        # A present but invalid terminal document is authoritative absence,
        # never permission to retain an older grader's criterion rows.
        logger.warning("invalid reward details for trial %s", trial_id)
        return []
    if not rows:
        return []
    terminal_dimensions = set(
        await session.scalars(
            sa.select(TrialReward.dimension).where(TrialReward.trial_id == trial_id)
        )
    )
    if any(row.dimension not in terminal_dimensions for row in rows):
        logger.warning(
            "reward details do not bind to terminal dimensions for trial %s", trial_id
        )
        return []
    return rows


def criterion_row_values(trial_id: UUID, row: CriterionResult) -> dict[str, Any]:
    """Database values for a validated criterion from ingest or historical repair."""
    return {"trial_id": trial_id, **asdict(row), "status": row.status.value}


async def _ingest_criterion_results(
    session: AsyncSession,
    trial_id: UUID,
    trial_result: dict[str, Any],
    *,
    reward_details: Mapping[str, Any] | None,
    has_sidecar: bool,
    exception_type: object,
    attempt_failed: bool = False,
    scrub: Callable[[str], str],
) -> None:
    """Replace criterion rows only from typed terminal evidence."""
    verifier_result = trial_result.get("verifier_result")
    explicit_void = bool(exception_type) and verifier_result is None
    # A failed attempt (166) still runs the delete so a prior scored ingest's
    # criterion rows do not survive a failed retry or regrade.
    if not has_sidecar and not explicit_void and not attempt_failed:
        return

    rows = (
        await storable_criterion_rows(session, trial_id, reward_details, scrub=scrub)
        if has_sidecar
        else []
    )

    await session.execute(
        sa.delete(TrialCriterionResult).where(TrialCriterionResult.trial_id == trial_id)
    )
    if rows:
        await session.execute(
            sa.insert(TrialCriterionResult),
            [criterion_row_values(trial_id, row) for row in rows],
        )


async def _ingest_rewards(
    session: AsyncSession,
    trial_id: UUID,
    trial_result: dict[str, Any],
    *,
    reward_errors: Mapping[str, Any] | None,
    scrub: Callable[[str], str] = shape_scrub,
    attempt_failure: AttemptFailure | None = None,
) -> int:
    """Persist root and step rewards, replacing authoritative prior grades.
    A failed attempt rewrites scored dimensions into agent_failed errors."""
    rewards: dict[str, dict[str, Any]] = {}
    raw_dimensions: dict[str, str] = {}

    def add(dimension: object, row: dict[str, Any]) -> None:
        if (
            attempt_failure is not None
            and row.get("status") == RewardStatus.SCORED.value
        ):
            row = {
                **row,
                "value": None,
                "status": RewardStatus.ERRORED.value,
                "error": attempt_failure.code,
                "kind": "agent_failed",
            }
        raw_dimension = str(dimension)
        safe_dimension = scrub(raw_dimension)
        previous_raw = raw_dimensions.get(safe_dimension)
        if previous_raw is not None and previous_raw != raw_dimension:
            raise ValueError("reward dimensions collide after credential redaction")
        row = {**row, "dimension": safe_dimension}
        if safe_dimension in rewards and rewards[safe_dimension] != row:
            raise ValueError("duplicate reward dimension has conflicting values")
        raw_dimensions[safe_dimension] = raw_dimension
        rewards[safe_dimension] = row

    # A proven failed attempt rewrites duplicate scores to the same errored row.
    numeric_dimensions, authoritative = collect_reward_dimensions(
        trial_result, failed_attempt_rewrite=attempt_failure is not None
    )
    for dimension, value in numeric_dimensions.items():
        add(
            dimension,
            {
                "trial_id": trial_id,
                "value": value,
                "status": RewardStatus.SCORED.value,
                "error": None,
                "attempts": None,
                "kind": None,
            },
        )

    error_outcomes = reward_errors
    if isinstance(error_outcomes, Mapping):
        authoritative = True
    elif error_outcomes is None:
        error_outcomes = {}
    else:
        raise ValueError("reward error outcomes must be an object")
    for dimension, outcome in error_outcomes.items():
        if not isinstance(dimension, str) or not isinstance(outcome, dict):
            raise ValueError("reward error outcomes must use string object entries")
        error = outcome.get("error")
        if outcome.get("status") != RewardStatus.ERRORED.value:
            raise ValueError("reward error outcome must have errored status")
        if not isinstance(error, str) or not error.strip():
            raise ValueError("reward error outcome must contain an error")
        attempts = outcome.get("attempts")
        if attempts is not None and (
            isinstance(attempts, bool) or not isinstance(attempts, int) or attempts < 0
        ):
            raise ValueError("reward error attempts must be non-negative integers")
        kind = normalize_reward_error_kind(outcome.get("kind"))
        safe_dimension = scrub(dimension)
        existing = rewards.get(safe_dimension)
        if (
            kind == "aggregate"
            and raw_dimensions.get(safe_dimension) == dimension
            and existing is not None
            and (
                existing["status"] == RewardStatus.SCORED.value
                # A failed attempt already rewrote this score to errored (166).
                or existing.get("kind") == "agent_failed"
            )
        ):
            continue
        add(
            dimension,
            {
                "trial_id": trial_id,
                "value": None,
                "status": RewardStatus.ERRORED.value,
                "error": scrub(error),
                "attempts": attempts,
                "kind": kind,
            },
        )

    # A failed attempt is authoritative about its own failure, so it clears a
    # prior scored reward map even when it carries no new rewards (166).
    if attempt_failure is not None:
        authoritative = True
    # Replace rather than merge only when a regrade produced an authoritative
    # scored/error map. Partial Harbor payloads are also re-ingested after
    # collection failures; absence there says nothing about prior grades and
    # must not erase rows already stored from complete evidence.
    if not authoritative:
        return 0
    await session.execute(
        sa.delete(TrialReward).where(TrialReward.trial_id == trial_id)
    )
    if rewards:
        await session.execute(sa.insert(TrialReward), list(rewards.values()))
    return len(rewards)


async def _intern_agent(
    session: AsyncSession, agent_info: dict[str, Any]
) -> UUID | None:
    name = agent_info.get("name")
    if not name:
        return None
    if not isinstance(name, str):
        raise ValueError("agent name must be a string")
    version = agent_info.get("version") or "unknown"
    if not isinstance(version, str):
        raise ValueError("agent version must be a string")
    statement = (
        pg_insert(Agent)
        .values(name=name, version=version)
        # DO NOTHING would return no row on a conflict, forcing a second query.
        # A no-op UPDATE returns the existing row, which is the id we need.
        .on_conflict_do_update(
            index_elements=[Agent.name, Agent.version], set_={"name": name}
        )
        .returning(Agent.agent_id)
    )
    return await session.scalar(statement)


async def prelock_trial_identities(
    session: AsyncSession,
    trial_results: list[dict[str, Any]],
    *,
    scrub: Callable[[str], str] = shape_scrub,
) -> None:
    """Lock shared identities in deterministic agent-then-model order."""
    agents: set[tuple[str, str]] = set()
    models: set[tuple[str, str]] = set()
    for trial_result in trial_results:
        try:
            stripped_trial = strip_reserved_fields(trial_result)
            scrubbed_trial = _scrubbed(stripped_trial, scrub)
        except (TypeError, ValueError, OverflowError, RecursionError):
            continue
        if not isinstance(scrubbed_trial, dict):
            continue
        agent_info = scrubbed_trial.get("agent_info")
        if not isinstance(agent_info, dict):
            continue
        name = agent_info.get("name")
        if isinstance(name, str) and name:
            version = agent_info.get("version") or "unknown"
            if isinstance(version, str):
                agents.add((name, version))
        model_info = agent_info.get("model_info")
        if not isinstance(model_info, dict):
            continue
        model_name = model_info.get("name")
        if isinstance(model_name, str) and model_name:
            provider = model_info.get("provider") or UNKNOWN_PROVIDER
            if isinstance(provider, str):
                models.add((model_name, provider))

    # Lock stripes bound shared-lock-table use for large imports. Deliberate
    # stripe collisions only serialize otherwise independent imports.
    for kind, identities in (("agent", agents), ("model", models)):
        lock_keys = sorted(
            {_runtime_identity_lock_key(kind, identity) for identity in identities}
        )
        for lock_key in lock_keys:
            await _lock_runtime_identity(session, lock_key)


_RUNTIME_IDENTITY_LOCK_STRIPES = 256


def _runtime_identity_lock_key(kind: str, identity: tuple[str, str]) -> int:
    identity_material = json.dumps(
        [kind, *identity],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode()
    stripe = (
        int.from_bytes(hashlib.sha256(identity_material).digest()[:8], "big")
        % _RUNTIME_IDENTITY_LOCK_STRIPES
    )
    lock_material = json.dumps(
        ["ge-runtime-identity-lock-v2", kind, stripe], separators=(",", ":")
    ).encode()
    return int.from_bytes(
        hashlib.sha256(lock_material).digest()[:8], "big", signed=True
    )


async def _lock_runtime_identity(session: AsyncSession, lock_key: int) -> None:
    await session.execute(sa.select(sa.func.pg_advisory_xact_lock(lock_key)))


async def _intern_model(
    session: AsyncSession, model_info: dict[str, Any]
) -> UUID | None:
    name = model_info.get("name")
    if not name:
        return None
    if not isinstance(name, str):
        raise ValueError("model name must be a string")
    # Harbor's own fallback when `-m gpt-5.4` is passed with no provider prefix.
    # Reusing their sentinel keeps the unique constraint working: NULLs do not
    # conflict with each other, so a nullable provider interns duplicates.
    provider = model_info.get("provider") or UNKNOWN_PROVIDER
    if not isinstance(provider, str):
        raise ValueError("model provider must be a string")
    statement = (
        pg_insert(Model)
        .values(name=name, provider=provider)
        .on_conflict_do_update(
            index_elements=[Model.name, Model.provider], set_={"name": name}
        )
        .returning(Model.model_id)
    )
    return await session.scalar(statement)


def _token_cost_totals(
    trial_result: dict[str, Any],
) -> tuple[int | None, int | None, int | None, float | None]:
    """Sum Harbor's per-agent contexts only when every expected step reports the field.
    Input includes cache; missing measurements never become measured zero."""
    steps = trial_result.get("step_results")
    if isinstance(steps, list) and steps:
        contexts = [
            step.get("agent_result") if isinstance(step, Mapping) else None
            for step in steps
        ]
    else:
        contexts = [trial_result.get("agent_result")]
    totals = []
    for field in ("n_input_tokens", "n_cache_tokens", "n_output_tokens", "cost_usd"):
        read = atif_number if field == "cost_usd" else atif_count
        values = [
            read(context, field) if isinstance(context, Mapping) else None
            for context in contexts
        ]
        totals.append(
            sum(value for value in values if value is not None)
            if all(value is not None for value in values)
            else None
        )
    return (
        _int_or_none(totals[0]),
        _int_or_none(totals[1]),
        _int_or_none(totals[2]),
        totals[3],
    )


def _harbor_cost_evidence(
    record: Mapping[str, Any], retained: Mapping[str, Any] | None
) -> tuple[float | None, bool]:
    """Read Harbor cost and identify zeros without retained currency evidence."""
    steps = record.get("step_results")
    contexts = (
        [
            step.get("agent_result") if isinstance(step, Mapping) else None
            for step in steps
        ]
        if isinstance(steps, list) and steps
        else [record.get("agent_result")]
    )
    costs = [
        atif_number(context, "cost_usd") if isinstance(context, Mapping) else None
        for context in contexts
    ]
    if any(value is None for value in costs):
        return None, False
    total = atif_number(
        {"cost": sum(value for value in costs if value is not None)}, "cost"
    )
    if retained is None:
        return total, False
    expected = retained.get("total_trajectories", 0)
    if (
        expected <= 0
        or len(contexts) != expected
        or retained.get("cost_usd_covered_trajectories", 0) >= expected
    ):
        return total, False
    zeros = sum(value == 0 for value in costs)
    confirmed_zeros = sum(
        atif_number(trajectory.get("metrics", {}), "total_cost_usd") == 0
        for trajectory in retained.get("trajectories", [])
        if isinstance(trajectory, Mapping)
        and isinstance(trajectory.get("metrics"), Mapping)
    )
    return total, zeros > confirmed_zeros


def atif_number(metrics: Mapping[str, Any], field: str) -> float | None:
    value = metrics.get(field)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) and number >= 0 else None


def atif_count(metrics: Mapping[str, Any], field: str) -> int | None:
    value = metrics.get(field)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _per_trial_gateway_usage(
    usage: GatewayUsage | None, n_trials: int
) -> GatewayUsage | None:
    """The gateway logs cost per job key; only a one-trial job can own it (166).
    Review C2: applying it per trial multiplied cost by the round count."""
    return usage if usage is not None and n_trials == 1 else None


def _successful_gateway_requests(usage: GatewayUsage | None) -> int | None:
    """Requests a model answered: a request the provider refused reached none.
    Job-scoped on purpose, so a sibling trial's calls never fail this one."""
    if usage is None:
        return None
    return max(usage.requests - usage.failed_requests, 0)


def _gateway_metered_cost(
    usage: GatewayUsage | None, n_trials: int
) -> tuple[float | None, CostMeasurementSource | None]:
    """A self-hosted model's cost: what the gateway metered at its entry's price, never
    the harness's guess. A job that spent nothing cost each of its trials nothing."""
    if usage is None or usage.requests == 0:
        return None, None
    if n_trials == 1 or usage.spend_usd == 0:
        return usage.spend_usd, CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT
    return None, None


def _merge_gateway_usage(
    n_input: int | None,
    n_output: int | None,
    cost: float | None,
    cost_source: CostMeasurementSource | None,
    usage: GatewayUsage | None,
) -> tuple[int | None, int | None, float | None, CostMeasurementSource | None]:
    """The gateway's per-key log fills counters a harness left at zero (166)."""
    if usage is None or usage.requests == 0:
        return n_input, n_output, cost, cost_source
    if not n_input:
        n_input = usage.prompt_tokens
    if not n_output:
        n_output = usage.completion_tokens
    if not cost and usage.spend_usd > 0:
        cost = usage.spend_usd
        cost_source = CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT
    return n_input, n_output, cost, cost_source


def _merge_atif_metrics(
    n_input: int | None,
    n_cache: int | None,
    n_output: int | None,
    cost: float | None,
    metrics: Mapping[str, Any] | None,
) -> tuple[
    int | None,
    int | None,
    int | None,
    float | None,
    CostMeasurementSource | None,
]:
    """Fill missing Harbor totals from retained ATIF without inventing fields."""
    source = CostMeasurementSource.HARBOR_CONTEXT if cost is not None else None
    if metrics is None:
        return n_input, n_cache, n_output, cost, source
    atif_cost = (
        None if cost_is_estimated(metrics) else atif_number(metrics, "total_cost_usd")
    )
    if atif_cost is not None and (cost is None or cost == 0):
        cost = atif_cost
        source = CostMeasurementSource.ATIF_FINAL_METRICS
    return (
        n_input if n_input is not None else atif_count(metrics, "total_prompt_tokens"),
        n_cache if n_cache is not None else atif_count(metrics, "total_cached_tokens"),
        n_output
        if n_output is not None
        else atif_count(metrics, "total_completion_tokens"),
        cost,
        source,
    )


def _int_or_none(value: float | None) -> int | None:
    return None if value is None else int(value)


def _uuid(value: Any) -> UUID | None:
    if isinstance(value, UUID):
        return value
    if isinstance(value, str):
        try:
            return UUID(value)
        except ValueError:
            return None
    return None


def _timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


def _digest(value: Any) -> str | None:
    """Keep a digest only if it is well-formed `sha256:<64 hex>`.

    A malformed one would fail the table's CHECK constraint and take the whole
    ingest down with it. Losing the join for one trial is better than losing
    the job's results.
    """
    if not isinstance(value, str):
        return None
    algo, _, hexdigest = value.partition(":")
    if algo == "sha256" and len(hexdigest) == 64:
        return value
    return None
