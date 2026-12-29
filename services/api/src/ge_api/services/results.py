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
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from functools import partial
from pathlib import Path
from types import MappingProxyType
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
    JobEnv,
    JobGatewayRoute,
    JobModelRoute,
    JobSubmission,
    JobTeamSeat,
    Model,
    Task,
    Trial,
    TrialCriterionResult,
    TrialReward,
    TrialTeamMember,
)
from ge_api.services.bundles import harbor_content_digest_from_entries
from ge_api.services.effective_effort import (
    SEAT_COLUMNS,
    observed_team_levels,
    record_default_efforts,
)
from ge_api.services.evaluation_config import (
    JUDGE_ENV_NAMES,
    PROVIDER_DEFAULT,
    RETAINED_REASONING_EFFORTS_KEY,
    TeamClasses,
    UnrecordedReason,
    configuration_columns,
    configuration_credential_source,
    evaluate_configuration,
    judge_credential_exposed_to_agent,
    judge_model_exposed_to_agent,
    predates_gcp_role_isolation,
    team_lineup,
)
from ge_api.services.evaluation_config_lineage import (
    EVALUATION_CREDENTIALS,
    MEMBER_FACTS,
    FrozenCompaction,
    ModelParameters,
    load_job_team_seat_rows,
    load_run_teams,
    member_seat_config_map,
    package_credential_sources,
    package_launch,
    route_frozen_compaction,
    route_model_parameters,
    scoring_seats,
    self_hosted_route_facts,
    source_agent_quantization,
    team_operator_classes,
    team_seat_config_map,
)
from ge_api.services.job_serving_providers import record_trial_serving_providers
from ge_api.services.jobs import start_sh_judge_env
from ge_api.services.live_changes import notify_leaderboard_pages
from ge_api.services.payload_patch import patch_payload
from ge_api.services.reasoning_effort_backfill import source_trial_id
from ge_api.services.regrade import (
    PackageCopySpec,
    expected_source_task_digest,
    has_provenance_decision,
    proven_source_identity,
    provenance_failure,
    recorded_source_failures,
    resolve_regrade_roots,
    source_agent_requests,
    source_agent_trial_failure,
    source_agent_trial_payloads,
    source_job_trial_counts,
    source_package_copy,
    unknown_source_agent_failure,
)
from ge_api.services.replacement_failure import (
    ask_demotion,
    fail_replacements_of,
    fail_stored_attempt,
    inherited_from_source,
    uncut,
)
from ge_api.services.replacement_recheck import ask_recheck
from ge_api.services.retained_agent_metadata import (
    _MAX_ATIF_BYTES as _MAX_ATIF_BYTES,
)
from ge_api.services.retained_agent_metadata import (
    _MAX_RETAINED_SESSION_FILES as _MAX_RETAINED_SESSION_FILES,
)
from ge_api.services.retained_agent_metadata import (
    _MAX_RETAINED_STEP_ENTRIES as _MAX_RETAINED_STEP_ENTRIES,
)
from ge_api.services.retained_agent_metadata import (
    _agent_directories as _agent_directories,
)
from ge_api.services.retained_agent_metadata import (
    _atif_document as _atif_document,
)
from ge_api.services.retained_agent_metadata import (
    _atif_documents as _atif_documents,
)
from ge_api.services.retained_agent_metadata import (
    _collect_agent_metadata as _collect_agent_metadata,
)
from ge_api.services.retained_agent_metadata import (
    _collect_reasoning_efforts as _collect_reasoning_efforts,
)
from ge_api.services.retained_agent_metadata import (
    _collect_retained_agent_evidence as _collect_retained_agent_evidence,
)
from ge_api.services.retained_agent_metadata import (
    _consistent_trajectory_agent as _consistent_trajectory_agent,
)
from ge_api.services.retained_agent_metadata import (
    _reported_agent as _reported_agent,
)
from ge_api.services.retained_agent_metadata import (
    _resolved_model_name as _resolved_model_name,
)
from ge_api.services.retained_agent_metadata import (
    _RetainedSessionBudget as _RetainedSessionBudget,
)
from ge_api.services.retained_agent_metadata import (
    _session_metrics as _session_metrics,
)
from ge_api.services.retained_agent_metadata import (
    _step_entries as _step_entries,
)
from ge_api.services.retained_agent_metadata import (
    _trajectory_agent as _trajectory_agent,
)
from ge_api.services.retained_agent_metadata import (
    atif_count as atif_count,
)
from ge_api.services.retained_agent_metadata import (
    atif_number as atif_number,
)
from ge_api.services.retained_agent_metadata import (
    collect_atif_final_metrics as collect_atif_final_metrics,
)
from ge_api.services.retained_agent_metadata import (
    collect_reasoning_efforts as collect_reasoning_efforts,
)
from ge_api.services.retained_agent_metadata import (
    collect_retained_agent_metadata as collect_retained_agent_metadata,
)
from ge_api.services.retained_agent_metadata import (
    collect_retained_agent_metrics as collect_retained_agent_metrics,
)
from ge_api.services.retained_job_metrics import (
    AGENT_TRIAL_NAME_KEY as AGENT_TRIAL_NAME_KEY,
)
from ge_api.services.retained_job_metrics import (
    PARTIAL_TRIAL_COST_KEY,
    copied_harness_estimate_cost,
    harbor_inventory_matches,
    project_retained_job_metrics,
    settled_cost,
)
from ge_api.services.retained_job_metrics import (
    _harbor_cost_evidence as _harbor_cost_evidence,
)
from ge_api.services.retained_job_metrics import (
    _token_cost_totals as _token_cost_totals,
)
from ge_api.services.retained_metrics import (
    RetainedPricingCache,
    combine_trial_summaries,
    estimate_retained_cost,
)
from ge_api.services.runs import runs_team
from ge_api.services.trial_policy import (
    agent_step_count,
    recorded_agent,
    timeout_grade_evidence,
)
from ge_cli_core.harbor.pin import running_harbor_commit
from ge_cli_core.harbor.reward_errors import (
    collect_reward_errors,
    invalid_reward_errors,
    normalize_reward_error_kind,
)
from ge_cli_core.harbor.safe_read import (
    ConfinedReadRefusedError,
    read_confined_text,
    resolve_chosen_root,
)
from ge_cli_core.models.model_shapes import SELF_HOSTED_MODEL_PREFIX
from ge_cli_core.scrubber import scrub as shape_scrub
from ge_cli_core.scrubber import scrub_structure
from ge_cli_core.team import TEAM_HARNESS, normalize_member_labels
from ge_core.adapters.model_catalogs import ModelCatalogService
from ge_core.bundle import (
    DIGEST_FILES,
    open_bundle,
    read_bundle_files,
    task_reference_digest,
)
from ge_core.gcp_batch.manifest import BatchPhase
from ge_core.gcp_batch.start_sh import START_SH_KEY
from ge_core.harbor.attempt_outcome import (
    ATTEMPT_FAILURE_KEY,
    ATTEMPT_OUTCOME_KEY,
    GATEWAY_USAGE_KEY,
    REFUSAL,
    SCORE_REASON_KEY,
    AttemptFailure,
    budget_zero_key,
    classify_agent_phase,
    classify_agent_record,
    classify_collection_lost,
    classify_grader_attestation,
    classify_grader_refusal,
    classify_score_reason,
    classify_step_failures,
    classify_team_checkout_failure,
    classify_verifier_phase,
    collect_agent_final_message,
    collect_agent_model_call_evidence,
    collect_team_checkout_failure,
    collect_verifier_stdout,
    graded_agent_error,
    recorded_agent_failure,
    refusal_scored_zero,
    zero_reward_view,
)
from ge_core.harbor.batch_evidence import (
    BATCH_INVALID_REASONS,
    agent_phase_result,
    agent_phase_trial_dir,
    agent_phase_window,
    batch_job_dir,
    has_any_rewards,
    inspect_batch_runs,
    read_batch_handle,
)
from ge_core.harbor.evidence import (
    UNPROVEN_EVIDENCE_REASONS,
    EvidenceAuthority,
    EvidenceReason,
    FilesystemEvidence,
    holds_rewards,
    inspect_completed_runs,
    reconcile_completed_runs,
    strip_reserved_fields,
)
from ge_core.harbor.harness_releases import (
    VersionCheck,
    bare_version,
    check_reported_version,
    harness_release,
    pinned_version,
)
from ge_core.harbor.regrade_policy import (
    HARBOR_COMMIT_KEY,
    SOURCE_AGENT_OUTCOME_UNKNOWN,
    collection_lost,
    harbor_cancelled,
    source_agent_refusal,
)
from ge_core.harbor.reward_details import (
    CriterionResult,
    InvalidRewardDetails,
    merge_reward_detail_document,
    parse_reward_details,
)
from ge_core.harbor.reward_dimensions import (
    collect_reward_dimensions,
    is_fatal_egress_trial,
)
from ge_core.harbor.team_evidence import (
    PlannedSeatSpec,
    TeamMemberEvidence,
    TeamUsageSummary,
    is_team_trial_payload,
    merge_team_member_evidence,
    parse_team_evidence,
    planned_roster,
)
from ge_core.harbor.trajectory_metrics import (
    HUB_COVERAGE_FIELDS,
    METRIC_FIELDS,
    MISSING_INVENTORY,
    RETAINED_METRICS_KEY,
    checked_cache_writes,
    complete_metrics,
    cost_is_estimated,
    harness_estimate_total,
    with_known_trial_cost,
    with_known_trial_tokens,
    with_measured_trial_cost,
    with_recorded_job_cost,
)
from ge_core.harbor.verifier_details import (
    MAX_COMPANION_BYTES,
    InvalidVerifierDetails,
    collect_verifier_details,
    companion_patterns,
)
from ge_core.layer_manifest import LayerManifestError
from ge_core.models.common import DIGEST_PATTERN
from ge_core.models.credential import (
    CredentialKind,
    CredentialProvider,
    CredentialRole,
    credential_source_for,
)
from ge_core.models.market import CredentialSource
from ge_core.models.trial import CostMeasurementSource, RewardStatus
from ge_core.ports.gateway_route import GatewayUsage
from ge_core.ports.storage import ObjectStorage
from ge_core.task_tree import ManifestPath, TaskPath, load_manifest_tree

logger = logging.getLogger(__name__)

_AGENT_CREDENTIAL_PROVIDER_UNSET = object()
_JUDGE_CREDENTIAL_SOURCE_UNSET = object()
_JUDGE_CREDENTIAL_PROVIDER_UNSET = object()
_JUDGE_CREDENTIAL_EXPOSURE_UNSET = object()
_USES_GATEWAY_ROUTE_UNSET = object()
_AGENT_ROUTE_UNSET = object()
_JUDGE_MODEL_EXPOSURE_UNSET = object()
_JOB_TEAM_SEATS_UNSET = object()
_VALID_TEAM_LIFECYCLE_STATUSES = frozenset(
    {"completed", "unassigned", "startup_failed", "errored", "timed_out", "unknown"}
)
_DIGEST_RE = re.compile(DIGEST_PATTERN)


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
#: The known amounts of a summary: input, cached and output tokens, then the cost.
_KNOWN_AMOUNTS = tuple(f"known_{field}" for _, field in METRIC_FIELDS)
_EVIDENCE_AUTHORITY = "_ge_evidence_authority"
_GRADER_WINDOW = "_ge_grader_window"
_EVIDENCE_REASON = "_ge_evidence_reason"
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
        "batch_regrade_agent_elsewhere",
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
        evidence.reason == "verifier_isolation_unproven"
        and trial.get("verifier_environment_mode") == "shared"
    )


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
    #: The task digest that agent trial's `lock.json` names, when it names one.
    agent_lock_digest: str | None = None
    #: Whether the trial was read from a Batch phase tree, which keeps its agent trial.
    batch_tree: bool = False
    receipt_digest: str | None = None
    replay_payload_hmac: Callable[[object], str | None] | None = None
    #: Batch regrade trial's own window; the row carries the agent trial's.
    grader_window: Mapping[str, Any] | None = None
    agent_trial_name: str | None = None
    #: The Harbor commit that wrote the record, for a run the platform launched.
    harbor_commit: str | None = None
    #: Nothing scored and the agent run's artifact copy failed (`collection_lost`).
    collection_lost: bool = False
    #: Team repo checkout failed before grading (`sandbox-ledger.jsonl`).
    team_checkout_failure: str | None = None
    #: Per-seat team evidence parsed from hub logs and seat trajectories.
    team_members: tuple[TeamMemberEvidence, ...] = ()
    #: Trial-wide usage parsed from `agent/hub/usage.json`.
    team_usage: TeamUsageSummary | None = None
    #: True when hub/trajectory files (not result metadata alone) supplied members.
    team_evidence_authoritative: bool = False
    #: Lock-first grader task digest read from `lock.json`.
    grader_task_digest: str | None = None
    #: Lock-first explicit rubric revision read from `lock.json`.
    rubric_revision: str | None = None

    @property
    def allow_budget_zero(self) -> bool:
        """Allow synthetic zeros when the lane's grader evidence supports them."""
        if not timeout_grade_evidence(self.authority):
            return False
        if (
            self.batch_tree
            or self.authority == "batch_attested"
            or self.reason in BATCH_INVALID_REASONS
        ):
            return self.reward_details_present and (
                self.authority == "batch_attested"
                or self.reason == "batch_regrade_agent_elsewhere"
            )
        return self.authority != "invalid" or self.reward_details_present

    @property
    def source_agent(self) -> _SourceAgentEvidence:
        """The agent record, lock digest and whether a Batch tree held the trial, as the
        regrade source check reads them."""
        return _SourceAgentEvidence(
            self.agent_record, self.agent_lock_digest, self.batch_tree
        )


@dataclass(frozen=True, slots=True)
class _SourceAgentEvidence:
    """The retained agent trial a regrade's source failure is checked against."""

    record: Mapping[str, Any] | None
    lock_digest: str | None
    batch_tree: bool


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
        "unsupported attested evidence reason",
        "unsupported invalid evidence reason",
    }:
        return "invalid-evidence-authority"
    if "team member" in message and "collide after credential redaction" in message:
        return "team-member-collision"
    if "team member" in message:
        return "invalid-team-member"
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
    expected_task_digests: frozenset[str] | None = None,
    read_agent_lock: bool = False,
) -> _TrialReadBatch:
    """Read trials and retain an explicit count of files that could not parse; read
    the agent trial's lock only with *read_agent_lock*, since a failed read raises."""
    if output_dir is None:
        return _TrialReadBatch([], 0)
    if isinstance(output_dir, ManifestPath):
        root: TaskPath = output_dir
        if not root.is_dir():
            return _TrialReadBatch([], 0)
    else:
        raw_root = Path(output_dir)
        if not raw_root.is_dir():
            return _TrialReadBatch([], 0)
        try:
            root = resolve_chosen_root(raw_root)
        except OSError:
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
            raw_payload = json.loads(read_confined_text(result_path, root=root))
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
    # `batch_job_dir` found `<job_dir>/<phase>/jobs/<job_id>`, so this names the phase.
    grader_tree = batch_tree and root.parent.parent.name == BatchPhase.GRADER.value
    batch_handle = read_batch_handle(batch_root) if batch_root is not None else None
    batch_phase_digests = (
        (batch_handle.agent.output_digest, batch_handle.grader.output_digest)
        if batch_handle is not None and batch_handle.grader is not None
        else None
    )
    # Only platform runs get a commit: the VM's own report on Batch, this worker's
    # install on a local lane, and none for a folder read for no job (an import).
    # A local ingest after a worker redeploy gets the new commit (a one-ingest window),
    # and `runner.harbor_bin` defaults to this install's own `harbor` executable.
    harbor_commit = None
    if expected_platform_job_id is not None and batch_handle is not None:
        harbor_commit = (batch_handle.grader or batch_handle.agent).harbor_commit
    elif expected_platform_job_id is not None and not batch_tree:
        harbor_commit = running_harbor_commit()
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
            expected_task_digests=expected_task_digests,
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
    session_budget = _RetainedSessionBudget.create()
    for result_path, payload, trial_id in parsed:
        evidence = evidence_by_trial_id[trial_id]
        digest, lock_grader_digest, lock_rubric_revision = _read_lock_metadata(
            result_path.parent / "lock.json", root=root
        )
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
        team_members: tuple[TeamMemberEvidence, ...] = ()
        team_usage: TeamUsageSummary | None = None
        team_evidence_authoritative = False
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
                root=root,
            )
            # An ordinary completed filesystem snapshot remains authoritative
            # even when no details file exists, so replay clears stale rows.
            reward_details = collected_details or {}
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
        elif evidence.reason in (
            "batch_grader_incomplete",
            "batch_regrade_agent_elsewhere",
        ):
            # Diagnosis only: names why the judge did not score; never a score.
            verifier_stdout = collect_verifier_stdout(result_path.parent)
        if verifier_files or (agent_record is not None and agent_trial is not None):
            retained_metrics, reasoning_efforts, trajectory_agent, logged = (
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
            team_payload = agent_record if agent_record is not None else payload
            if _is_team_payload(payload) or _is_team_payload(team_payload):
                parsed_team = parse_team_evidence(
                    agent_trial or result_path.parent, team_payload, logged=logged
                )
                team_members = parsed_team.members
                team_usage = parsed_team.usage
                team_evidence_authoritative = parsed_team.has_artifact_evidence
        # A Batch regrade's agent phase made the copy, so read its record and folder;
        # a grader whose agent phase is unresolved holds no copy of its own to judge.
        copy_source: tuple[TaskPath, Mapping[str, Any]] | None
        if agent_trial is not None and agent_record is not None:
            copy_source = (agent_trial, agent_record)
        elif grader_tree:
            copy_source = None
        else:
            copy_source = (result_path.parent, payload)
        # Cancellation owns its outcome, whether the inspector read the receipt or
        # refused the cancelled phase first (`batch_phase_not_succeeded`).
        cancelled = evidence.authority == "absent" or harbor_cancelled(payload)
        # Review findings shown invalid: neither `batch_grader_incomplete` nor a split
        # grader's exception outranks a lost copy. Harbor's regrade refuses a failed or
        # missing source copy before any verifier runs (_validate_artifact_coverage),
        # so that grader's only exception is the RegradeError (STA-170 P4 ruling).
        lost = (
            not cancelled
            and copy_source is not None
            and not has_any_rewards(payload)
            and collection_lost(*copy_source)
        )
        team_checkout_failure = (
            None
            if cancelled
            else collect_team_checkout_failure(agent_trial or result_path.parent)
        )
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
                    agent_lock_digest=(
                        _read_lock_digest(agent_trial / "lock.json", root=batch_root)
                        if agent_trial is not None and read_agent_lock
                        else None
                    ),
                    batch_tree=batch_tree,
                    receipt_digest=evidence.receipt_digest,
                    grader_window=grader_windows.get(result_path),
                    agent_trial_name=agent_trial.name if agent_trial else None,
                    harbor_commit=harbor_commit,
                    collection_lost=lost,
                    team_checkout_failure=team_checkout_failure,
                    team_members=team_members,
                    team_usage=team_usage,
                    team_evidence_authoritative=team_evidence_authoritative,
                    grader_task_digest=lock_grader_digest,
                    rubric_revision=lock_rubric_revision,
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


async def stored_roster(
    storage: ObjectStorage,
    archive_digest: str | None,
    picks: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, PlannedSeatSpec]:
    """The agents a stored version's `task.toml` starts, with a launch's *picks*; empty
    when it cannot be read."""
    if archive_digest is None:
        return {}
    try:
        files = await read_bundle_files(storage, archive_digest, ("task.toml",))
    # Review finding (another storage error stops the ingest) shown invalid: the worker
    # rolls back and tries it again. Caught here, the trial would be stored with no plan
    # for good. `_task_trees` reads a job's manifests by the same rule.
    except (OSError, ValueError, LayerManifestError) as exc:
        logger.warning("task %s unreadable for its roster: %s", archive_digest, exc)
        return {}
    return planned_roster(files.get("task.toml", b""), picks)


async def _job_roster(
    session: AsyncSession, job_id: UUID, storage: ObjectStorage
) -> dict[str, PlannedSeatSpec]:
    """The agents a job with no seat rows was started with: its one version's or its
    graded run's, as picked. Every trial gets this plan, so several tasks have none."""
    job = await session.get(JobSubmission, job_id)
    if job is not None and job.source_agent_job_id is not None:
        job = await session.get(JobSubmission, job.source_agent_job_id)
    if job is None or (await load_job_team_seat_rows(session, [job.job_id])):
        return {}
    config = job.harbor_job_config
    paths = [
        task.get("path") if isinstance(task, Mapping) else None
        for task in config.get("tasks") or []
    ]
    if len(paths) != 1 or not isinstance(paths[0], str):
        return {}
    # Review finding (picks of another shape fail the ingest) shown invalid: submit
    # refuses a caller's `members`; only `start_sh_picks` writes them, agent by agent.
    picks = (config.get(START_SH_KEY) or {}).get("members")
    return await stored_roster(storage, task_reference_digest(paths[0]), picks)


async def _configured_task_digests(
    session: AsyncSession, job_id: UUID, storage: ObjectStorage | None
) -> frozenset[str] | None:
    """The Harbor task digests of the versions the job's config names, which a Batch
    grader may run; None when the job or its tasks are unknown (same-version rule)."""
    job = await session.get(JobSubmission, job_id)
    if job is None:
        return None
    archives = {
        digest
        for task in job.harbor_job_config.get("tasks") or []
        if isinstance(task, Mapping)
        and isinstance(task.get("path"), str)
        and (digest := task_reference_digest(task["path"])) is not None
    }
    if not archives:
        return None
    rows = (
        await session.execute(
            sa.select(Task.archive_digest, Task.digest).where(
                Task.archive_digest.in_(archives)
            )
        )
    ).all()
    digests = {digest for _, digest in rows}
    # A fork Update may move a version off the manifest a job named; that stored
    # manifest still holds the version's Harbor content, so its digest names it.
    held = set()
    for archive in archives - {archive for archive, _ in rows}:
        if storage is not None and (
            stored := await _stored_task_digest(storage, archive)
        ):
            held.add(stored)
    if held:
        digests |= set(
            await session.scalars(sa.select(Task.digest).where(Task.digest.in_(held)))
        )
    return frozenset(digests) or None


async def _stored_task_digest(storage: ObjectStorage, archive: str) -> str | None:
    """A stored manifest's Harbor digest, or None when it cannot be read."""
    try:
        async with open_bundle(storage, archive, DIGEST_FILES) as opened:
            return harbor_content_digest_from_entries(opened.root, opened.entries)
    except (OSError, ValueError, LayerManifestError) as exc:
        logger.warning("task %s unreadable for its Harbor digest: %s", archive, exc)
        return None


def _task_dir(
    trial_dir: TaskPath,
    task_trees: Mapping[str, TaskPath],
    task_bundle_root: Path | None,
    *,
    root: TaskPath | None = None,
) -> TaskPath | None:
    """The trial's task: one of the job's own stored tasks, or a directory under a
    root the caller names; the trial's recorded path only picks among them."""
    try:
        config = json.loads(
            read_confined_text(trial_dir / "config.json", root=root or trial_dir)
        )
        name = Path(config["task"]["path"]).name
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return None
    digest = task_reference_digest(name)
    if digest is not None and digest in task_trees:
        return task_trees[digest]
    bundle_root = task_bundle_root
    if bundle_root is None or name in {"", ".", ".."}:
        return None
    # Resolved containment: a symlinked bundle must not lead out of our root.
    try:
        bundle = (bundle_root / name).resolve(strict=True)
        contained = bundle.is_dir() and bundle.parent == bundle_root.resolve(
            strict=True
        )
    except OSError:
        return None
    return bundle if contained else None


def _collect_reward_details[P: TaskPath](
    trial_dir: P,
    *,
    task_trees: Mapping[str, TaskPath] | None = None,
    task_bundle_root: Path | None = None,
    task_tree: TaskPath | None = None,
    root: TaskPath | None = None,
) -> dict[str, Any] | None:
    """Read root and step details, in any registered format, by TrialReward's names."""
    read_root = root or trial_dir
    steps_dir = trial_dir / "steps"
    # Review finding shown invalid: Harbor creates each step directory on the host
    # so a task cannot replace steps/ with a link, and returning {} for the whole
    # trial on invalid details matches main's InvalidVerifierDetails contract.
    if isinstance(steps_dir, Path) and steps_dir.is_symlink():
        logger.warning("invalid symlinked steps directory at %s", steps_dir)
        return {}
    verifiers = [
        trial_dir / "verifier",
        *sorted(
            path
            for path in trial_dir.glob("steps/*/verifier")
            if (isinstance(path, Path) and path.is_symlink()) or path.is_dir()
        ),
    ]
    task_dir = (
        task_tree
        if task_tree is not None
        else _task_dir(trial_dir, task_trees or {}, task_bundle_root, root=read_root)
    )
    found = False
    collected: dict[str, Any] = {}
    for verifier in verifiers:
        prefix = None if verifier.parent == trial_dir else verifier.parent.name
        companion_root = (
            task_dir / "steps" / prefix if task_dir is not None and prefix else task_dir
        )
        try:
            document = collect_verifier_details(
                verifier, task_dir=companion_root, root=read_root
            )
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


def _credential_free(value: str | None, scrub: Callable[[str], str]) -> str | None:
    """Drop a sidecar value the run-credential scrubber would alter (Codex, PR 262)."""
    if value is None or scrub(value) != value:
        return None
    return value


def _is_team_payload(payload: Mapping[str, Any] | None) -> bool:
    """Return True for `team-harness` or explicit `team.seats` on result or steps."""
    return is_team_trial_payload(payload)


def _any_team_trial(candidates: Sequence[_TrialCandidate]) -> bool:
    """Whether a readable trial is a team's, whose Harbor sum may miss seats."""
    return any(
        (isinstance(candidate.result, dict) and _is_team_payload(candidate.result))
        or _is_team_payload(candidate.evidence.agent_record)
        for candidate in candidates
    )


def _clean_rubric_revision(value: object) -> str | None:
    """Return a stripped non-empty rubric revision string, else None."""
    if not isinstance(value, str):
        return None
    return value.strip() or None


def _sidecars_allowed(evidence: _TrialEvidence) -> bool:
    """Whether verifier/sidecar artifacts may populate grade or team evidence."""
    return evidence.authority in (
        "host_attested",
        "batch_attested",
        "legacy_unverified",
    ) or (
        evidence.reason in UNPROVEN_EVIDENCE_REASONS and evidence.reward_details_present
    )


def _team_sidecars_allowed(evidence: _TrialEvidence) -> bool:
    """A team sidecar needs evidence from its own run or the agent's record."""
    return evidence.authority != "absent" and (
        _sidecars_allowed(evidence) or evidence.agent_record is not None
    )


def _read_lock_metadata(
    lock_path: TaskPath, *, root: TaskPath | None = None
) -> tuple[str | None, str | None, str | None]:
    """Read `(task_digest, grader_task_digest, rubric_revision)` from `lock.json`;
    storage read outages propagate so ingestion retries."""
    try:
        lock = json.loads(read_confined_text(lock_path, root=root or lock_path.parent))
    except (
        FileNotFoundError,
        ConfinedReadRefusedError,
        IsADirectoryError,
        ValueError,
        RecursionError,
    ):
        return None, None, None
    if not isinstance(lock, dict):
        return None, None, None
    task = lock.get("task")
    task_digest = _digest(task.get("digest")) if isinstance(task, dict) else None
    grader = lock.get("grader")
    rubric = lock.get("rubric")
    grader_digest = (
        _digest(lock.get("grader_task_digest"))
        or (_digest(grader.get("task_digest")) if isinstance(grader, dict) else None)
        or (_digest(grader.get("digest")) if isinstance(grader, dict) else None)
        or (_digest(rubric.get("task_digest")) if isinstance(rubric, dict) else None)
        or (_digest(rubric.get("digest")) if isinstance(rubric, dict) else None)
        or task_digest
    )
    raw_rev = (
        lock.get("rubric_revision")
        or (rubric.get("revision") if isinstance(rubric, dict) else None)
        or (grader.get("rubric_revision") if isinstance(grader, dict) else None)
        or (task.get("rubric_revision") if isinstance(task, dict) else None)
    )
    return task_digest, grader_digest, _clean_rubric_revision(raw_rev)


def _read_lock_digest(
    lock_path: TaskPath, *, root: TaskPath | None = None
) -> str | None:
    """`task.digest` from `lock.json`, or None when missing, malformed, or refused;
    storage read outages propagate so ingestion retries."""
    return _read_lock_metadata(lock_path, root=root)[0]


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
    model_catalogs: ModelCatalogService | None = None,
    catalog_cache: dict[str, Any] | None = None,
    judge_usage: GatewayUsage | None = None,
) -> IngestSummary | None:
    """Validate receipt identity before backfilling derived usage. Conflicts preserve
    rows; matching ones keep grades, costs and timestamps, and may raise judge spend."""
    protected = [
        candidate
        for candidate in candidates
        if candidate.evidence.receipt_digest is not None
    ]
    if not protected:
        return None
    existing_job = await session.get(Job, job_id, populate_existing=True)
    if existing_job is None or not existing_job.has_ingested_result:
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
        stored_projection = dict(stored_job_payload)
        stored_projection.pop(RETAINED_METRICS_KEY, None)
        stored_projection.pop(PARTIAL_TRIAL_COST_KEY, None)
        job_conflict = stored_projection != bootstrap_payload
        if not job_conflict:
            # Pre-anchor rows may gain only the keyed identity. Exact equality of
            # the already-scrubbed projection prevents this repair from storing
            # bytes hidden by a changed credential set.
            await patch_payload(
                session, existing_job, {_EVIDENCE_JOB_HMAC: job_replay_hmac}
            )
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
    await _backfill_replayed_usage(
        session, existing_job, protected, model_catalogs, catalog_cache
    )
    # Judge spend is the gateway's reading, not the receipt's, so a replay may raise it.
    judge_cost = _judge_cost_values(judge_usage, existing_job.judge_cost_usd)
    if judge_cost:
        existing_job.judge_cost_usd = judge_cost["judge_cost_usd"]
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


async def _backfill_replayed_usage(
    session: AsyncSession,
    job: Job,
    candidates: list[_TrialCandidate],
    catalogs: ModelCatalogService | None,
    catalog_cache: dict[str, Any] | None,
) -> None:
    """Backfill derived usage after receipt validation; preserve grades and costs.
    Copy a known write total onto a null row, except a routed gateway snapshot."""
    changed = False
    digests: list[tuple[Mapping[str, Any] | None, str | None, Sequence[str]]] = []
    has_model_route = (
        await session.scalar(
            sa.select(JobModelRoute.job_id).where(JobModelRoute.job_id == job.job_id)
        )
        is not None
    )
    submission = await session.get(JobSubmission, job.job_id)
    pricing_job_id = (
        submission.source_agent_job_id if submission else None
    ) or job.job_id
    for candidate in candidates:
        retained = candidate.evidence.retained_metrics
        if retained is None or not isinstance(candidate.result, dict):
            continue
        trial = await session.get(Trial, _uuid(candidate.result.get("id")))
        if trial is None:
            continue
        stored = trial.harbor_payload.get(RETAINED_METRICS_KEY) or {}
        # A team trial first read without its files stored only the amount it knew.
        unread = stored.get("missing_trajectory_inventory") and _any_team_trial(
            [candidate]
        )
        if RETAINED_METRICS_KEY in trial.harbor_payload and not unread:
            continue
        summary = await estimate_retained_cost(
            session,
            pricing_job_id,
            trial.agent_name or "",
            trial.model_name,
            retained,
            catalogs=catalogs,
            catalog_cache=catalog_cache,
            provider=trial.model_provider,
        )
        if unread:
            # Its row holds no total, so the most either read knew stays a known part.
            tokens = _known_tokens(stored, summary)
            earlier = atif_number(stored, "known_cost_usd") or 0
            current = atif_number(summary or {}, "known_cost_usd") or 0
            hub = (
                candidate.evidence.team_usage
                if _team_sidecars_allowed(candidate.evidence)
                else None
            )
            known = max(earlier, current, hub.cost_usd if hub and hub.cost_usd else 0)
            if known:
                coverage = {}
                if hub and hub.cost_usd == known and known > current:
                    coverage = _hub_coverage(hub)
                elif earlier > current:
                    coverage = {k: stored.get(k) for k in HUB_COVERAGE_FIELDS}
                summary = with_known_trial_cost(summary, known, **coverage)
            summary = with_known_trial_tokens(summary or {}, tokens)
        owned: dict[str, Any] = {RETAINED_METRICS_KEY: summary}
        # A trial that already has metrics skips this; the effort backfill reads its
        # logs, since it selects on the missing levels alone.
        logged = candidate.evidence.reasoning_efforts
        team = _any_team_trial([candidate])
        if (
            team
            and submission is not None
            and (submission.retry_of_trial_id or submission.source_agent_job_id)
            and candidate.evidence.agent_record is None
        ):
            logged = ()
        elif team:
            logged = observed_team_levels(
                (
                    (m.planned_cli, None, m.observed_cli, m.observed_reasoning)
                    for m in candidate.evidence.team_members
                ),
                (
                    *trial.harbor_payload.get(RETAINED_REASONING_EFFORTS_KEY, ()),
                    *logged,
                ),
            )
        if logged:
            owned[RETAINED_REASONING_EFFORTS_KEY] = list(logged)
        # Every trial row before any digest row: a digest held to the commit must
        # never be held while this waits on a trial.
        await patch_payload(session, trial, owned)
        if logged:
            digests.append(
                (trial.evaluation_config, trial.evaluation_config_digest, logged)
            )
        attribution = await session.get(CostAttribution, trial.trial_id)
        preserve_routed_null = (
            attribution is not None
            and has_model_route
            and attribution.cost_measurement_source
            is CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT
        )
        if (
            attribution is not None
            and attribution.n_cache_write_tokens is None
            and not preserve_routed_null
        ):
            written = checked_cache_writes(
                summary,
                n_input=trial.n_input_tokens,
                n_cache=trial.n_cache_tokens,
            )
            if written is not None:
                attribution.n_cache_write_tokens = written
        changed = True
    # Review finding shown invalid: the replay runs inside `ingest_job_result`, which
    # locks the job's submission row first, so two ingests of one job never interleave
    # these trial, digest and job writes.
    labelled: set[str] = set()
    for config, digest, efforts in digests:
        if await record_default_efforts(session, config, digest, efforts) and digest:
            labelled.add(digest)
    await notify_leaderboard_pages(session, configs=labelled)
    if not changed:
        return
    await session.flush()
    summaries = list(
        await session.scalars(
            sa.select(Trial.harbor_payload[RETAINED_METRICS_KEY]).where(
                Trial.job_id == job.job_id
            )
        )
    )
    summary = combine_trial_summaries(summaries, job.n_total_trials)
    stats = job.harbor_payload.get("stats")
    gateway = job.harbor_payload.get(GATEWAY_USAGE_KEY)
    reported_cost = (
        atif_number(stats, "cost_usd") if isinstance(stats, Mapping) else None
    )
    gateway_cost = (
        atif_number(gateway, "spend_usd") if isinstance(gateway, Mapping) else None
    )
    copied_estimate = (
        job.cost_usd is not None
        and reported_cost is not None
        and not gateway_cost
        and math.isclose(job.cost_usd, reported_cost, rel_tol=1e-12, abs_tol=1e-12)
        and copied_harness_estimate_cost(
            reported_cost, candidates, job.n_total_trials or 0
        )
    )
    if (
        job.cost_usd is not None
        and job.cost_usd > 0
        and not copied_estimate
        and not job.harbor_payload.get(PARTIAL_TRIAL_COST_KEY)
    ):
        summary = with_recorded_job_cost(summary, job.cost_usd)
    if summary is not None:
        await patch_payload(session, job, {RETAINED_METRICS_KEY: summary})


def _agent_gateway_usage(
    usage: GatewayUsage | None, agent_record: object, *, grading_only: bool
) -> GatewayUsage | None:
    """The gateway reading that may fill an agent's counters: none for a regrade, whose
    route (if any) metered only its judge, nor when the agent record kept its own."""
    return None if grading_only or agent_record is not None else usage


def _gateway_meters_agent_cost(
    provider: str | None, agent_record: object, *, grading_only: bool
) -> bool:
    """Whether a self-hosted agent's cost is its gateway key's: never for a regrade,
    whose route (if any) metered only its judge, nor when the agent record kept one."""
    return (
        provider == SELF_HOSTED_MODEL_PREFIX
        and agent_record is None
        and not grading_only
    )


async def _agent_route_of(
    session: AsyncSession,
    job_id: UUID | None,
    source_agent_job_id: UUID | None,
    *,
    routed: bool,
) -> tuple[str | None, bool]:
    """The backfill's reader for the job the agent ran in: its self-hosted model, and
    whether it was routed, which a regrade job without a route of its own differs on."""
    if job_id is None or not (routed or source_agent_job_id is not None):
        return None, routed
    agent_job_id = source_agent_job_id or job_id
    facts = await self_hosted_route_facts(session, [agent_job_id])
    return facts.get(agent_job_id, (None, None))[0], agent_job_id in facts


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
    _roster: Mapping[str, PlannedSeatSpec] | None = None,
    slot_task_id: UUID | None = None,
    gateway_usage: GatewayUsage | None = None,
    judge_usage: GatewayUsage | None = None,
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
    ``_roster`` is the plan of an uploaded run, whose job names no stored version.
    """
    # Raw/programmatic mappings carry Harbor aggregates only. Filesystem
    # sidecars travel separately in private typed candidates so a mapping cannot
    # forge the platform-owned evidence channel.
    raw_trial_results: list[object] = result.get("trial_results") or []
    n_unreadable = 0
    source_lock_job_id: UUID | None | object = _SOURCE_LOCK_UNSET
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
        expected_task_digests = await _configured_task_digests(
            session, job_id, task_storage
        )
        source_lock_job_id = await _agent_lock_source_job_id(session, job_id)
        batch = await asyncio.to_thread(
            _read_trial_results,
            output_dir,
            expected_platform_job_id=job_id,
            expected_harbor_job_id=_uuid(result.get("id")),
            _publish_receipt=True,
            task_trees=task_trees,
            task_bundle_root=task_bundle_root,
            expected_task_digests=expected_task_digests,
            read_agent_lock=source_lock_job_id is not None,
        )
        trial_candidates = batch.candidates
        n_unreadable = batch.unreadable
    effective_source = _credential_source(credential_source)
    # Read before the lock below, which no storage read may hold.
    job_roster = (
        await _job_roster(session, job_id, task_storage)
        if task_storage is not None and _any_team_trial(trial_candidates)
        else _roster
    )
    source_task_snapshot: _SourceTaskSnapshot | None = None
    if any(candidate.evidence.batch_tree for candidate in trial_candidates):
        if source_lock_job_id is _SOURCE_LOCK_UNSET:
            source_lock_job_id = await _agent_lock_source_job_id(session, job_id)
        if isinstance(source_lock_job_id, UUID):
            identity = await _read_source_task_identity(session, source_lock_job_id)
            if identity is not None and identity.package_copy is not None:
                expected_digest = await expected_source_task_digest(
                    identity.task_digest, identity.package_copy, task_storage
                )
                source_task_snapshot = _SourceTaskSnapshot(identity, expected_digest)

    # Serialize the compare-and-write boundary even for the first relational
    # ingest, when no Job/Trial row exists yet to lock. Worker leases prevent
    # ordinary duplication, but this row lock also closes concurrent recovery,
    # manual, and cancellation callers around the same platform job identity.
    locked_job = await session.scalar(
        sa.select(JobSubmission)
        .where(JobSubmission.job_id == job_id)
        .with_for_update(key_share=True)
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
    if catalog_cache is None:
        catalog_cache = RetainedPricingCache()
    replay_outcome = await _receipt_replay_outcome(
        session,
        job_id=job_id,
        job_payload=payload,
        job_replay_hmac=replay_job_hmac,
        candidates=trial_candidates,
        n_unreadable=n_unreadable,
        scrub=scrub,
        model_catalogs=model_catalogs,
        catalog_cache=catalog_cache,
        judge_usage=judge_usage,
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
    if "cost_usd" in values:
        values["cost_measurement_source"] = CostMeasurementSource.HARBOR_CONTEXT

    previous_job = (
        await session.execute(
            sa.select(
                Job.cost_usd,
                Job.cost_measurement_source,
                Job.judge_cost_usd,
                Job.has_ingested_result.label("has_ingested_result"),
                Job.harbor_payload["stats"]["cost_usd"].label("reported_cost"),
                Job.harbor_payload[GATEWAY_USAGE_KEY]["spend_usd"].label(
                    "gateway_cost"
                ),
                Job.harbor_payload[PARTIAL_TRIAL_COST_KEY]
                .as_boolean()
                .label("partial_trial_cost"),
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
    previous_source = previous_job.cost_measurement_source if previous_job else None
    previous_partial_trial_cost = (
        previous_job is not None and previous_job.partial_trial_cost is True
    )
    previous_gateway_cost = None
    if previous_job is not None:
        previous_gateway_cost = (
            previous_cost
            if (
                previous_source is CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT
                and not previous_partial_trial_cost
            )
            or not previous_job.has_ingested_result
            else atif_number({"cost": previous_job.gateway_cost}, "cost")
        )
    reported_cost = atif_number(values, "cost_usd")
    # Review note: positive Harbor cost can be real even after a metered zero.
    # Retained projection checks for copied estimates using trial evidence.
    keep_gateway_source = (
        previous_source is CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT
        and not previous_partial_trial_cost
        and previous_cost is not None
        and previous_cost > 0
        and reported_cost is not None
        and math.isclose(previous_cost, reported_cost, rel_tol=1e-12, abs_tol=1e-12)
        and (
            _any_team_trial(trial_candidates)
            or copied_harness_estimate_cost(
                reported_cost, trial_candidates, values["n_total_trials"]
            )
        )
    )
    if keep_gateway_source or (
        previous_cost is not None
        and previous_cost > 0
        and not previous_partial_trial_cost
        and (reported_cost is None or reported_cost < previous_cost)
    ):
        values["cost_usd"] = previous_cost
        values["cost_measurement_source"] = previous_source
    elif previous_partial_trial_cost and reported_cost is None:
        values["cost_usd"] = None
        values["cost_measurement_source"] = None
    values.update(
        _judge_cost_values(
            judge_usage, previous_job.judge_cost_usd if previous_job else None
        )
    )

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
    judge_env = start_sh_judge_env(
        package_launch(locked_job.harbor_job_config), judge_env
    )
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
    agent_route = await _agent_route_of(
        session, job_id, locked_job.source_agent_job_id, routed=uses_gateway_route
    )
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
                EVALUATION_CREDENTIALS.c.role,
                EVALUATION_CREDENTIALS.c.credential_id,
                EVALUATION_CREDENTIALS.c.kind,
                EVALUATION_CREDENTIALS.c.provider,
                EVALUATION_CREDENTIALS.c.scoped_proxy_key,
            ).where(EVALUATION_CREDENTIALS.c.job_id == job_id)
        )
    ).all()
    agent_credential = next(
        (
            (row_credential_id, provider, kind)
            for role, row_credential_id, kind, provider, _ in credential_rows
            if role == CredentialRole.AGENT
        ),
        None,
    )
    if agent_credential is None and locked_job.source_agent_job_id is not None:
        agent_credential = (
            (
                await session.execute(
                    sa.select(
                        EVALUATION_CREDENTIALS.c.credential_id,
                        EVALUATION_CREDENTIALS.c.provider,
                        EVALUATION_CREDENTIALS.c.kind,
                    ).where(
                        EVALUATION_CREDENTIALS.c.job_id
                        == locked_job.source_agent_job_id,
                        EVALUATION_CREDENTIALS.c.role == CredentialRole.AGENT,
                    )
                )
            )
            .tuples()
            .one_or_none()
        )
    agent_credential_id, agent_credential_provider, agent_kind = (
        agent_credential
        if agent_credential is not None
        else (credential_id, None, None)
    )
    judge_credential = next(
        (
            (row_credential_id, kind, provider, scoped)
            for role, row_credential_id, kind, provider, scoped in credential_rows
            if role == CredentialRole.JUDGE
        ),
        None,
    )
    judge_credential_id, judge_kind, judge_credential_provider, judge_scoped_proxy = (
        judge_credential if judge_credential is not None else (None, None, None, False)
    )
    judge_credential_source = (
        credential_source_for(judge_kind) if judge_kind is not None else None
    )
    judge_isolation_unproven = predates_gcp_role_isolation(
        locked_job.environment, locked_job.submitted_at, locked_job.harbor_job_config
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
    job_team_seats: tuple[JobTeamSeat, ...] | object = _JOB_TEAM_SEATS_UNSET
    any_team = _any_team_trial(trial_candidates)
    package_source = None
    source_package_launch = None
    if any_team or locked_job.source_agent_job_id is not None:
        agent_job = (
            await session.get(JobSubmission, locked_job.source_agent_job_id)
            if locked_job.source_agent_job_id is not None
            else locked_job
        )
        if (
            agent_job is not None
            and (launch := package_launch(agent_job.harbor_job_config)) is not None
        ):
            package_source = (
                await package_credential_sources(session, {agent_job.job_id: launch})
            )[agent_job.job_id]
            if locked_job.source_agent_job_id is not None:
                source_package_launch = launch
    judge_credential_exposed = judge_credential_exposed_to_agent(
        locked_job.environment,
        locked_job.submitted_at,
        locked_job.harbor_job_config,
        has_distinct_judge_credential=(
            judge_credential_id is not None
            and judge_credential_id != agent_credential_id
        ),
        source_package_launch=source_package_launch,
        raw_judge_credential_id=judge_credential_id if not judge_scoped_proxy else None,
    )
    if any_team and (
        locked_job.source_agent_job_id is not None
        or locked_job.retry_of_trial_id is None
    ):
        seat_job_id = locked_job.source_agent_job_id or job_id
        job_team_seats = (await load_job_team_seat_rows(session, [seat_job_id])).get(
            seat_job_id, ()
        )
    # Review finding (#4539, an operator's job without the key) shown invalid: each was
    # frozen beside its contract, and production had the operator off before that
    # (2026-12-23). `evaluation-config-backfill` repairs one from another install.
    team_operator = team_operator_classes(locked_job.harbor_job_config)
    harbor_replay_costs: dict[UUID, tuple[float, bool] | None] = {}
    ingestion_context = _TrialIngestionContext(
        model_catalogs, catalog_cache, harbor_replay_costs
    )
    for candidate in trial_candidates:
        trial_result = candidate.result
        trial_id = (
            _uuid(trial_result.get("id")) if isinstance(trial_result, dict) else None
        )
        kept = set(ingestion_context.labelled)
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
                    _context=ingestion_context,
                    _gateway_usage=gateway_usage,
                    _trials_in_job=len(trial_candidates),
                    _canonical_model_name=canonical_model_name,
                    _canonical_model_provider=canonical_model_provider,
                    _judge_env=judge_env,
                    _gateway_quantizations=gateway_quantizations,
                    _agent_proxy=agent_kind is CredentialKind.API_PROXY,
                    _judge_proxy=judge_kind is CredentialKind.API_PROXY,
                    _agent_credential_provider=agent_credential_provider,
                    _judge_credential_source=judge_credential_source,
                    _judge_credential_provider=judge_credential_provider,
                    _uses_gateway_route=uses_gateway_route,
                    _agent_route=agent_route,
                    _judge_credential_exposed=judge_credential_exposed,
                    _judge_isolation_unproven=judge_isolation_unproven,
                    _judge_model_exposed=judge_model_exposed,
                    _job_team_seats=job_team_seats,
                    _job_roster=job_roster,
                    _team_operator=team_operator,
                    _package_source=package_source,
                    _source_task_snapshot=source_task_snapshot,
                )
        except (TypeError, ValueError, OverflowError) as exc:
            # A refused trial's observed level rolled back with its savepoint.
            ingestion_context.labelled = kept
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

    team_run = (
        ingestion_context.team_run
        or _any_team_trial(trial_candidates)
        or runs_team(locked_job.harbor_job_config)
    )
    if (
        team_run
        and gateway_usage is not None
        and (
            locked_job.source_agent_job_id is not None
            or locked_job.retry_of_trial_id is not None
        )
    ):
        # Even without a copied agent record, a regrade's key metered its judge.
        gateway_usage = None
    await project_retained_job_metrics(
        session,
        job_id,
        n_trials=n_trials,
        expected_trials=values["n_total_trials"],
        n_unreadable=n_unreadable,
        quarantined=quarantined,
        trial_candidates=trial_candidates,
        reported_cost=reported_cost,
        previous_cost=previous_cost,
        previous_reported_cost=previous_reported_cost,
        previous_gateway_cost=previous_gateway_cost,
        previous_source=previous_source,
        gateway_usage=gateway_usage,
        harbor_replay_costs=harbor_replay_costs,
        previous_partial_trial_cost=previous_partial_trial_cost,
        team_run=team_run,
    )
    await session.flush()
    # Store the per-provider calls direct-lane trials counted, beside gateway rows.
    await record_trial_serving_providers(session, job_id)
    await notify_leaderboard_pages(session, configs=ingestion_context.labelled)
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


@dataclass(slots=True)
class _TrialIngestionContext:
    """Shared pricing inputs and cost reconciliation state for one job ingestion."""

    catalogs: ModelCatalogService | None = None
    catalog_cache: dict[str, Any] | None = None
    harbor_replay_costs: dict[UUID, tuple[float, bool] | None] | None = None
    #: Digests that gained an observed level; their pages are woken after the trials.
    labelled: set[str] = field(default_factory=set)
    team_run: bool = False


async def _route_default_efforts(
    session: AsyncSession,
    evaluated: tuple[dict[str, Any], str] | UnrecordedReason,
    agent_job_id: UUID | None,
    regrade_job_id: UUID | None = None,
) -> tuple[str, ...]:
    """For a run that named no level and logged none: a regrade's source trial's logged
    levels, else the default its provider stated when the agent's route froze."""
    if agent_job_id is None or isinstance(evaluated, UnrecordedReason):
        return ()
    if evaluated[0].get("reasoning_effort") != PROVIDER_DEFAULT:
        return ()
    if regrade_job_id is not None:
        logged = await session.scalar(
            sa.select(Trial.harbor_payload[RETAINED_REASONING_EFFORTS_KEY]).where(
                Trial.trial_id == source_trial_id(sa.literal(regrade_job_id))
            )
        )
        if isinstance(logged, list) and logged:
            return tuple(logged)
    default = await session.scalar(
        sa.select(JobGatewayRoute.model_default_reasoning_effort).where(
            JobGatewayRoute.job_id == agent_job_id
        )
    )
    return (default,) if default else ()


_SOURCE_LOCK_UNSET = object()


@dataclass(frozen=True, slots=True)
class _SourceTaskIdentity:
    """The stored source job task identity checked for agent-lock verification."""

    task_id: UUID | None
    task_digest: str | None
    package_copy: PackageCopySpec | None


@dataclass(frozen=True, slots=True)
class _SourceTaskSnapshot:
    """A pre-lock `start_sh` expected digest tied to its verified source identity."""

    identity: _SourceTaskIdentity
    expected_digest: str | None


async def _agent_lock_source_job_id(session: AsyncSession, job_id: UUID) -> UUID | None:
    """The source agent job id when `_regrade_source_failure` checks its lock."""
    lineage = (
        await session.execute(
            sa.select(
                JobSubmission.retry_of_trial_id,
                JobSubmission.source_agent_job_id,
                JobSubmission.source_agent_provenance,
            ).where(JobSubmission.job_id == job_id)
        )
    ).one_or_none()
    if (
        lineage is not None
        and lineage.retry_of_trial_id is None
        and lineage.source_agent_job_id is not None
        and not has_provenance_decision(lineage.source_agent_provenance)
    ):
        return lineage.source_agent_job_id
    return None


async def _checks_agent_lock(session: AsyncSession, job_id: UUID) -> bool:
    """Whether `_regrade_source_failure` reads the agent lock: a source-only regrade
    with no provenance decision, a decision stored only when the regrade is made."""
    return await _agent_lock_source_job_id(session, job_id) is not None


async def _read_source_task_identity(
    session: AsyncSession, source_agent_job_id: UUID
) -> _SourceTaskIdentity | None:
    """Read the source job's task version and optional `start_sh` copy inputs."""
    row = (
        await session.execute(
            sa.select(
                JobSubmission.task_id,
                Task.digest,
                Task.archive_digest,
                JobSubmission.harbor_job_config,
            )
            .outerjoin(Task, Task.task_id == JobSubmission.task_id)
            .where(JobSubmission.job_id == source_agent_job_id)
        )
    ).one_or_none()
    if row is None:
        return None
    return _SourceTaskIdentity(
        task_id=row.task_id,
        task_digest=row.digest,
        package_copy=source_package_copy(
            row.digest, row.archive_digest, row.harbor_job_config
        ),
    )


async def _regrade_source_failure(
    session: AsyncSession,
    *,
    retry_of_trial_id: UUID | None,
    source_agent_job_id: UUID | None,
    provenance: Mapping[str, Any] | None,
    source_payload: Mapping[str, Any] | None,
    agent: _SourceAgentEvidence,
    trial_result: Mapping[str, Any],
    reward_errors: Mapping[str, Any] | None,
    scored_error: bool,
    source_counts: Mapping[UUID, int] | None = None,
    proof_job_id: UUID | None = None,
    source_task_snapshot: _SourceTaskSnapshot | None = None,
) -> AttemptFailure | None:
    """Resolve the retained source failure before classifying a new grade; the caller
    may pass the validated counts it already read for the same source."""
    # Review finding shown invalid: a decision reads its verified agent's whole failure,
    # not a parent's cut copy, so nothing is left to uncut; ingest cuts it by owner.
    if has_provenance_decision(provenance):
        if failure := provenance_failure(provenance):
            return failure
        identity = proven_source_identity(source_agent_job_id, provenance)
        if identity is not None:
            failures = await recorded_source_failures(session, [identity])
            if failure := failures.get(identity):
                return failure
        if retry_of_trial_id is not None:
            source_trial = await session.get(Trial, retry_of_trial_id)
            if source_trial is None:
                return unknown_source_agent_failure()
            root = (await resolve_regrade_roots(session, [source_trial]))[
                source_trial.trial_id
            ]
            if root.cyclic:
                return unknown_source_agent_failure()
            if root.source_failure:
                return root.source_failure
        if agent.record is None:
            return None
        if not scored_error and (failure := classify_agent_record(agent.record)):
            return failure
        failure = classify_step_failures(
            {**trial_result, "step_results": []},
            agent_record=agent.record,
            reward_errors=reward_errors,
            allow_budget_zero=scored_error,
        )
        return failure if failure is not None and failure.phase == "agent" else None
    failure = recorded_agent_failure(source_payload or {})
    if failure is None and source_payload is not None:
        # A legacy replacement names only its retry parent: the payload's own job.
        if proof_job_id is None:
            proof_job_id = source_agent_job_id
            if proof_job_id is None and retry_of_trial_id is not None:
                parent = await session.get(Trial, retry_of_trial_id)
                proof_job_id = parent.job_id if parent is not None else None
        counts = (
            source_counts
            if source_counts is not None
            else await source_job_trial_counts(
                session, [proof_job_id] if proof_job_id is not None else []
            )
        )
        if source_agent_refusal(
            source_payload,
            source_agent_requests(
                source_payload,
                counts.get(proof_job_id) if proof_job_id is not None else None,
            ),
        ):
            failure = unknown_source_agent_failure()
    if retry_of_trial_id is not None:
        source_trial = await session.get(Trial, retry_of_trial_id)
        if source_trial is None:
            return unknown_source_agent_failure()
        records = (
            {source_trial.trial_id: agent.record} if agent.record is not None else None
        )
        root = (
            await resolve_regrade_roots(session, [source_trial], agent_records=records)
        )[source_trial.trial_id]
        if root.cyclic:
            return unknown_source_agent_failure()
        whole = root.whole
        if failure is not None:
            failure = uncut(failure, whole, root.between)
        if failure is None:
            failure = whole
            if failure is None:
                job_id = root.trial.job_id
                counts = (
                    await source_job_trial_counts(session, [job_id])
                    if job_id is not None
                    else {}
                )
                if source_agent_refusal(
                    root.trial.harbor_payload,
                    source_agent_requests(
                        root.trial.harbor_payload,
                        counts.get(job_id) if job_id is not None else None,
                    ),
                ):
                    failure = unknown_source_agent_failure()
    # A stored-trial regrade gets no task check: its source Trial's task can be a later
    # grading version than the agent's lock, so requiring a match refuses valid ones.
    if retry_of_trial_id is None and source_agent_job_id is not None:
        rows = await source_agent_trial_payloads(session, {source_agent_job_id})
        source_payloads = rows.get(source_agent_job_id, [])
        counts = (
            source_counts
            if source_counts is not None
            else await source_job_trial_counts(session, [source_agent_job_id])
        )
        failure = source_agent_trial_failure(
            source_payloads,
            gateway_requests=source_agent_requests(
                source_payloads[0], counts.get(source_agent_job_id)
            )
            if len(source_payloads) == 1
            else None,
            agent_record=agent.record,
        )
        if failure is None and agent.batch_tree:
            # As admission does, a Batch answer must be read and its lock must name the
            # source's task (or verified `start_sh` copy); the grader's task may differ.
            current = await _read_source_task_identity(session, source_agent_job_id)
            if source_task_snapshot is not None:
                source_digest = (
                    source_task_snapshot.expected_digest
                    if current is not None and source_task_snapshot.identity == current
                    else None
                )
            elif current is None or current.package_copy is not None:
                source_digest = None
            else:
                source_digest = current.task_digest
            if (
                agent.record is None
                or agent.lock_digest is None
                or source_digest is None
                or agent.lock_digest != source_digest
            ):
                failure = unknown_source_agent_failure()
    if failure is not None or agent.record is None:
        return failure
    # Ignoring a failed source agent step could count its answer.
    # Keep agent failures; only earlier verifier failures yield to the new grader.
    step_failure = classify_step_failures(
        {**trial_result, "step_results": []},
        agent_record=agent.record,
        reward_errors=reward_errors,
        allow_budget_zero=scored_error,
    )
    return (
        step_failure
        if step_failure is not None and step_failure.phase == "agent"
        else None
    )


async def _recheck_replacement(
    session: AsyncSession,
    *,
    trial_id: UUID,
    retry_of_trial_id: UUID | None,
    source_agent_job_id: UUID | None,
    read: Callable[..., Awaitable[AttemptFailure | None]],
    agent_record: Mapping[str, Any] | None = None,
) -> None:
    """Fail the scored replacement *trial_id* if *read* now finds a failure on its
    source that ingest's own read missed."""
    trial = await session.get(Trial, trial_id)
    if trial is None or ATTEMPT_OUTCOME_KEY in (trial.harbor_payload or {}):
        return
    source_payload = (
        await session.scalar(
            sa.select(Trial.harbor_payload).where(Trial.trial_id == retry_of_trial_id)
        )
        if retry_of_trial_id is not None
        else None
    )
    if failure := await read(session, source_payload=source_payload):
        failure = await inherited_from_source(
            session,
            failure,
            owner=trial.submitted_by,
            retry_of_trial_id=retry_of_trial_id,
            source_agent_job_id=source_agent_job_id,
            agent_record=agent_record,
        )
        jobs: set[UUID] = set()
        await fail_stored_attempt(session, trial, failure, if_unchanged=True, jobs=jobs)
        ask_demotion(session, jobs)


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
    _context: _TrialIngestionContext | None = None,
    _gateway_usage: GatewayUsage | None = None,
    _trials_in_job: int = 1,
    _canonical_model_name: str | None = None,
    _canonical_model_provider: str | None = None,
    _judge_env: Mapping[str, str] | None = None,
    _gateway_quantizations: tuple[str | None, str | None] | None = None,
    _agent_proxy: bool = False,
    _judge_proxy: bool = False,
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
    _agent_route: tuple[str | None, bool] | object = _AGENT_ROUTE_UNSET,
    _judge_credential_exposed: bool | object = _JUDGE_CREDENTIAL_EXPOSURE_UNSET,
    _judge_isolation_unproven: bool | None = None,
    _judge_model_exposed: bool | object = _JUDGE_MODEL_EXPOSURE_UNSET,
    _job_team_seats: tuple[JobTeamSeat, ...] | object = _JOB_TEAM_SEATS_UNSET,
    _job_roster: Mapping[str, PlannedSeatSpec] | None = None,
    _team_operator: TeamClasses | None = None,
    _package_source: CredentialSource | None = None,
    _source_task_snapshot: _SourceTaskSnapshot | None = None,
) -> tuple[int, bool]:
    """Write TrialResult; return (reward count, cost recorded).
    Missing durable launch credential ownership is unknown (SPEC 5.3c, D14)."""
    # Disabling digest resolution keeps the lock digest without a Task join
    # for a non-Task execution subject.
    effective_source = _credential_source(credential_source)
    context = _context or _TrialIngestionContext()
    evidence = _evidence or _TrialEvidence()
    evidence_projection = _evidence_projection(evidence)
    sidecars_allowed = _sidecars_allowed(evidence)
    team_sidecars_allowed = _team_sidecars_allowed(evidence)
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
    agent_name = agent_info.get("name") or "unknown"
    harness = agent_name if isinstance(agent_name, str) else ""
    is_team = _is_team_payload(scrubbed_trial) or _is_team_payload(
        evidence.agent_record
    )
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

    lineage = (
        (
            await session.execute(
                sa.select(
                    JobSubmission.retry_of_trial_id,
                    JobSubmission.source_agent_job_id,
                    JobSubmission.source_agent_provenance,
                    Trial.harbor_payload.label("source_payload"),
                    Trial.job_id.label("source_job_id"),
                )
                .outerjoin(Trial, Trial.trial_id == JobSubmission.retry_of_trial_id)
                .where(JobSubmission.job_id == job_id)
            )
        ).one_or_none()
        if job_id is not None
        else None
    )
    grading_only = lineage is not None and (
        lineage.retry_of_trial_id is not None or lineage.source_agent_job_id is not None
    )
    # A regrade's grader record must not replace a failed source agent with a score.
    # Its agent evidence is the retained source, never the new grader's usage.
    error_evidence = timeout_grade_evidence(evidence.authority)
    trusted_calls = (
        evidence.agent_model_calls if evidence.agent_model_calls_trusted else None
    )
    # An exhausted budget with no reward scores zero. Retain Harbor's raw result.
    reward_withheld = _reward_withheld(scrubbed_trial)
    error_zero = (
        budget_zero_key(
            scrubbed_trial,
            agent_record=evidence.agent_record,
            reward_errors=reward_errors,
        )
        if evidence.allow_budget_zero and not reward_withheld
        else None
    )
    scored_error = (
        not reward_withheld
        and error_evidence
        and graded_agent_error(
            zero_reward_view(scrubbed_trial) if error_zero else scrubbed_trial,
            agent_record=evidence.agent_record,
            reward_errors=reward_errors,
        )
    )
    # A replacement is requested only after its source run finished, so its trials
    # exist; the retry-parent join names the same job, so this read cannot miss one.
    reused_counts: Mapping[UUID, int] | None = None
    if (
        lineage is not None
        and grading_only
        and (
            evidence.agent_record is not None
            or not has_provenance_decision(lineage.source_agent_provenance)
        )
    ):
        counted = [
            job_id
            for job_id in (lineage.source_agent_job_id, lineage.source_job_id)
            if job_id is not None
        ]
        if counted:
            reused_counts = await source_job_trial_counts(session, counted)
    source_failure = (
        await _regrade_source_failure(
            session,
            retry_of_trial_id=lineage.retry_of_trial_id,
            source_agent_job_id=lineage.source_agent_job_id,
            provenance=lineage.source_agent_provenance,
            source_payload=lineage.source_payload,
            agent=evidence.source_agent,
            trial_result=scrubbed_trial,
            reward_errors=reward_errors,
            scored_error=scored_error,
            source_counts=reused_counts,
            proof_job_id=lineage.source_agent_job_id or lineage.source_job_id,
            source_task_snapshot=_source_task_snapshot,
        )
        if grading_only and lineage is not None
        else None
    )
    source_requests: int | None = None
    if grading_only and evidence.agent_record is not None and lineage is not None:
        if lineage.source_agent_job_id is not None:
            # A source-only replacement: the agent job's whole payload set proves it.
            source_payloads = (
                await source_agent_trial_payloads(
                    session, {lineage.source_agent_job_id}
                )
            ).get(lineage.source_agent_job_id, [])
            source_requests = (
                source_agent_requests(
                    source_payloads[0],
                    (reused_counts or {}).get(lineage.source_agent_job_id),
                )
                if len(source_payloads) == 1
                else None
            )
        elif lineage.source_payload is not None and lineage.source_job_id is not None:
            source_requests = source_agent_requests(
                lineage.source_payload, (reused_counts or {}).get(lineage.source_job_id)
            )
    if not source_requests:
        # Zero answered calls prove nothing; the recorded counts decide.
        source_requests = None
    source_no_calls = (
        classify_agent_phase(
            evidence.agent_record,
            final_message=(
                scrub(evidence.agent_final_message)
                if evidence.agent_final_message
                else None
            ),
            gateway_requests=source_requests,
            graded_error=scored_error,
            include_steps=True,
            trajectory_model_calls=trusted_calls,
        )
        if grading_only and evidence.agent_record is not None
        else None
    )
    attempt_failure = (
        source_failure
        or (None if scored_error else classify_agent_record(evidence.agent_record))
        or source_no_calls
        or classify_step_failures(
            scrubbed_trial,
            agent_record=evidence.agent_record,
            reward_errors=reward_errors,
            grading_only=grading_only,
            allow_budget_zero=evidence.allow_budget_zero,
        )
        or (
            None
            if grading_only
            else classify_agent_phase(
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
                graded_error=scored_error,
                trajectory_model_calls=trusted_calls,
            )
        )
        or classify_verifier_phase(
            scrubbed_trial,
            scrub(evidence.verifier_stdout) if evidence.verifier_stdout else None,
        )
        or classify_grader_refusal(evidence.reward_details)
        or classify_team_checkout_failure(evidence.team_checkout_failure)
        or classify_collection_lost(evidence.collection_lost)
        or classify_grader_attestation(
            evidence.reason,
            verifier_stdout=(
                scrub(evidence.verifier_stdout) if evidence.verifier_stdout else None
            ),
            # Review (custom, PR 1299): no regrade raises with rewards (0 of 324
            # rows, 2026-10-30), and a score the grader wrote counts as for any
            # finished run, so an exception does not unscore it here.
            scored=not reward_withheld
            and (
                error_zero is not None
                or holds_rewards(scrubbed_trial.get("verifier_result"))
            ),
            exception_info=exception_info,
        )
    )
    if attempt_failure is not None and attempt_failure.message:
        attempt_failure = attempt_failure._replace(
            message=scrub(attempt_failure.message)
        )
        if grading_only and lineage is not None:
            attempt_failure = await inherited_from_source(
                session,
                attempt_failure,
                owner=submitted_by,
                retry_of_trial_id=lineage.retry_of_trial_id,
                source_agent_job_id=lineage.source_agent_job_id,
                agent_record=evidence.agent_record,
            )

    effective_exception_type = exception_info.get("exception_type")
    if scored_error and attempt_failure is None:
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

    run_members: list[Mapping[str, Any]] = []
    logged = evidence.reasoning_efforts
    authoritative = team_sidecars_allowed and evidence.team_evidence_authoritative
    if grading_only and lineage is not None:
        owners = sa.select(
            sa.literal(trial_id).label("trial_id"),
            source_trial_id(sa.literal(job_id), root=True).label("run_id"),
        )
        run = (await load_run_teams(session, owners)).get(trial_id)
        if evidence.agent_record is None:
            logged = ()
        if run is not None:
            run_members = run.members
            is_team = is_team or run.is_team
            logged = (*logged, *run.logged)

    usage_record = (
        dict(evidence.agent_record)
        if evidence.agent_record is not None
        else scrubbed_trial
    )
    n_input, n_cache, n_output, cost = _token_cost_totals(usage_record)
    if evidence.retained_metrics is not None and not harbor_inventory_matches(
        usage_record, evidence.retained_metrics
    ):
        n_input = n_cache = n_output = cost = None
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
    trial_gateway = _per_trial_gateway_usage(
        _agent_gateway_usage(
            _gateway_usage, evidence.agent_record, grading_only=grading_only
        ),
        _trials_in_job,
    )
    n_input, n_output, cost, cost_source = _merge_gateway_usage(
        n_input, n_output, cost, cost_source, trial_gateway
    )
    harbor_payload = dict(scrubbed_trial)
    harbor_payload.pop("lineup_digest", None)
    harbor_payload.update(evidence_projection)
    harbor_payload.pop(RETAINED_REASONING_EFFORTS_KEY, None)
    if evidence.grader_window:
        harbor_payload[_GRADER_WINDOW] = dict(evidence.grader_window)
    if evidence.agent_trial_name:
        harbor_payload[AGENT_TRIAL_NAME_KEY] = evidence.agent_trial_name
    if evidence.harbor_commit:
        harbor_payload[HARBOR_COMMIT_KEY] = evidence.harbor_commit
    if _gateway_usage is not None:
        harbor_payload[GATEWAY_USAGE_KEY] = _gateway_usage.projection()
    if attempt_failure is not None:
        harbor_payload[ATTEMPT_OUTCOME_KEY] = "failed"
        harbor_payload[ATTEMPT_FAILURE_KEY] = attempt_failure.projection()
    else:
        if error_zero:
            harbor_payload[error_zero] = True
        # Review (PR 765, a no-answer timeout counted as a scored zero): by design. A
        # graded timeout made model calls and its empty answer is the agent running out
        # of time, so it earns 0; a `no_answer` also earns 0 after agent output
        # (`answered_or_worked`), and a timeout with no model calls still fails above.
        if scored_error:
            # A refusal that scored 0 is labelled `refusal`; any other scored agent
            # error keeps the grade it earned and gets no reason.
            score_reason = (
                REFUSAL
                if refusal_scored_zero(scrubbed_trial, evidence.agent_record)
                else None
            )
        else:
            score_reason = classify_score_reason(evidence.reward_details)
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
        or (is_team and _job_team_seats is _JOB_TEAM_SEATS_UNSET)
    ):
        await session.scalar(
            sa.select(JobSubmission.job_id)
            .where(JobSubmission.job_id == job_id)
            .with_for_update(key_share=True)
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
    self_hosted_model, agent_routed = (
        cast(tuple[str | None, bool], _agent_route)
        if _agent_route is not _AGENT_ROUTE_UNSET
        else await _agent_route_of(
            session, job_id, source_agent_job_id, routed=uses_gateway_route
        )
    )
    if (
        not agent_credential_provider_loaded
        or not judge_credential_source_loaded
        or not judge_credential_provider_loaded
        or not judge_credential_exposure_loaded
    ) and job_id is not None:
        credential_rows = (
            await session.execute(
                sa.select(
                    EVALUATION_CREDENTIALS.c.role,
                    EVALUATION_CREDENTIALS.c.credential_id,
                    EVALUATION_CREDENTIALS.c.kind,
                    EVALUATION_CREDENTIALS.c.provider,
                    EVALUATION_CREDENTIALS.c.scoped_proxy_key,
                ).where(EVALUATION_CREDENTIALS.c.job_id == job_id)
            )
        ).all()
        loaded_agent_credential = next(
            (
                (row_credential_id, provider, kind)
                for role, row_credential_id, kind, provider, _ in credential_rows
                if role == CredentialRole.AGENT
            ),
            None,
        )
        if loaded_agent_credential is None and source_agent_job_id is not None:
            loaded_agent_credential = (
                (
                    await session.execute(
                        sa.select(
                            EVALUATION_CREDENTIALS.c.credential_id,
                            EVALUATION_CREDENTIALS.c.provider,
                            EVALUATION_CREDENTIALS.c.kind,
                        ).where(
                            EVALUATION_CREDENTIALS.c.job_id == source_agent_job_id,
                            EVALUATION_CREDENTIALS.c.role == CredentialRole.AGENT,
                        )
                    )
                )
                .tuples()
                .one_or_none()
            )
        loaded_agent_credential_id, loaded_agent_provider, agent_kind = (
            loaded_agent_credential
            if loaded_agent_credential is not None
            else (credential_id, None, None)
        )
        judge_credential = next(
            (
                (row_credential_id, kind, provider, scoped)
                for role, row_credential_id, kind, provider, scoped in credential_rows
                if role == CredentialRole.JUDGE
            ),
            None,
        )
        judge_credential_id, judge_kind, loaded_provider, judge_scoped_proxy = (
            judge_credential
            if judge_credential is not None
            else (None, None, None, False)
        )
        _agent_proxy = agent_kind is CredentialKind.API_PROXY
        _judge_proxy = judge_kind is CredentialKind.API_PROXY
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
        judge_scoped_proxy = False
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
    judge_isolation_unproven = bool(_judge_isolation_unproven)
    if _judge_isolation_unproven is None and job_id is not None:
        judge_isolation_unproven = (
            predates_gcp_role_isolation(
                job_execution.environment,
                job_execution.submitted_at,
                job_execution.harbor_job_config,
            )
            if job_execution is not None
            else True
        )
    if not judge_credential_exposure_loaded and job_id is not None:
        source_job = (
            await session.get(JobSubmission, source_agent_job_id)
            if source_agent_job_id is not None and job_execution is not None
            else None
        )
        judge_credential_exposed = (
            judge_credential_exposed_to_agent(
                job_execution.environment,
                job_execution.submitted_at,
                job_execution.harbor_job_config,
                has_distinct_judge_credential=(
                    judge_credential_id is not None
                    and judge_credential_id != loaded_agent_credential_id
                ),
                source_package_launch=(
                    package_launch(source_job.harbor_job_config) if source_job else None
                ),
                raw_judge_credential_id=(
                    judge_credential_id if not judge_scoped_proxy else None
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
    agent_config = scrubbed_trial.get("config")
    agent_config = (
        agent_config.get("agent") if isinstance(agent_config, Mapping) else None
    )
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
        if pinned == _agent_version(agent_info)
        else VersionCheck.UNVERIFIED
    )
    previous_trial = (
        await session.execute(
            sa.select(
                Trial.job_id,
                Trial.harbor_payload[AGENT_TRIAL_NAME_KEY]
                .as_string()
                .label("agent_trial_name"),
                Trial.credential_source,
                Trial.harbor_payload[RETAINED_REASONING_EFFORTS_KEY].label("logged"),
                sa.exists()
                .where(TrialTeamMember.trial_id == Trial.trial_id)
                .label("has_members"),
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
                agent_step_count(Trial.harbor_payload).label("harbor_step_count"),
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
                *(
                    Trial.harbor_payload[RETAINED_METRICS_KEY][known].label(known)
                    for known in (*_KNOWN_AMOUNTS, *HUB_COVERAGE_FIELDS)
                ),
                CostAttribution.trial_id.label("ledger_trial_id"),
            )
            .outerjoin(CostAttribution, CostAttribution.trial_id == Trial.trial_id)
            .where(Trial.trial_id == trial_id)
            .with_for_update(key_share=True, of=Trial)
        )
    ).one_or_none()
    # A regrade's job carries its judge's source (`JobSpec.credential_source`), but its
    # agent ran on the source job, so the configuration is proven under that one's.
    source_agent_source = (
        # Asked to read this once per job (PR 1441): a regrade job holds at most 5
        # trials on production (2026-11-03), this is a primary-key read, and the
        # lineage read above runs per trial too.
        await session.scalar(
            sa.select(JobSubmission.credential_source).where(
                JobSubmission.job_id == source_agent_job_id
            )
        )
        if source_agent_job_id is not None
        else None
    )
    configuration_source = configuration_credential_source(
        previous_trial.credential_source
        if previous_trial is not None
        else effective_source,
        source_agent_source,
    )
    team_seat_rows: tuple[JobTeamSeat, ...] = ()
    if (
        not grading_only
        and previous_trial is not None
        and previous_trial.has_members
        and not authoritative
    ):
        previous = await session.execute(
            sa.select(*MEMBER_FACTS)
            .add_columns(
                TrialTeamMember.role,
                TrialTeamMember.labels,
                recorded_agent().label("recorded"),
            )
            .where(TrialTeamMember.trial_id == trial_id)
        )
        prior_members: list[Mapping[str, Any]] = [
            dict(row._mapping) for row in previous.all()
        ]
        if prior_members:
            logged = (*logged, *(previous_trial.logged or ()))
            if not is_team or any(seat["recorded"] for seat in prior_members):
                is_team = True
                run_members = prior_members
            elif not _job_roster:
                # A replay can report progress without the task bundle.
                _job_roster = {
                    seat["seat_name"]: PlannedSeatSpec(
                        role=seat["role"],
                        cli=seat["planned_cli"],
                        model=seat["planned_model"],
                        reasoning=seat["planned_reasoning"],
                        labels=MappingProxyType(
                            normalize_member_labels(seat["labels"])
                        ),
                    )
                    for seat in prior_members
                }
    hub_usage = evidence.team_usage if is_team and team_sidecars_allowed else None
    hub = hub_usage or TeamUsageSummary()
    if is_team and hub_usage is None:
        # `result.json` names a seat that left no trace, even with the files withheld.
        seats = evidence.team_usage
        if evidence.retained_metrics is None:
            seats = parse_team_evidence(None, usage_record).usage
        hub = replace(hub, untraced_seats=seats.untraced_seats if seats else 0)
    team_known: float | None = None
    coverage: dict[str, Any] = {}
    if is_team:
        # Harbor adds up only the seats that report it a cost, and the hub skips calls
        # it has no price for, so a total needs every trace or every call priced.
        traces = atif_number(evidence.atif_final_metrics or {}, "total_cost_usd")
        traced = atif_number(evidence.retained_metrics or {}, "known_cost_usd")
        *_, metered, _ = _merge_gateway_usage(None, None, None, None, trial_gateway)
        team_known, cost_source, whole = settled_cost(
            (traces, CostMeasurementSource.ATIF_FINAL_METRICS, not hub.untraced_seats),
            (hub.cost_usd, CostMeasurementSource.HARBOR_CONTEXT, hub.covers_trial),
            (metered, CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT, True),
            (cost, None, False),
            (traced, None, False),
        )
        if not whole and cost_source == CostMeasurementSource.HARBOR_CONTEXT:
            coverage = _hub_coverage(hub)
        cost, cost_source = (team_known, cost_source) if whole else (None, None)
    self_hosted = _gateway_meters_agent_cost(
        _canonical_model_provider, evidence.agent_record, grading_only=grading_only
    )
    if self_hosted:
        team_known = None
        cost, cost_source = _gateway_metered_cost(_gateway_usage, _trials_in_job)
    if is_team:
        if _job_team_seats is not _JOB_TEAM_SEATS_UNSET:
            team_seat_rows = cast(tuple[JobTeamSeat, ...], _job_team_seats)
        else:
            seat_job_id = (
                source_agent_job_id
                or (
                    lineage.source_job_id
                    if lineage is not None and lineage.retry_of_trial_id is not None
                    else None
                )
                or job_id
            )
            if seat_job_id is not None:
                team_seat_rows = (
                    await load_job_team_seat_rows(session, [seat_job_id])
                ).get(seat_job_id, ())
    write_members = (
        is_team
        and not run_members
        and (not grading_only or evidence.agent_record is not None)
    )
    rows: list[dict[str, Any]] = []
    if write_members:
        raw_usage_record = (
            evidence.agent_record if evidence.agent_record is not None else trial_result
        )
        merged_members = merge_team_member_evidence(
            evidence.team_members if authoritative else (),
            planned_seats=_planned_team_seats(team_seat_rows) or _job_roster,
            result_payload=raw_usage_record if team_sidecars_allowed else {},
        )
        rows = _scrub_team_member_rows(trial_id, merged_members, scrub=scrub)
    facts = run_members or rows
    frozen = team_seat_config_map(team_seat_rows)
    lineup_seats = frozen or member_seat_config_map(facts)
    if lineup := team_lineup(lineup_seats):
        harbor_payload["lineup_digest"] = lineup[1]
    # A bare hosted result without parsed evidence cannot establish its own plan.
    parsed = (
        harness != TEAM_HARNESS or _job_roster or evidence.team_members or run_members
    )
    team_seats_config = (
        scoring_seats(frozen, lineup_seats if parsed else {}, _team_operator) or {}
        if is_team
        else None
    )
    package_team = is_team and _package_source is not None
    if is_team and _package_source is not None:
        configuration_source = _package_source
    evaluated = (
        evaluate_configuration(
            scrubbed_trial,
            judge_env=judge_env,
            credential_source=configuration_source,
            resolved_model_name=resolved_model_name,
            model_quantization=model_quantization,
            judge_model_quantization=judge_model_quantization,
            model_parameters=model_parameters,
            compaction_settings=compaction_settings,
            self_hosted_model=self_hosted_model,
            judge_credential_source=judge_credential_source,
            judge_credential_provider=judge_credential_provider,
            agent_proxy=_agent_proxy,
            judge_proxy=_judge_proxy,
            agent_credential_provider=agent_credential_provider,
            uses_gateway_route=uses_gateway_route,
            judge_credential_exposed=judge_credential_exposed,
            judge_isolation_unproven=judge_isolation_unproven,
            judge_model_exposed=judge_model_exposed,
            agent_uses_gateway_route=agent_routed,
            team_seats=team_seats_config,
            team_operator=_team_operator,
            is_package_launcher=package_team,
        )
        if source_quantization_proven
        else UnrecordedReason.REGRADE_SOURCE_UNPROVEN
    )
    if is_team:
        efforts_ran = observed_team_levels(
            ([row[column.key] for column in SEAT_COLUMNS] for row in facts), logged
        )
    else:
        efforts_ran = evidence.reasoning_efforts or await _route_default_efforts(
            session,
            evaluated,
            source_agent_job_id or job_id,
            job_id
            if source_agent_job_id is not None
            or (lineage is not None and lineage.retry_of_trial_id is not None)
            else None,
        )
    if efforts_ran:
        harbor_payload[RETAINED_REASONING_EFFORTS_KEY] = list(efforts_ran)

    retained = (
        dict(evidence.retained_metrics)
        if evidence.retained_metrics is not None
        else None
    )
    if (
        retained is not None
        and cost == 0
        and cost_source is CostMeasurementSource.HARBOR_CONTEXT
        and not is_team
        and not retained.get("cost_usd_covered_trajectories")
    ):
        cost, cost_source = None, None
    if context.harbor_replay_costs is not None:
        context.harbor_replay_costs[trial_id] = None
    if previous_trial is not None:
        if (
            not evidence.agent_trial_name
            and job_id is not None
            and previous_trial.job_id == job_id
            and previous_trial.agent_trial_name
        ):
            harbor_payload[AGENT_TRIAL_NAME_KEY] = previous_trial.agent_trial_name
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
        # Review finding shown invalid: a replay with only `result.json` cannot tell
        # a whole stored total from one that missed seats, so it reads partial.
        copied_previous_partial = (copied_previous_harbor and previous_placeholder) or (
            is_team
            and (
                previous_trial_source == CostMeasurementSource.HARBOR_CONTEXT
                or (
                    previous_trial_source == CostMeasurementSource.ATIF_FINAL_METRICS
                    and hub.untraced_seats > 0
                )
            )
        )
        if (
            context.harbor_replay_costs is not None
            and copied_previous_harbor
            and previous_trial_cost is not None
        ):
            context.harbor_replay_costs[trial_id] = (
                previous_trial_cost,
                previous_placeholder,
            )
        preserve_previous_cost = (
            not copied_previous_partial
            and not copied_previous_estimate
            and previous_trial_cost is not None
            and settled_cost(
                (previous_trial_cost, None, True), (team_known, None, False)
            )[2]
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
    if (
        is_team
        and previous_trial is not None
        and not (self_hosted or copied_previous_estimate)
    ):
        # A replay with fewer files still knows what an earlier one read.
        previous_known = atif_number({"k": previous_trial.known_cost_usd}, "k")
        if previous_known and previous_known > (team_known or 0):
            coverage = {k: getattr(previous_trial, k) for k in HUB_COVERAGE_FIELDS}
        team_known, cost_source, whole = settled_cost(
            (cost, cost_source, True),
            (team_known, None, False),
            (previous_known, None, False),
        )
        cost, cost_source = (team_known, cost_source) if whole else (None, None)
    known_tokens: tuple[int | None, ...] = (None, None, None)
    if is_team:
        earlier = {k: getattr(previous_trial, k, None) for k in _KNOWN_AMOUNTS}
        (n_input, n_cache, n_output), known_tokens = _team_tokens(
            [(n_input, n_cache, n_output), _known_tokens(evidence.retained_metrics)],
            _known_tokens(earlier),
            evidence.atif_final_metrics or {},
            hub,
            trial_gateway,
        )
    if (
        retained is not None
        and retained.get("total_trajectories", 0) > 1
        and not is_team
    ):
        harbor_totals = _token_cost_totals(usage_record)
        for index, token_field in enumerate(
            ("prompt_tokens", "cached_tokens", "completion_tokens")
        ):
            if (
                not harbor_totals[index]
                and retained.get(f"{token_field}_covered_trajectories", 0)
                < retained["total_trajectories"]
            ):
                if index == 0:
                    n_input = None
                elif index == 1:
                    n_cache = None
                else:
                    n_output = None
    retained = await _usage_summary(
        session,
        retained,
        (n_input, n_cache, n_output),
        known_tokens,
        cost,
        team_known,
        hub,
        coverage=coverage,
        job_id=source_agent_job_id or job_id,
        harness=agent_info.get("name", ""),
        model=model_info.get("name"),
        provider=model_info.get("provider"),
        catalogs=context.catalogs,
        catalog_cache=context.catalog_cache,
        is_team=is_team,
    )
    if retained is not None:
        harbor_payload[RETAINED_METRICS_KEY] = retained

    from ge_api.services.visibility import job_evidence_allowed

    private_execution = sa.exists().where(
        JobSubmission.job_id.in_([job_id, source_agent_job_id]),
        ~job_evidence_allowed(None),
    )
    finished_at = _timestamp(scrubbed_trial.get("finished_at"))
    reward_source = (
        zero_reward_view(trial_result)
        if error_zero and attempt_failure is None
        else trial_result
    )
    effective_reward_errors = reward_errors if sidecars_allowed else None
    grader_task_digest, rubric_revision = _resolve_rubric_metadata(
        scrubbed_trial, evidence, task_digest=task_digest, scrub=scrub
    )
    grade_status, grade_authoritative = _grade_status_and_authority(
        reward_source,
        evidence=evidence,
        reward_errors=effective_reward_errors,
        attempt_failure=attempt_failure,
        exception_type=effective_exception_type,
        reward_withheld=reward_withheld,
        finished=finished_at is not None,
    )
    values: dict[str, Any] = {
        "owner_only": private_execution,
        "trial_id": trial_id,
        "job_id": job_id,
        "trial_name": scrubbed_trial.get("trial_name") or str(trial_id),
        "trial_uri": scrubbed_trial.get("trial_uri"),
        "task_id": task_id,
        "task_name": scrubbed_trial.get("task_name") or "unknown",
        "task_checksum": task_checksum,
        "task_digest": task_digest,
        "grader_task_digest": grader_task_digest,
        "rubric_revision": rubric_revision,
        "grade_status": grade_status,
        "dataset_source": scrubbed_trial.get("source"),
        "agent_id": agent_id,
        "agent_name": agent_name,
        "agent_version": _agent_version(agent_info),
        "model_id": model_id,
        "model_name": model_info.get("name"),
        "model_provider": model_info.get("provider"),
        "resolved_model_name": resolved_model_name,
        "reported_agent_version": reported_agent_version,
        "agent_version_check": agent_version_check,
        **configuration_columns(evaluated),
        "verifier_environment_mode": scrubbed_trial.get("verifier_environment_mode"),
        "exception_type": effective_exception_type,
        "started_at": _timestamp(scrubbed_trial.get("started_at")),
        "finished_at": finished_at,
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

    excluded_update_keys = {"credential_source", "owner_only"}
    if not grade_authoritative:
        excluded_update_keys |= {
            "grade_status",
            "grader_task_digest",
            "rubric_revision",
        }
    persisted_source = await session.scalar(
        pg_insert(Trial)
        .values(**values)
        .on_conflict_do_update(
            index_elements=[Trial.trial_id],
            set_={
                **{
                    key: value
                    for key, value in values.items()
                    if key not in excluded_update_keys
                },
                "owner_only": sa.or_(Trial.owner_only, private_execution),
            },
        )
        .returning(Trial.credential_source)
    )
    if persisted_source is None:  # pragma: no cover -- NOT NULL + RETURNING
        raise RuntimeError("trial credential provenance was not persisted")
    persisted_configuration_source = (
        configuration_source
        if package_team
        else configuration_credential_source(persisted_source, source_agent_source)
    )
    if persisted_configuration_source != configuration_source:
        evaluated = (
            evaluate_configuration(
                scrubbed_trial,
                judge_env=judge_env,
                credential_source=persisted_configuration_source,
                resolved_model_name=resolved_model_name,
                model_quantization=model_quantization,
                judge_model_quantization=judge_model_quantization,
                model_parameters=model_parameters,
                compaction_settings=compaction_settings,
                self_hosted_model=self_hosted_model,
                judge_credential_source=judge_credential_source,
                judge_credential_provider=judge_credential_provider,
                agent_proxy=_agent_proxy,
                judge_proxy=_judge_proxy,
                agent_credential_provider=agent_credential_provider,
                uses_gateway_route=uses_gateway_route,
                judge_credential_exposed=judge_credential_exposed,
                judge_isolation_unproven=judge_isolation_unproven,
                judge_model_exposed=judge_model_exposed,
                agent_uses_gateway_route=agent_routed,
                team_seats=team_seats_config,
                team_operator=_team_operator,
                is_package_launcher=package_team,
            )
            if source_quantization_proven
            else UnrecordedReason.REGRADE_SOURCE_UNPROVEN
        )
        await session.execute(
            sa.update(Trial)
            .where(Trial.trial_id == trial_id)
            .values(**configuration_columns(evaluated))
        )
    if isinstance(evaluated, UnrecordedReason):
        # One warning per ingest of an unrecorded trial, so more of them after a
        # Harbor pin move show in the logs the same day.
        logger.warning(
            "evaluation config unrecorded: %s (trial %s)", evaluated.value, trial_id
        )
    elif await record_default_efforts(session, evaluated[0], evaluated[1], efforts_ran):
        context.labelled.add(evaluated[1])
    if _context is None:
        await notify_leaderboard_pages(session, configs=context.labelled)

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
    # An unproven trial (the Docker lane, or a regrade whose agent ran in its source
    # job) carries them only when its reader read them.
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
            reward_source,
            reward_errors=effective_reward_errors,
            scrub=scrub,
            attempt_failure=attempt_failure,
            reward_withheld=reward_withheld,
        )
        # A failed or withheld attempt is not scored: suppress criterion rows too.
        details_allowed = (
            sidecars_allowed and attempt_failure is None and not reward_withheld
        )
        await _ingest_criterion_results(
            session,
            trial_id,
            trial_result,
            agent_name=harness,
            reward_details=reward_details if details_allowed else None,
            has_sidecar=evidence.reward_details_present and details_allowed,
            exception_type=effective_exception_type,
            attempt_failed=attempt_failure is not None,
            reward_withheld=reward_withheld,
            scrub=scrub,
        )

    if write_members and (authoritative or rows):
        await _ingest_team_members(session, trial_id, rows)

    costed = False
    if any(v is not None for v in (n_input, n_cache, n_output, cost)) or (
        previous_trial is not None and previous_trial.ledger_trial_id is not None
    ):
        written = checked_cache_writes(retained, n_input=n_input, n_cache=n_cache)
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
        if written is not None:
            cost_values["n_cache_write_tokens"] = written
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

    if attempt_failure is not None and attempt_failure.phase == "agent":
        # As the backfills do, fail the scored replacements of a source that stores an
        # agent failure here; any other failure walks nothing.
        stored = await session.get(Trial, trial_id, populate_existing=True)
        if stored is not None:
            # Review finding shown invalid: the recheck is asked with no replacement
            # yet, since one scored after this walk reads is found only by it (see
            # `..._scored_in_the_ingest_walks_window_...`); two queries per chain link
            # are the backfills' own, and no measured depth or latency asks for a skip.
            replaced: list[UUID] = []
            jobs: set[UUID] = set()
            # Review finding shown invalid: a retry's own ingest and the backfills
            # already store the source's failure, message included; a non-owner's
            # read drops it (`trial_projection`), so this path stores no more.
            await fail_replacements_of(
                session, stored, attempt_failure, replaced=replaced, jobs=jobs
            )
            # Review finding shown invalid: the worker's terminal pass and `finish`
            # demote the source's own job after this ingest; only a replacement's
            # job, already succeeded, needs this ask.
            if replaced:
                ask_demotion(session, jobs)
    if grading_only and lineage is not None and attempt_failure is None:
        # The source's failure may commit after the read above, so read it again once
        # this score has committed (#2534).
        ask_recheck(
            session,
            partial(
                _recheck_replacement,
                trial_id=trial_id,
                retry_of_trial_id=lineage.retry_of_trial_id,
                source_agent_job_id=lineage.source_agent_job_id,
                agent_record=evidence.agent_record,
                # Review finding shown invalid: these are the read above's inputs, held
                # only until this commit's own recheck runs, not across requests; a
                # job's provenance is set once at creation, and the recheck rereads
                # every stored row it classifies against.
                read=partial(
                    _regrade_source_failure,
                    retry_of_trial_id=lineage.retry_of_trial_id,
                    source_agent_job_id=lineage.source_agent_job_id,
                    provenance=lineage.source_agent_provenance,
                    agent=evidence.source_agent,
                    trial_result=scrubbed_trial,
                    reward_errors=reward_errors,
                    scored_error=scored_error,
                    source_task_snapshot=_source_task_snapshot,
                ),
            ),
        )

    context.team_run |= is_team
    return n_rewards, costed


async def storable_criterion_rows(
    session: AsyncSession,
    trial_id: UUID,
    reward_details: Mapping[str, Any] | None,
    *,
    scrub: Callable[[str], str],
    agent_name: str = "",
) -> list[CriterionResult]:
    """The criterion rows these details would store: parsed, and bound to the
    trial's terminal dimensions. Empty when either check fails."""
    try:
        rows = (
            parse_reward_details(reward_details, scrub=scrub, keep_repeated_names=True)
            if agent_name == TEAM_HARNESS
            else parse_reward_details(reward_details, scrub=scrub)
        )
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
    agent_name: str = "",
    attempt_failed: bool = False,
    reward_withheld: bool = False,
    scrub: Callable[[str], str],
) -> None:
    """Replace criterion rows only from typed terminal evidence."""
    verifier_result = trial_result.get("verifier_result")
    explicit_void = bool(exception_type) and verifier_result is None
    # A failed or withheld attempt still deletes prior scored criterion rows.
    if (
        not has_sidecar
        and not explicit_void
        and not attempt_failed
        and not reward_withheld
    ):
        return

    rows = (
        await storable_criterion_rows(
            session, trial_id, reward_details, scrub=scrub, agent_name=agent_name
        )
        if has_sidecar and not reward_withheld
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


#: Reward rows per insert: at seven columns each, under asyncpg's 32,767 binds.
REWARD_ROWS_PER_INSERT = 4000


async def _ingest_rewards(
    session: AsyncSession,
    trial_id: UUID,
    trial_result: dict[str, Any],
    *,
    reward_errors: Mapping[str, Any] | None,
    scrub: Callable[[str], str] = shape_scrub,
    attempt_failure: AttemptFailure | None = None,
    reward_withheld: bool = False,
) -> int:
    """Persist root and step rewards, replacing authoritative prior grades.
    Withheld grades suppress scored rows; failed attempts rewrite them to errored."""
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
                "error": (
                    attempt_failure.message
                    if attempt_failure.code == SOURCE_AGENT_OUTCOME_UNKNOWN
                    else attempt_failure.code
                ),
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

    if reward_withheld:
        numeric_dimensions: dict[str, float] = {}
        authoritative = True
    else:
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
    # A fatal egress failure similarly voids the whole sandbox and clears prior rows.
    if attempt_failure is not None or is_fatal_egress_trial(trial_result):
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
    # One multi-row insert per chunk, not asyncpg's statement per row, so statement
    # triggers (score queue, run group asks) fire once per chunk, not per dimension.
    rows = list(rewards.values())
    for start in range(0, len(rows), REWARD_ROWS_PER_INSERT):
        chunk = rows[start : start + REWARD_ROWS_PER_INSERT]
        await session.execute(sa.insert(TrialReward).values(chunk))
    return len(rewards)


def _planned_team_seats(
    rows: Sequence[JobTeamSeat],
) -> dict[str, PlannedSeatSpec]:
    """Build `PlannedSeatSpec` records from frozen `JobTeamSeat` rows."""
    return {
        row.seat_name: PlannedSeatSpec(
            role=row.role,
            cli=row.cli,
            model=row.model,
            reasoning=row.reasoning,
            labels=MappingProxyType(normalize_member_labels(row.labels)),
        )
        for row in rows
    }


def _known_tokens(*reads: Mapping[str, Any] | None) -> tuple[int | None, ...]:
    """The most input, cached and output tokens that one of the summaries knows of."""
    counts = ([atif_count(r or {}, k) for r in reads] for k in _KNOWN_AMOUNTS[:3])
    return tuple(max((n for n in ns if n is not None), default=None) for ns in counts)


def _team_tokens(
    amounts: list[tuple[int | None, ...]],
    earlier: tuple[int | None, ...],
    traces: Mapping[str, Any],
    hub: TeamUsageSummary,
    gateway: GatewayUsage | None,
) -> tuple[tuple[int | None, ...], tuple[int | None, ...]]:
    """A team trial's input, cached and output tokens: the totals of the first source
    that counted every seat, never below the *amounts* known, and the most of each."""

    def most(*counts: tuple[int | None, ...]) -> tuple[int | None, ...]:
        """The most of each count. A source with no count above 0 counted nothing, so
        its 0 is no known amount."""
        return tuple(
            max((v for v in vs if v is not None), default=None)
            for vs in zip((None,) * 3, *filter(any, counts), strict=True)
        )

    seats = (hub.n_input_tokens, hub.n_cache_tokens, hub.n_output_tokens)
    read = most(*amounts, seats)
    known = most(read, earlier)
    whole: list[tuple[tuple[int | None, ...], tuple[int | None, ...]]] = []
    if hub.counts_tokens:
        # Only the seats' own counts, when this read has all, may lower *earlier* ones.
        cached = hub.n_cache_tokens if hub.counts_cached else None
        whole.append(((hub.n_input_tokens, cached, hub.n_output_tokens), read))
    if not hub.untraced_seats:
        # `complete_metrics` made these, so a count one trace lacks is None here.
        totals = tuple(atif_count(traces, total) for total, _ in METRIC_FIELDS[:3])
        whole.append((totals, known))
    if gateway is not None and gateway.requests:
        totals = (gateway.prompt_tokens, None, gateway.completion_tokens)
        whole.append((totals, known))
    for totals, floor in whole:
        if totals != (None, None, None) and all(
            v is None or v >= (k or 0) for v, k in zip(totals, floor, strict=True)
        ):
            return totals, floor
    return (None, None, None), known


def _hub_coverage(hub: TeamUsageSummary) -> dict[str, Any]:
    """Request coverage belonging to a partial hub cost."""
    total, missing = hub.requests, hub.unpriced_requests
    return {
        "known_cost_source": "hub",
        "total_requests": total,
        "priced_requests": total - missing if total and missing is not None else None,
    }


async def _usage_summary(
    session: AsyncSession,
    retained: dict[str, Any] | None,
    tokens: Sequence[int | None],
    known_tokens: Sequence[int | None],
    cost: float | None,
    team_known: float | None,
    hub: TeamUsageSummary,
    *,
    coverage: dict[str, Any],
    job_id: UUID | None,
    harness: str,
    model: str | None,
    provider: str | None,
    catalogs: ModelCatalogService | None = None,
    catalog_cache: dict[str, Any] | None = None,
    is_team: bool | None = None,
) -> dict[str, Any] | None:
    """The usage summary a trial stores: *retained* with its totals and known amounts,
    or a new one when it had none; None when nothing is known either."""
    if retained is None and (any(known_tokens) or (cost is None and team_known)):
        # A whole cost with no summary was recorded apart from any trajectory.
        retained = with_recorded_job_cost(MISSING_INVENTORY, cost)
    if retained is None:
        return None
    # Review finding shown invalid: every summary here is made by
    # `summarize_trajectories` or from `MISSING_INVENTORY`, and both set this key.
    if hub.untraced_seats:
        retained["total_trajectories"] += hub.untraced_seats
    if cost is not None:
        retained = with_measured_trial_cost(retained, cost)
    if harness == TEAM_HARNESS if is_team is None else is_team:
        retained = with_known_trial_tokens(retained, known_tokens)
    for (_, kind), value in zip(METRIC_FIELDS[:3], tokens, strict=True):
        if value is not None:
            retained[f"known_{kind}"] = value
            retained[f"{kind}_covered_trajectories"] = retained["total_trajectories"]
    retained = await estimate_retained_cost(
        session,
        job_id,
        harness,
        model,
        retained,
        catalogs=catalogs,
        catalog_cache=catalog_cache,
        provider=provider,
    )
    # Review finding shown invalid: a known $0 is left out on purpose. The hub logs
    # $0 for a call it refused, so beside unpriced calls it is no cost.
    if cost is None and team_known:
        # After the estimate, which adds up the traces alone and can fall below it.
        retained = with_known_trial_cost(retained, team_known, **coverage)
    return retained


async def reread_team_tokens(
    session: AsyncSession, trial: Trial, payload: dict[str, Any], hub: TeamUsageSummary
) -> tuple[tuple[int | None, ...], dict[str, Any] | None]:
    """The token totals and summary that a first ingest of an uploaded team *trial*'s
    files stores, with the cost the trial already has."""
    stored = trial.retained_metrics or {}
    tokens, known = _team_tokens(
        [_token_cost_totals(payload)[:3]], _known_tokens(stored), {}, hub, None
    )
    summary = await _usage_summary(
        session,
        None,
        tokens,
        known,
        trial.cost_usd,
        atif_number(stored, "known_cost_usd"),
        hub,
        coverage={k: stored.get(k) for k in HUB_COVERAGE_FIELDS},
        job_id=trial.job_id,
        harness=trial.agent_name,
        model=trial.model_name,
        provider=trial.model_provider,
        is_team=True,
    )
    return tokens, summary


def _reward_withheld(trial_result: Mapping[str, Any]) -> bool:
    """Whether a record marked `reward_valid: False` holds a reward to withhold.
    Harbor also computes False where there is no reward: nothing is withheld there."""
    steps = trial_result.get("step_results")
    records = [trial_result, *(steps if isinstance(steps, list) else [])]
    return any(
        isinstance(record, Mapping)
        and isinstance(verifier := record.get("verifier_result"), Mapping)
        and holds_rewards(verifier)
        and any(mark.get("reward_valid") is False for mark in (record, verifier))
        for record in records
    )


def _resolve_rubric_metadata(
    trial: Mapping[str, Any],
    evidence: _TrialEvidence,
    *,
    task_digest: str | None,
    scrub: Callable[[str], str],
) -> tuple[str | None, str | None]:
    """Resolve `(grader_task_digest, rubric_revision)` with `lock.json` precedence."""
    verifier = trial.get("verifier_result")
    verifier = verifier if isinstance(verifier, Mapping) else {}
    meta = verifier.get("metadata")
    meta = meta if isinstance(meta, Mapping) else {}
    rubric = verifier.get("rubric")
    rubric = rubric if isinstance(rubric, Mapping) else {}
    allow_verifier = _sidecars_allowed(evidence)
    verifier_digest = (
        _digest(verifier.get("grader_task_digest"))
        or _digest(meta.get("grader_task_digest"))
        or _digest(rubric.get("task_digest"))
        or _digest(rubric.get("digest"))
        if allow_verifier
        else None
    )
    verifier_revision = (
        _clean_rubric_revision(
            verifier.get("rubric_revision")
            or meta.get("rubric_revision")
            or rubric.get("revision")
            or rubric.get("rubric_revision")
        )
        if allow_verifier
        else None
    )
    grader_task_digest = _credential_free(
        _digest(evidence.grader_task_digest) or verifier_digest or task_digest,
        scrub,
    )
    rubric_revision = _credential_free(
        _clean_rubric_revision(evidence.rubric_revision) or verifier_revision,
        scrub,
    )
    return grader_task_digest, rubric_revision


def _has_unsuppressed_reward_error(
    numeric_dimensions: Mapping[str, float],
    reward_errors: Mapping[str, Any] | None,
) -> bool:
    """Whether *reward_errors* carries any error not masked by a scored dimension."""
    if not isinstance(reward_errors, Mapping):
        return False
    for dimension, outcome in reward_errors.items():
        if not isinstance(dimension, str) or not isinstance(outcome, Mapping):
            return True
        kind = normalize_reward_error_kind(outcome.get("kind"))
        if kind == "aggregate" and dimension in numeric_dimensions:
            continue
        return True
    return False


def _grade_status_and_authority(
    reward_source: Mapping[str, Any],
    *,
    evidence: _TrialEvidence,
    reward_errors: Mapping[str, Any] | None,
    attempt_failure: AttemptFailure | None,
    exception_type: str | None,
    reward_withheld: bool,
    finished: bool,
) -> tuple[str | None, bool]:
    """Compute `(grade_status, grade_authoritative)` matching `_ingest_rewards`."""
    if evidence.authority == "absent":
        return None, True
    if reward_withheld:
        return "withheld", True
    numeric_dimensions, has_reward_map = collect_reward_dimensions(
        reward_source, failed_attempt_rewrite=attempt_failure is not None
    )
    has_error_map = isinstance(reward_errors, Mapping)
    fatal_egress = is_fatal_egress_trial(reward_source)
    authoritative = (
        has_reward_map or has_error_map or attempt_failure is not None or fatal_egress
    )
    if not authoritative:
        if not finished:
            return None, False
        return ("errored" if exception_type is not None else "incomplete"), False
    if (
        attempt_failure is not None
        or fatal_egress
        or exception_type is not None
        or _has_unsuppressed_reward_error(numeric_dimensions, reward_errors)
    ):
        return "errored", True
    if numeric_dimensions:
        return "complete", True
    return ("incomplete" if finished else None), True


def _scrub_optional_text(value: str | None, scrub: Callable[[str], str]) -> str | None:
    """Scrub one optional string field, returning None when absent."""
    return scrub(value) if value is not None else None


def _scrub_labels(
    labels: Mapping[str, str], scrub: Callable[[str], str]
) -> dict[str, str]:
    """Scrub each label key and value, dropping entries emptied by redaction."""
    cleaned: dict[str, str] = {}
    for raw_key, raw_value in normalize_member_labels(labels).items():
        key, value = scrub(raw_key).strip(), scrub(raw_value).strip()
        if key and value:
            cleaned[key] = value
    return cleaned


def _scrub_team_member_rows(
    trial_id: UUID,
    members: Sequence[TeamMemberEvidence],
    *,
    scrub: Callable[[str], str],
) -> list[dict[str, Any]]:
    """Scrub all non-enum member fields and fail closed on colliding seat names."""
    seen_raw: dict[str, str] = {}
    rows: list[dict[str, Any]] = []
    for member in members:
        safe_seat = scrub(member.seat_name).strip()
        if not safe_seat:
            raise ValueError("team member seat name must be non-empty")
        previous_raw = seen_raw.get(safe_seat)
        if previous_raw is not None and previous_raw != member.seat_name:
            raise ValueError(
                "team member seat names collide after credential redaction"
            )
        if previous_raw is not None:
            continue
        seen_raw[safe_seat] = member.seat_name
        if member.lifecycle_status not in _VALID_TEAM_LIFECYCLE_STATUSES:
            raise ValueError("invalid team member lifecycle status")
        rows.append(
            {
                "trial_id": trial_id,
                "seat_name": safe_seat,
                "role": _scrub_optional_text(member.role, scrub),
                "labels": _scrub_labels(member.labels, scrub),
                "planned_cli": _scrub_optional_text(member.planned_cli, scrub),
                "planned_model": _scrub_optional_text(member.planned_model, scrub),
                "planned_reasoning": _scrub_optional_text(
                    member.planned_reasoning, scrub
                ),
                "observed_cli": _scrub_optional_text(member.observed_cli, scrub),
                "observed_model": _scrub_optional_text(member.observed_model, scrub),
                "observed_version": _scrub_optional_text(
                    member.observed_version, scrub
                ),
                "observed_reasoning": _scrub_optional_text(
                    member.observed_reasoning, scrub
                ),
                "lifecycle_status": member.lifecycle_status,
                "assigned": member.assigned,
                "assignment_count": member.assignment_count,
                "startup_error": _scrub_optional_text(member.startup_error, scrub),
                "trajectory_path": _scrub_optional_text(member.trajectory_path, scrub),
                "n_steps": member.n_steps,
                "n_input_tokens": member.n_input_tokens,
                "n_cache_tokens": member.n_cache_tokens,
                "n_output_tokens": member.n_output_tokens,
                "cost_usd": member.cost_usd,
                "unpriced_requests": member.unpriced_requests,
                "trace_digest": _credential_free(_digest(member.trace_digest), scrub),
            }
        )
    return rows


async def _ingest_team_members(
    session: AsyncSession,
    trial_id: UUID,
    rows: list[dict[str, Any]],
) -> None:
    """Replace the trial's members with the scrubbed rows used for scoring."""
    await session.execute(
        sa.delete(TrialTeamMember).where(TrialTeamMember.trial_id == trial_id)
    )
    if rows:
        await session.execute(sa.insert(TrialTeamMember).values(rows))


def _agent_version(agent_info: Mapping[str, Any]) -> str | None:
    """The version Harbor recorded for the agent, cut to the bare version."""
    # Review finding shown invalid: the agent row and its prelock keep their own
    # missing-version and non-string rules, and both cut with `bare_version` too.
    version = agent_info.get("version")
    return bare_version(version) if isinstance(version, str) else None


async def _intern_agent(
    session: AsyncSession, agent_info: dict[str, Any]
) -> UUID | None:
    """The `agents` row id for the harness and its bare version, created when new."""
    name = agent_info.get("name")
    if not name:
        return None
    if not isinstance(name, str):
        raise ValueError("agent name must be a string")
    version = agent_info.get("version") or "unknown"
    if not isinstance(version, str):
        raise ValueError("agent version must be a string")
    version = bare_version(version)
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
                agents.add((name, bare_version(version)))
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


def _judge_cost_values(
    usage: GatewayUsage | None, previous: float | None = None
) -> dict[str, float]:
    """The job row's judge spend when its key answered a call, never below the stored
    one (as `cost_usd`); not part of the agent's `cost_usd` (TM-26)."""
    if usage is None or usage.requests == 0:
        return {}
    return {"judge_cost_usd": max(usage.spend_usd, previous or 0.0)}


async def record_job_spend_without_result(
    session: AsyncSession,
    job_id: UUID,
    gateway_usage: GatewayUsage | None,
    judge_usage: GatewayUsage | None,
) -> bool:
    """Retain known costs for a missing result and report whether an upsert ran."""
    costs = _judge_cost_values(judge_usage)
    if gateway_usage is not None and gateway_usage.requests > 0:
        costs["cost_usd"] = gateway_usage.spend_usd
    if not costs:
        return False
    source = (
        {"cost_measurement_source": CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT}
        if "cost_usd" in costs
        else {}
    )
    statement = pg_insert(Job).values(
        job_id=job_id, harbor_payload=Job.spend_only_payload(), **costs, **source
    )
    updates: dict[str, Any] = {
        column: sa.func.greatest(Job.__table__.c[column], statement.excluded[column])
        for column in costs
    }
    if source:
        updates["cost_measurement_source"] = sa.case(
            (
                sa.or_(
                    Job.cost_usd.is_(None), statement.excluded.cost_usd >= Job.cost_usd
                ),
                statement.excluded.cost_measurement_source,
            ),
            else_=Job.cost_measurement_source,
        )
    await session.execute(
        statement.on_conflict_do_update(index_elements=[Job.job_id], set_=updates)
    )
    return True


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
    """Keep a digest only if it matches `DIGEST_PATTERN` (`sha256:<64 hex>`)."""
    if isinstance(value, str) and _DIGEST_RE.fullmatch(value):
        return value
    return None
