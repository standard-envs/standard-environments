"""`ge-ingest` -- the platform's operator CLI over the corpus and its images.

    ge-ingest dataset          /path/to/harbor/apex-agents/tasks
    ge-ingest dataset-attempts sha256:<hex>
    ge-ingest job              /path/to/jobs/2026-08-17__15-41-37
    ge-ingest job-submit       <task_id> --agent nop
    ge-ingest image check      apex-agents-env:0.2.0

Named for what it started as. `image check` (SPEC 5.3f, D16) lives here rather
than in a third CLI because it operates on the same rows `dataset` writes --
certification is a column on `environment_images`, not a separate concern -- and
because `ng` is the *contributor's* CLI. The rule that keeps this coherent: this
binary is what an operator runs against the index, `ng` is what a contributor
runs against a task.

A CLI rather than a one-off script because this is not a one-off: the corpus
grows, jobs finish, and a job snapshotted mid-flight has to be re-read once its
trials land. Both commands are idempotent, so "run it again" is always the right
answer and never a dangerous one.

`--dry-run` verifies digests and reports what would happen without writing a row
or a byte. On a dataset that is the honest first move -- it answers "does our
content digest agree with Harbor's across this whole corpus" before committing
gigabytes to storage, and that question is worth more than the import itself.

`--limit N` takes the first N tasks or trials in manifest order. Deterministic
rather than sampled, so `--limit 5` twice means the same five.

argparse rather than typer: `ge-api` has no CLI framework in its dependencies
and this does not justify adding one.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import os
import re
import subprocess
import sys
import tempfile
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import ExitStack, asynccontextmanager, suppress
from dataclasses import asdict, replace
from decimal import Decimal
from functools import partial
from pathlib import Path, PurePosixPath
from stat import S_IMODE, S_ISDIR, S_ISREG
from typing import Literal, TypedDict, cast
from uuid import UUID, uuid4

import httpx
import sqlalchemy as sa
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.background import drain_beside
from ge_api.db.session import (
    dispose_engine,
    get_engine,
    get_sessionmaker,
    session_scope,
)
from ge_api.db.tables import (
    JobSubmission,
    Task,
    TaskTaxonomyAssignment,
    TaskTaxonomyClassificationRun,
    User,
    ValidityGateResult,
    ValidityGateRun,
)
from ge_api.schemas import SandboxSelection
from ge_api.services.analysis_findings import backfill_findings
from ge_api.services.analyze_rebuild import (
    LISTING,
    rebuild_owner,
    set_rebuild_starter,
)
from ge_api.services.analyze_stats import mark_default_effort_pages
from ge_api.services.api_keys import ApiKeyRefused, ApiKeyRepository
from ge_api.services.attempt_outcome_backfill import backfill_attempt_outcomes
from ge_api.services.bundle_restore import restore_layered_bundles
from ge_api.services.bundles import BundleError, lock_task_identities
from ge_api.services.cli_evidence_policy import EvidencePolicy
from ge_api.services.cli_evidence_storage import build_private_evidence_storage
from ge_api.services.cli_run_artifacts import (
    CliRunInventory,
    DatasetPublicationTarget,
    DatasetRunInventory,
    InventoryIssue,
    inventory_cli_runs,
)
from ge_api.services.cli_run_import import (
    CliRunArtifactError,
    CliRunImportConflict,
    CliRunImportIssue,
    CliRunImportReport,
    apply_cli_run_import,
    plan_cli_run_import,
)
from ge_api.services.compute_accounting import (
    ComputeAccounting,
    compute_accounting_scope,
)
from ge_api.services.content_store_sweep import (
    SweepRefused,
    configured_content_stores,
    sweep_content_store,
)
from ge_api.services.continuation import read_task_continuation
from ge_api.services.controlled_taxonomy_backfill import (
    ControlledBackfillInvalidSelection,
    ControlledBackfillReport,
    ControlledBackfillRetryableError,
    backfill_controlled_taxonomy,
    controlled_taxonomy_candidate_task_ids,
    controlled_taxonomy_status,
)
from ge_api.services.controlled_taxonomy_rollout import (
    ControlledTaxonomyAccountingBlocked,
    ControlledTaxonomyJournal,
    ControlledTaxonomyRolloutRefused,
    OpenRouterKeyMetadata,
    TaxonomyExit,
    TaxonomyRouteNotConfigured,
    fetch_openrouter_key_metadata,
    taxonomy_openrouter_route,
)
from ge_api.services.controlled_taxonomy_rollout import (
    taxonomy_fallback as _taxonomy_fallback,
)
from ge_api.services.controlled_taxonomy_rollout import (
    taxonomy_mode as _taxonomy_mode,
)
from ge_api.services.controlled_taxonomy_rollout import (
    taxonomy_scope as _taxonomy_scope,
)
from ge_api.services.cost_metrics_backfill import (
    backfill_cache_write_tokens,
    backfill_cost_metrics,
)
from ge_api.services.credential_import import (
    CLAUDE_CREDENTIALS_FILE,
    CODEX_AUTH_FILE,
    CODEX_KEY_FILE,
    import_credentials,
)
from ge_api.services.credentials import (
    CredentialForbidden,
    CredentialNotFound,
    CredentialRolesConflict,
    CredentialSelectionAmbiguous,
    CredentialUnusable,
    credential_health,
    list_credentials,
    migrate_secret_store,
    orphaned_secrets,
    settings_secret_refs,
)
from ge_api.services.dataset_catalog import (
    CatalogCheckoutRefused,
    load_catalog_snapshot,
)
from ge_api.services.dataset_images import (
    DatasetImagePublisher,
    ImagePublishError,
    LocalShell,
    Shell,
    SshShell,
    batch_registry,
    dataset_dir_for,
    dataset_images_ready,
)
from ge_api.services.dataset_license_refresh import (
    PublicationNotFound,
    refresh_licenses,
)
from ge_api.services.dataset_pipelines import (
    PipelineBlocked,
    PipelineNotFound,
    PipelineRunActive,
    PipelineRunNotFound,
    PipelineWorkflowDispatchFailed,
    list_cli_run_followup_candidates,
    list_definitions,
    replace_catalog_snapshot,
    resume_run,
    start_run,
)
from ge_api.services.docker_output_backfill import (
    backfill_docker_run_outputs,
    remove_shipped_docker_run_outputs,
)
from ge_api.services.evaluation_config_backfill import backfill_evaluation_configs
from ge_api.services.fork_admission import (
    ForkAdmission,
    admit_fork,
    fork_admission_bound,
    fork_admission_scope,
)
from ge_api.services.fork_run_returns import revalidate_returns
from ge_api.services.fork_taxonomy_backfill import backfill_fork_taxonomy
from ge_api.services.forks import (
    ForkRefused,
    ForkSourceMissing,
    fork_task,
    lock_fork_sources,
)
from ge_api.services.gate import (
    NOP_AGENT,
    GateRunRefused,
    enqueue_gate_run_idempotent,
    gate_requires_judge,
)
from ge_api.services.harbor_dataset_curate import (
    CurationRefused,
    curate_dataset,
)
from ge_api.services.harbor_dataset_import import (
    DatasetPublisher,
    HarborDatasetImporter,
    ImportLimits,
    LocalManifestReader,
    ManifestLocation,
    RejectingDatasetPublisher,
)
from ge_api.services.harbor_dataset_publish import (
    PostgresDatasetPublisher,
    read_import_attempts,
)
from ge_api.services.harbor_pricing_backfill import (
    AGGREGATE_PRICED_AGENTS,
    backfill_harbor_pricing,
    fetch_runner_price_map,
)
from ge_api.services.harness_releases import freeze_launch_versions
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.image_compose import (
    DEFAULT_BUILD_TIMEOUT_SECONDS,
    ComposeError,
    compose_image,
    format_selection,
    record_composition,
)
from ge_api.services.image_contract import (
    DEFAULT_MCP_TIMEOUT_SECONDS,
    DEFAULT_TIMEOUT_SECONDS,
    ContractCheckError,
    certify_image,
    record_contract_check,
)
from ge_api.services.image_spec import SpecError
from ge_api.services.ingest import (
    DatasetIngestReport,
    DigestMismatchError,
    IngestError,
    JobIngestReport,
    ingest_dataset,
    ingest_job,
)
from ge_api.services.job_demotion import demote_failed_jobs, jobs_with_stored_failures
from ge_api.services.job_deployment import retag_job_deployment
from ge_api.services.job_logs import lane_output_storage_for
from ge_api.services.jobs import (
    JobSubmissionRefused,
    require_stored_archive,
    submit_task_job,
)
from ge_api.services.launch_admission import LaunchAdmission, admission_scope
from ge_api.services.mcp_catalog import sync_catalog
from ge_api.services.orgs import fork_org
from ge_api.services.pass_timing import timed_pass
from ge_api.services.reasoning_effort_backfill import (
    READ_CONCURRENCY,
    backfill_reasoning_efforts,
)
from ge_api.services.round_registry_ask import set_round_registry_starter
from ge_api.services.run_group_lanes import EXECUTION_LANES, lane_providers
from ge_api.services.sandbox import resolve_sandbox
from ge_api.services.score_drain import set_score_drain_starter
from ge_api.services.score_projection import drain_queued
from ge_api.services.se_key_access import grant_se_key
from ge_api.services.search_metrics_rollup import (
    RollupBenchmarkNotFoundError,
    rollup_search_metrics,
)
from ge_api.services.skill_overlays import (
    SkillOverlayNotFound,
    launch_overlay_record,
)
from ge_api.services.soft_refusal_backfill import backfill_soft_refusals
from ge_api.services.storage_sync import sync_storage
from ge_api.services.task_metadata_import import import_task_metadata
from ge_api.services.task_runtime_backfill import backfill_task_runtime
from ge_api.services.task_search_mcps import backfill_task_search_mcps
from ge_api.services.task_storage import TaskStorageUnreachable
from ge_api.services.task_taxonomy import set_taxonomy_alias
from ge_api.services.task_taxonomy_backfill import backfill_task_taxonomy
from ge_api.services.temporal_control import (
    StartedImages,
    TemporalDatasetWorkflowClient,
)
from ge_api.services.trace_metrics import (
    TrialSaver,
    refresh_trials,
    save_trial_metrics,
    trials_missing_metrics,
)
from ge_api.services.transfer_accounting import (
    TransferAccounting,
    transfer_accounting_scope,
)
from ge_api.services.trial_artifacts import (
    Resolve,
    ResolvedTrialArtifacts,
    resolve_trial_artifacts,
)
from ge_api.services.trial_records import (
    COPY_CONCURRENCY,
    save_trial_records,
    saved_group_tasks,
    trials_missing_records,
)
from ge_api.services.user_roles import RoleChangeRefused, set_role
from ge_api.services.verifier_details_backfill import (
    GraderRefusalBackfillReport,
    backfill_grader_refusals,
    backfill_verifier_details,
    preview_grader_refusals,
)
from ge_api.services.zero_search_build import build_zero_search
from ge_api.settings import ApiSettings, get_api_settings, resolved_catalog_keys
from ge_cli_core.models.job_env import JOB_ENV_SELECTOR_HELP, safe_job_env_selectors
from ge_core.adapters.dev_identity import DevHeaderIdentity
from ge_core.adapters.factory import (
    build_cost_meter,
    build_gcp_batch_runner,
    build_litellm_gateway,
    build_model_gateway,
    build_object_storage,
    build_secret_store,
)
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.adapters.model_catalogs import build_model_catalog_service
from ge_core.adapters.openrouter_taxonomy import (
    OpenRouterJevTaxonomyClassifier,
)
from ge_core.config import IdentityBackend, SecretsBackend, Settings, get_settings
from ge_core.harbor.launch_options import EFFORT_OPTION
from ge_core.models.catalog import ImageOrigin
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.task import GateRung, TaskProvenance
from ge_core.ports.identity import IdentityProvider, Principal, Role
from ge_core.ports.meter import SpendRefused
from ge_core.ports.model_gateway import ModelTarget
from ge_core.ports.runner import RunStatus
from ge_core.ports.secrets import EnumerableSecretStore, SecretStore
from ge_core.ports.storage import ObjectStorage
from ge_core.publish_progress import end_pass, start_pass
from ge_core.task_taxonomy import (
    TAXONOMY_CLASSIFIER_VERSION,
    TAXONOMY_REGISTRY,
)
from ge_core.taxonomy_report import (
    TaxonomyReportInvalid,
    taxonomy_report_from_document,
)


class _EvidencePolicyKwargs(TypedDict, total=False):
    evidence_policy: EvidencePolicy


class _PrivateStorageKwargs(TypedDict, total=False):
    private_storage: ObjectStorage


#: Imports are platform actions, not contributions, so they are owned by an
#: admin by default. `tasks.contributor_id` is a foreign key and something has
#: to sit there; attributing a benchmark corpus to a contributor would also make
#: it look like work someone is owed money for.
DEFAULT_OWNER = "dev-admin"

#: Credential failures a *submission* can hit, as one tuple because both queueing
#: verbs hit exactly the same four and they are all the same kind of event: the
#: run cannot be credentialed as asked, and the person who asked is still here to
#: be told. Uncaught, they reach the operator as a traceback -- which is how 015
#: found `gate` unusable for the R24 setup, since a user holding both an
#: Anthropic and a Codex subscription makes auto-selection ambiguous by
#: construction and the fix is a flag, not a stack trace.
#: The shape `import_attempts.manifest_digest` accepts, restated here because
#: the CLI has to answer "is there a manifest to file this receipt under?"
#: before it asks Postgres. Kept identical to
#: `ck_import_attempts_manifest_digest_format` in the M3 migration on purpose:
#: a looser test here would hand the column a value it rejects, and a stricter
#: one would drop a receipt the schema would have taken.
_MANIFEST_DIGEST_RE = re.compile(r"^sha256:[a-f0-9]{64}$")

CREDENTIAL_ERRORS = (
    CredentialRolesConflict,
    CredentialSelectionAmbiguous,
    CredentialNotFound,
    CredentialForbidden,
    CredentialUnusable,
)

#: Ten years -- long enough for any real automation, short enough that a typo
#: (an extra zero, a negative sign) cannot mint an effectively-permanent key.
_MAX_API_KEY_EXPIRY_DAYS = 3650


def _expires_in_days(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not an integer") from None
    if not 1 <= parsed <= _MAX_API_KEY_EXPIRY_DAYS:
        raise argparse.ArgumentTypeError(
            f"must be between 1 and {_MAX_API_KEY_EXPIRY_DAYS}, got {parsed}"
        )
    return parsed


def _positive_decimal(value: str) -> Decimal:
    try:
        parsed = Decimal(value)
    except ArithmeticError:
        raise argparse.ArgumentTypeError(f"{value!r} is not a decimal") from None
    if not parsed.is_finite() or parsed <= 0:
        raise argparse.ArgumentTypeError("must be a finite positive decimal")
    return parsed


def _non_negative_decimal(value: str) -> Decimal:
    """Parse a known request cost, including a confirmed zero charge."""
    try:
        parsed = Decimal(value)
    except ArithmeticError:
        raise argparse.ArgumentTypeError(f"{value!r} is not a decimal") from None
    if not parsed.is_finite() or parsed < 0:
        raise argparse.ArgumentTypeError("must be a finite nonnegative decimal")
    return parsed


def _non_negative_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not an integer") from None
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be zero or more")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    """The `ge-ingest` parser with every subcommand and its options."""
    parser = argparse.ArgumentParser(
        prog="ge-ingest",
        description="Load a Harbor dataset or job output into the platform index.",
    )
    parser.add_argument(
        "--verbose", "-v", action="store_true", help="Log every progress line."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("path", type=Path)
    common.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Only process the first N entries, in manifest order.",
    )
    common.add_argument(
        "--dry-run",
        action="store_true",
        help="Verify and report without writing anything.",
    )
    # Review finding (Devin) invalid: a negative count means nothing to any command
    # sharing this option, `job` and `--expected-digest` included, so refusing it at
    # parse time changes no valid invocation; no caller passes one.
    common.add_argument(
        "--commit-every",
        type=_non_negative_int,
        default=25,
        help=(
            "Commit every N tasks so an interrupted run resumes rather than "
            "rolling back (default: 25). 0 for a single transaction."
        ),
    )
    common.add_argument(
        "--as-user",
        default=DEFAULT_OWNER,
        help=f"user_id to attribute the import to (default: {DEFAULT_OWNER}).",
    )

    dataset = sub.add_parser(
        "dataset",
        parents=[common],
        help="Ingest a Harbor dataset directory (dataset.toml + task dirs).",
    )
    dataset.add_argument(
        "--expected-digest",
        default=None,
        help=(
            "Validate a canonical harbor-dataset-manifest.v1.json against this "
            "sha256 digest. Dry run validates without Postgres or "
            "object-storage writes."
        ),
    )
    dataset.add_argument(
        "--taxonomy-report",
        type=Path,
        default=None,
        help=(
            "Canonical taxonomy-classification.v1.json required for a writing "
            "dataset import."
        ),
    )
    dataset.add_argument(
        "--allow-digest-drift",
        action="store_true",
        help=(
            "Index tasks whose content disagrees with dataset.toml, under the "
            "digest we computed. For a manifest known to be stale because the "
            "tree moved under it -- never to silence a suspected packer bug."
        ),
    )
    dataset.add_argument(
        "--no-layers",
        action="store_true",
        help=(
            "Store one tarball per task instead of per-file content-addressed "
            "layers (SPEC 12). Layers are the default: on this corpus they are "
            "169.5 GB of logical content in 11.32 GB of store, because "
            "effectively every byte of a bundle is world content it shares "
            "with hundreds of other tasks."
        ),
    )
    dataset.add_argument(
        "--verify-all",
        action="store_true",
        help=(
            "Rehash every task instead of a seeded sample (SPEC 5.3d). The "
            "default trusts the manifest -- Harbor's own output -- and spot-"
            "checks max(10, 5%%) of entries, because recomputing all of them "
            "means reading the corpus's full logical content to re-derive "
            "numbers we already have."
        ),
    )
    dataset.add_argument(
        "--sample-seed",
        type=int,
        default=0,
        help="Seed for spot-check selection. Fixed so a re-run checks the same tasks.",
    )
    dataset.add_argument(
        "--no-images",
        action="store_true",
        help=(
            "Skip environment-image resolution (SPEC 5.3e). Resolution shells "
            "out to docker; use this where docker is unavailable."
        ),
    )
    dataset.add_argument(
        "--extra-image",
        action="append",
        default=[],
        metavar="REF",
        help=(
            "Record an image the dataset builds but no task declares -- the "
            "grader, which separate-verifier mode builds per task. Repeatable."
        ),
    )
    dataset.add_argument(
        "--provenance",
        choices=[p.value for p in TaskProvenance],
        default=TaskProvenance.BENCHMARK_REFERENCE.value,
        help=(
            "Commercial eligibility of the imported tasks (SPEC 8.6). "
            "Defaults to benchmark_reference, which the database refuses to "
            "let into a listing or a free sample."
        ),
    )

    sub.add_parser(
        "job",
        parents=[common],
        help="Ingest a Harbor job output directory (result.json + trial dirs).",
    )

    cli_runs = sub.add_parser(
        "cli-runs",
        help="Project accepted historical CLI trials into task-specific runs.",
    )
    cli_runs.add_argument("catalog_root", type=Path)
    cli_runs.add_argument("--jobs-root", type=Path, required=True)
    cli_runs.add_argument(
        "--jobs-twin-root",
        type=Path,
        default=None,
        metavar="DIR",
        help=(
            "Also accept a job linked out of --jobs-root when the link lands on "
            "the same relative path under DIR. Any other link stays refused."
        ),
    )
    cli_runs.add_argument("--dataset", action="append", default=[])
    cli_runs.add_argument(
        "--run-id", action="append", default=[], metavar="DATASET=RUN_ID"
    )
    cli_runs.add_argument(
        "--publication-id",
        action="append",
        default=[],
        metavar="DATASET=UUID",
        help=(
            "Pin retained evidence to one canonical publication. Repeatable; "
            "cannot be combined with --dataset or --follow-up."
        ),
    )
    cli_runs.add_argument(
        "--existing-publication-evidence",
        action="store_true",
        help=(
            "Import exact completed evidence to --publication-id without "
            "re-admitting mutable Task source; requires --run-id. "
            "Default admission checks remain unchanged."
        ),
    )
    cli_runs.add_argument(
        "--evidence-policy",
        choices=("full", "numeric-grading-v1"),
        default=None,
        help=(
            "Public evidence policy (existing-publication evidence defaults to "
            "full; numeric-grading-v1 is an explicit legacy opt-in); "
            "complete originals remain privately retained."
        ),
    )
    cli_runs.add_argument("--as-user", default=DEFAULT_OWNER)
    cli_runs.add_argument("--report", type=Path, required=True)
    cli_runs.add_argument(
        "--follow-up",
        action="store_true",
        help=(
            "Select replay-verified publications that have no retained CLI-run "
            "projection yet. Cannot be combined with --dataset or --run-id."
        ),
    )
    cli_runs.add_argument(
        "--concurrency",
        type=int,
        default=1,
        help="Apply independent datasets concurrently (default: 1).",
    )
    cli_runs.add_argument(
        "--apply",
        action="store_true",
        help=(
            "Write the reviewed inventory. Without this flag the command is read-only."
        ),
    )

    cost_backfill = sub.add_parser(
        "cost-backfill",
        help="Recover explicit costs from retained local ATIF trajectories.",
    )
    cost_backfill.add_argument(
        "--agent",
        required=True,
        help="Exact agent name whose historical trials may be inspected.",
    )
    cost_backfill.add_argument(
        "--limit", type=int, default=None, help="Inspect at most this many trials."
    )
    cost_backfill.add_argument(
        "--dry-run", action="store_true", help="Report without changing rows."
    )
    cache_writes = sub.add_parser(
        "backfill-cache-write-tokens",
        help="Fill null cache-write counts from retained trial metrics.",
    )
    cache_writes.add_argument(
        "--batch-size",
        type=int,
        default=200,
        help="Rows in one transaction (default: 200).",
    )
    cache_writes.add_argument(
        "--sleep-seconds",
        type=float,
        default=0.5,
        help="Pause between batches (default: 0.5).",
    )
    cache_writes.add_argument(
        "--dry-run", action="store_true", help="Count rows without writing."
    )
    metrics_backfill = sub.add_parser(
        "trace-metrics-backfill",
        help="Save finished trials' trace metrics so Analyze never extracts on view.",
    )
    metrics_backfill.add_argument(
        "--limit", type=int, default=None, help="Save at most this many trials."
    )
    metrics_backfill.add_argument(
        "--concurrency", type=int, default=8, help="Trials saved at once."
    )
    metrics_backfill.add_argument(
        "--dry-run", action="store_true", help="Count trials without saving."
    )
    records_backfill = sub.add_parser(
        "trial-records-backfill",
        help="Copy finished trials' trajectories, logs and grading output into rows.",
    )
    records_backfill.add_argument(
        "--saved-group",
        type=UUID,
        action="append",
        default=None,
        help="Only this saved group's tasks; repeat for more. Omit for every trial.",
    )
    records_backfill.add_argument(
        "--limit", type=int, default=None, help="Copy at most this many trials."
    )
    records_backfill.add_argument(
        "--concurrency",
        type=int,
        default=COPY_CONCURRENCY,
        help="Trials copied at once.",
    )
    records_backfill.add_argument(
        "--dry-run", action="store_true", help="Count trials without copying."
    )
    display_backfill = sub.add_parser(
        "display-backfill",
        help="Enqueue a resumable page of prepared task or completed trial displays.",
    )
    display_backfill.add_argument("--kind", choices=("task", "trial"), required=True)
    display_backfill.add_argument("--after", type=UUID, default=None)
    display_backfill.add_argument("--limit", type=int, default=100)
    display_backfill.add_argument("--drain", action="store_true")
    display_backfill.add_argument("--dry-run", action="store_true")
    viewer_repair = sub.add_parser(
        "campaign-viewer-repair", help="Repair or audit campaign viewer projections."
    )
    viewer_repair.add_argument("--after", type=UUID, default=None)
    viewer_repair.add_argument("--dry-run", action="store_true")
    viewer_repair.add_argument("--audit", action="store_true")
    score_check = sub.add_parser(
        "score-projection-check",
        help="Compare stored outcomes and metric values with a fresh projection.",
    )
    score_check.add_argument(
        "--family",
        action="append",
        default=None,
        metavar="ORG/NAME",
        help="Check only this task family (repeatable); default every family.",
    )
    score_check.add_argument(
        "--requeue",
        action="store_true",
        help="Queue the families for re-projection instead of checking them.",
    )
    score_check.add_argument(
        "--reward-map",
        action="store_true",
        help="Take the families a reward map row covers and print their before/after.",
    )
    pricing_backfill = sub.add_parser(
        "pricing-backfill",
        help="Price stored tokens of uncosted trials as their Harbor adapter does.",
    )
    pricing_backfill.add_argument(
        "--agent",
        required=True,
        choices=sorted(AGGREGATE_PRICED_AGENTS),
        help="Agent whose uncosted trials are priced.",
    )
    pricing_backfill.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Change at most this many trials: summary repairs first, then pricing.",
    )
    pricing_backfill.add_argument(
        "--dry-run", action="store_true", help="Report without changing rows."
    )
    sub.add_parser(
        "analysis-findings-backfill",
        help="Project reports filed before findings became rows, oldest first.",
    )
    runtime_backfill = sub.add_parser(
        "task-runtime-backfill",
        help="Index runtime requirements and the [metadata] case key from stored "
        "task bundles.",
    )
    runtime_backfill.add_argument(
        "--limit", type=int, default=None, help="Inspect at most this many tasks."
    )
    runtime_backfill.add_argument(
        "--force",
        action="store_true",
        help="Re-inspect indexed tasks too (after the indexer learns a new source).",
    )
    runtime_backfill.add_argument(
        "--after",
        type=UUID,
        default=None,
        help="Resume after this task id (see 'next page' from a prior run).",
    )
    runtime_backfill.add_argument(
        "--dataset-id",
        type=UUID,
        default=None,
        help="Restrict the repair to one canonical dataset publication.",
    )
    runtime_backfill.add_argument(
        "--concurrency",
        type=int,
        default=8,
        help="Concurrent metadata reads (default: 8).",
    )

    public_scores = sub.add_parser(
        "public-scores",
        help="List, extract, or import public task and benchmark scores.",
    ).add_subparsers(dest="public_scores_command", required=True)
    public_scores.add_parser("sources", help="List the registered general sources.")
    public_extract = public_scores.add_parser(
        "extract", help="Extract versioned JSONL for one registered benchmark."
    )
    public_extract.add_argument("benchmark", help="Canonical benchmark from sources.")
    public_extract.add_argument("--input", type=Path, required=True)
    public_extract.add_argument("--output", type=Path, required=True)
    public_extract.add_argument("--report-json", type=Path)
    public_scores.add_parser(
        "benchmark-sources",
        help="List the registered general benchmark-level leaderboard sources.",
    )
    public_extract_benchmark = public_scores.add_parser(
        "extract-benchmark",
        help="Extract versioned benchmark-level JSONL for one registered benchmark.",
    )
    public_extract_benchmark.add_argument(
        "benchmark", help="Canonical benchmark from benchmark-sources."
    )
    public_extract_benchmark.add_argument("--input", type=Path, required=True)
    public_extract_benchmark.add_argument("--output", type=Path, required=True)
    public_extract_benchmark.add_argument("--report-json", type=Path)
    public_import = public_scores.add_parser(
        "import", help="Import versioned public score JSONL into Postgres snapshots."
    )
    public_import.add_argument("input", type=Path, help="Versioned JSONL to import.")
    import_mode = public_import.add_mutually_exclusive_group()
    import_mode.add_argument(
        "--apply", action="store_true", help="Write changes; defaults to dry-run."
    )
    import_mode.add_argument(
        "--dry-run", action="store_true", help="Validate and report without writing."
    )
    public_import.add_argument(
        "--report", type=Path, default=None, help="Optional JSON report output path."
    )

    zero_search = sub.add_parser(
        "zero-search-build", help="Write ranked search projections for Zero."
    )
    zero_search.add_argument(
        "--full", action="store_true", help="Rebuild every current publication."
    )

    search_metrics = sub.add_parser(
        "search-metrics",
        help="Roll up audience-separated task and benchmark search metrics.",
    ).add_subparsers(dest="search_metrics_command", required=True)
    search_metrics_rollup = search_metrics.add_parser(
        "rollup",
        help="Recompute task_search_metrics and benchmark_search_metrics.",
    )
    rollup_mode = search_metrics_rollup.add_mutually_exclusive_group()
    rollup_mode.add_argument(
        "--apply",
        action="store_true",
        help="Write metric updates and prunes; without it, report only.",
    )
    rollup_mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Compute and report changes without writing rows (default).",
    )
    search_metrics_rollup.add_argument(
        "--benchmark",
        default=None,
        help="Restrict the rollup to one current canonical publication name.",
    )

    metadata_import = sub.add_parser(
        "task-metadata-import",
        help="Import generated task metadata documents from a JSONL file.",
    )
    metadata_import.add_argument("--input", type=Path, required=True)
    metadata_import.add_argument(
        "--apply", action="store_true", help="Write; without it, check and report only."
    )
    metadata_import.add_argument("--report-json", type=Path, default=None)
    metadata_import.add_argument(
        "--concurrency",
        type=int,
        default=8,
        help="Concurrent bundle reads (default: 8).",
    )
    metadata_import.add_argument(
        "--generator",
        default=None,
        help="Generator JSON for records that carry none.",
    )

    task_search_mcps = sub.add_parser(
        "task-search-mcps-backfill",
        help="Backfill named MCPs from stored task metadata.",
    )
    task_search_mcps.add_argument(
        "--batch-size",
        type=int,
        required=True,
        help="Metadata documents per transaction.",
    )

    restore_layered = sub.add_parser(
        "restore-layered",
        help="Re-store legacy tarball task bundles as layer manifests.",
    )
    restore_layered.add_argument(
        "--archive-digest",
        action="append",
        default=[],
        help="Only this archive digest (repeatable); default scans every task.",
    )
    restore_layered.add_argument(
        "--dry-run", action="store_true", help="List tarballs without changing rows."
    )

    outcome_backfill = sub.add_parser(
        "attempt-outcome-backfill",
        help="Classify stored trials that predate the 166 attempt outcome.",
    )
    outcome_backfill.add_argument(
        "--include-score-reasons",
        action="store_true",
        help="Recover no-answer labels from retained attested verifier details.",
    )
    outcome_backfill.add_argument(
        "--include-graded-timeouts",
        action="store_true",
        help=(
            "Clear historical agent errors whose reward Harbor counts (an exhausted "
            "budget or a refusal) when persisted grading succeeded, score 0 a timeout "
            "whose verifier wrote no reward, and restore the grade of a split run "
            "failed on one."
        ),
    )
    outcome_backfill.add_argument(
        "--include-stored-failures",
        action="store_true",
        help=(
            "Also walk the replacements of trials an earlier pass already failed on "
            "the agent, failing each scored one as ingest would."
        ),
    )
    outcome_backfill.add_argument(
        "--include-grader-refusals",
        action="store_true",
        help=(
            "Fail stored attempts whose grader said, in its retained details, that "
            "its run did not score (a crashed check), though it wrote a reward."
        ),
    )
    outcome_backfill.add_argument(
        "--include-soft-refusals",
        action="store_true",
        help=(
            "Run only the soft-refusal pass: a trial Harbor typed a safety stop, on "
            "any harness, or whose retained agent output Harbor reads as one, on a "
            "harness that separates its errors from model text, scores 0 under its "
            "requested model."
        ),
    )
    outcome_backfill.add_argument("--limit", type=int, default=None)
    outcome_backfill.add_argument("--job-id", type=UUID, default=None)
    outcome_backfill.add_argument(
        "--dry-run", action="store_true", help="Report, change nothing."
    )
    outcome_backfill.add_argument(
        "--after",
        type=UUID,
        default=None,
        help="Resume after this trial id (see 'next page' from a prior run).",
    )

    evaluation_backfill = sub.add_parser(
        "evaluation-config-backfill",
        help="Project comparable settings from retained trial results.",
    )
    evaluation_backfill.add_argument(
        "--limit",
        type=int,
        default=500,
        help="Process at most this many trials; rerun with the printed cursor.",
    )
    evaluation_backfill.add_argument("--job-id", type=UUID, default=None)
    evaluation_backfill.add_argument(
        "--dry-run", action="store_true", help="Report, change nothing."
    )
    evaluation_backfill.add_argument(
        "--after",
        type=UUID,
        default=None,
        help="Resume after this trial id (see 'next page' from a prior run).",
    )

    details_backfill = sub.add_parser(
        "verifier-details-backfill",
        help="Store criteria for trials ingested before their grader format was read.",
    )
    details_backfill.add_argument("--limit", type=int, default=None)
    details_backfill.add_argument("--job-id", type=UUID, default=None)
    details_backfill.add_argument(
        "--dry-run", action="store_true", help="Report, change nothing."
    )
    details_backfill.add_argument(
        "--after",
        type=UUID,
        default=None,
        help="Resume after this trial id (see 'next page' from a prior run).",
    )

    effort_backfill = sub.add_parser(
        "backfill-reasoning-efforts",
        help=(
            "Store the level each default trial ran at: its session log's, else its"
            " regrade source's logged level, else its route's stated default."
        ),
    )
    effort_backfill.add_argument("--limit", type=int, default=None)
    effort_backfill.add_argument(
        "--concurrency", type=int, default=READ_CONCURRENCY, help="Trials read at once."
    )
    effort_backfill.add_argument(
        "--dry-run", action="store_true", help="Read and report, change nothing."
    )
    effort_backfill.add_argument(
        "--after",
        type=UUID,
        default=None,
        help="Resume after this trial id (see 'next page' from a prior run).",
    )

    docker_output_backfill = sub.add_parser(
        "docker-output-backfill",
        help="Ship a finished docker job's on-disk folder to the CAS bucket.",
    )
    docker_output_backfill.add_argument("--limit", type=int, default=None)
    docker_output_backfill.add_argument("--job-id", type=UUID, default=None)
    docker_output_backfill.add_argument(
        "--dry-run", action="store_true", help="Report, upload or remove nothing."
    )
    docker_output_backfill.add_argument(
        "--remove-shipped",
        action="store_true",
        help="Remove a job's folder once its shipped digest is verified, "
        "instead of uploading unshipped ones.",
    )

    storage_sync = sub.add_parser(
        "storage-sync",
        help="Copy every digest a local content store holds into the configured one.",
    )
    storage_sync.add_argument("--from-root", type=Path, required=True)
    storage_sync.add_argument(
        "--referenced-only",
        action="store_true",
        help="Only digests a row names (and their manifests' blobs).",
    )
    storage_sync.add_argument(
        "--dry-run", action="store_true", help="Report, copy nothing."
    )

    retag = sub.add_parser(
        "retag-deployment",
        help="Move every job row one stack owns to another (cutover; stop both first).",
    )
    retag.add_argument("--from", dest="source", required=True)
    retag.add_argument("--to", dest="target", required=True)
    retag.add_argument(
        "--dry-run", action="store_true", help="Count the rows, change nothing."
    )

    content_store_sweep = sub.add_parser(
        "content-store-sweep",
        help="Reclaim purged run and deleted analysis trees. Dry run by default.",
    )
    content_store_sweep.add_argument(
        "--delete",
        action="store_true",
        help=(
            "Remove exactly the objects this pass can prove were a purged "
            "run's or deleted analysis's own, unshared tree. "
            "Requires --writers-stopped. "
            "Everything else this command finds "
            "unreferenced is reported, never removed by --delete."
        ),
    )
    content_store_sweep.add_argument(
        "--writers-stopped",
        action="store_true",
        help=(
            "Confirm all writers to every configured CAS store are stopped across "
            "all deployments: API uploads/imports, workers and external plugin "
            "executions. Keep them stopped until this command finishes. "
            "This is an operator assertion, not a lock; "
            "an idle job count is insufficient."
        ),
    )
    content_store_sweep.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Scan at most this many stored objects (default: no bound).",
    )

    # Deliberately not `parents=[common]`. Curation writes an envelope to disk
    # and touches neither Postgres nor object storage, so `--dry-run`,
    # `--commit-every` and `--as-user` would all be options that do nothing.
    curate = sub.add_parser(
        "dataset-curate",
        help="Turn a strict Harbor dataset tree into a V1 canonical envelope.",
    )
    curate.add_argument("path", type=Path, help="Root of the strict Harbor tree.")
    curate.add_argument(
        "--out", type=Path, required=True, help="Directory to write the envelope into."
    )
    curate.add_argument(
        "--expect-manifest-digest",
        default=None,
        help=(
            "Fail with exit 5 unless the manifest comes out at this digest. The "
            "envelope is still written: the useful question after a mismatch is "
            "what changed, and that needs both documents."
        ),
    )
    curate.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Curate only the first N members, in dataset.toml order.",
    )
    curate.add_argument(
        "--metrics-json",
        type=Path,
        default=None,
        help="Write the run's numbers here as JSON, for a script to read back.",
    )

    # Deliberately not `parents=[common]`: that parser requires a `path`
    # positional and carries `--limit`, `--dry-run`, and `--commit-every`,
    # none of which a query has any use for. Accepting them would advertise
    # options that silently do nothing.
    attempts = sub.add_parser(
        "dataset-attempts",
        help="Read the durable import attempts recorded for one manifest digest.",
    )
    attempts.add_argument(
        "manifest_digest",
        help="The sha256:<hex> digest of the canonical manifest to look up.",
    )
    # The one flag from `common` this parser does want. Reading the durable
    # receipts is an operator action over the same rows `dataset` writes, and
    # `dataset` answers "is this an admin?" before it opens anything -- so this
    # takes the same argument and asks the same question.
    attempts.add_argument(
        "--as-user",
        default=DEFAULT_OWNER,
        help=f"user_id to authorize the read as (default: {DEFAULT_OWNER}).",
    )

    pipeline_sync = sub.add_parser(
        "dataset-pipeline-sync",
        help="Replace the pipeline registry from the local catalog bytes.",
    )
    pipeline_sync.add_argument("--catalog", type=Path, default=None)
    pipeline_sync.add_argument("--as-user", default=DEFAULT_OWNER)

    sub.add_parser(
        "dataset-pipeline-list",
        help="List active logical dataset pipeline definitions.",
    ).add_argument("--as-user", default=DEFAULT_OWNER)

    pipeline_start = sub.add_parser(
        "dataset-pipeline-start",
        help="Start one registered dataset publication workflow.",
    )
    pipeline_start.add_argument("definition_id", type=UUID)
    pipeline_start.add_argument("--as-user", default=DEFAULT_OWNER)

    pipeline_status = sub.add_parser(
        "dataset-pipeline-status", help="Show durable upload progress and retry time."
    )
    pipeline_status.add_argument("run_id", type=UUID)
    pipeline_status.add_argument("--as-user", default=DEFAULT_OWNER)
    pipeline_resume = sub.add_parser(
        "dataset-pipeline-resume",
        help="Resume a deferred upload or join its successor.",
    )
    pipeline_resume.add_argument("run_id", type=UUID)
    pipeline_resume.add_argument("--as-user", default=DEFAULT_OWNER)

    license_refresh = sub.add_parser(
        "dataset-license-refresh",
        help=(
            "Report each published dataset's licence against its bundle README; "
            "with --apply, write the licence columns. Never runs the pipeline."
        ),
    )
    license_refresh.add_argument(
        "--dataset",
        action="append",
        default=[],
        metavar="NAME",
        help="Publication name, e.g. terminal-bench-4/terminal-bench-4. Repeatable.",
    )
    license_refresh.add_argument(
        "--apply",
        action="store_true",
        help="Write the rows reported as update. Without it nothing is written.",
    )
    license_refresh.add_argument("--catalog", type=Path, default=None)
    license_refresh.add_argument("--as-user", default=DEFAULT_OWNER)

    mcp_sync = sub.add_parser(
        "mcp-catalog-sync",
        help=(
            "Store each MCP catalogue server whose source or index metadata changed; "
            "refuses a server the credential scan flags and names it."
        ),
    )
    mcp_sync.add_argument(
        "--root",
        type=Path,
        default=None,
        help="Folder holding index.tsv; defaults to GE_API_MCP_CATALOG_INDEX_ROOT.",
    )

    sub.add_parser(
        "mcp-catalog-start",
        help="Start the MCP catalogue sync workflow on the dataset worker.",
    )

    images = sub.add_parser(
        "dataset-images",
        help="Plan or publish a dataset's task images to the Batch registry (312).",
    )
    images.add_argument("action", choices=["plan", "publish", "verify"])
    images.add_argument(
        "dataset",
        nargs="?",
        help="task org, e.g. ace-food, or a catalog name (org/name) for the stored "
        "tasks of its current publication",
    )
    images.add_argument("--all", action="store_true", help="every org with tasks")
    images.add_argument("--force", action="store_true", help="re-push mapped images")
    images.add_argument(
        "--wait",
        action="store_true",
        help="publish: block for the workflow, then verify; non-zero if incomplete",
    )

    taxonomy = sub.add_parser(
        "dataset-taxonomy-backfill",
        help="Audit or backfill benchmark task domain/category from the local catalog.",
    )
    taxonomy.add_argument("--catalog", type=Path, default=None)
    taxonomy.add_argument("--report-json", type=Path, required=True)
    taxonomy.add_argument("--apply", action="store_true")
    taxonomy.add_argument("--as-user", default=DEFAULT_OWNER)

    fork_taxonomy = sub.add_parser(
        "fork-taxonomy-backfill",
        help="Give unlabelled forks their parents' labels; reports unless --apply.",
    )
    fork_taxonomy.add_argument("--apply", action="store_true")
    fork_taxonomy.add_argument("--as-user", default=DEFAULT_OWNER)

    controlled_taxonomy = sub.add_parser(
        "controlled-taxonomy-backfill",
        help="Classify published benchmark tasks into the controlled taxonomy.",
    )
    controlled_taxonomy.add_argument("--report-json", type=Path, required=True)
    controlled_taxonomy.add_argument("--apply", action="store_true")
    controlled_taxonomy.add_argument(
        "--budget-mode", choices=("provider", "application"), default="provider"
    )
    controlled_taxonomy.add_argument("--budget-ledger", type=Path)
    controlled_taxonomy.add_argument("--total-cost-usd", type=_positive_decimal)
    controlled_taxonomy.add_argument("--reconcile-request")
    controlled_taxonomy.add_argument(
        "--reconciled-cost-usd", type=_non_negative_decimal
    )
    controlled_taxonomy.add_argument("--reconciliation-evidence")
    controlled_taxonomy.add_argument(
        "--limit", "--max-tasks", dest="max_tasks", type=int, required=True
    )
    controlled_taxonomy.add_argument("--batch-size", type=int, default=100)
    controlled_taxonomy.add_argument(
        "--max-cost-usd", type=_positive_decimal, required=True
    )
    controlled_taxonomy.add_argument("--concurrency", type=int, default=4)
    controlled_taxonomy.add_argument("--seed", type=int, default=0)
    controlled_taxonomy.add_argument(
        "--task-id", type=UUID, action="append", default=[]
    )
    controlled_scope = controlled_taxonomy.add_mutually_exclusive_group()
    controlled_scope.add_argument("--current-only", action="store_true")
    controlled_scope.add_argument("--historical-only", action="store_true")
    controlled_taxonomy.add_argument("--commit-sha")
    controlled_taxonomy.add_argument(
        "--acknowledge-accounting-block",
        type=int,
        metavar="BATCH",
        help=(
            "Acknowledge a blocked batch by number after reconciling its incomplete "
            "cost. Only that batch's tasks may then be retried."
        ),
    )
    controlled_taxonomy.add_argument(
        "--acknowledge-provider-reset",
        action="store_true",
        help="Acknowledge that this report's provider limit-reset policy changed.",
    )
    controlled_taxonomy.add_argument(
        "--retry-unresolved",
        action="store_true",
        help="Retry unresolved worklist tasks only after attempting every fresh task.",
    )
    controlled_taxonomy.add_argument("--as-user", default=DEFAULT_OWNER)

    controlled_status = sub.add_parser(
        "controlled-taxonomy-status",
        help="Report controlled taxonomy coverage and latest-attempt status.",
    )
    controlled_status.add_argument("--require-complete", action="store_true")
    controlled_status.add_argument("--as-user", default=DEFAULT_OWNER)

    alias = sub.add_parser(
        "dataset-taxonomy-alias-set",
        help="Confirm one domain/category alias to an existing canonical term.",
    )
    alias.add_argument("kind", choices=("domain", "category"))
    alias.add_argument("alias")
    alias.add_argument("canonical_label")
    alias.add_argument("--as-user", default=DEFAULT_OWNER)

    # The operator's half of ticket 010. `POST /tasks/{id}/gate` is the same
    # call for a contributor; this one exists because gating the corpus is an
    # operator action over rows this binary already writes, and asking an
    # operator to hold a session cookie to re-gate 480 imported tasks would be
    # theatre.
    gate = sub.add_parser(
        "gate",
        help="Queue a server-side validity gate run for one task (SPEC 3.4).",
        description=(
            "Enqueue one `validity_gate` job: `harbor run` with agents nop and "
            "oracle against the task's bundle, n=1 each. The worker claims it "
            "and writes nop_reward, oracle_reward, and the exception counts "
            "back to validity_gate_results. This command only queues -- a "
            "worker has to be running for anything to happen."
        ),
    )
    gate.add_argument(
        "task_id",
        nargs="?",
        help="tasks.task_id to gate. Omit with --all to gate the whole corpus.",
    )
    gate.add_argument(
        "--all",
        action="store_true",
        help=(
            "Queue the nop rung for every task that has never been checked. "
            "The bounded batch stops after the free rung by default. Pass "
            "--include-oracle with an explicit per-task estimate and invocation "
            "cap to authorize paid oracle chaining."
        ),
    )
    gate.add_argument(
        "--limit",
        type=int,
        help="Required with --all; queue at most this positive bounded chunk.",
    )
    gate.add_argument("--org", help="With --all, restrict to one exact task org.")
    gate.add_argument(
        "--original-only",
        action="store_true",
        help="With --all, exclude forks (forked_from_digest must be NULL).",
    )
    gate.add_argument(
        "--include-oracle",
        action="store_true",
        help="Authorize a clean nop rung to enqueue the paid oracle rung.",
    )
    gate.add_argument(
        "--max-oracle-usd",
        type=float,
        help="Required with --include-oracle: worst-case cap for this invocation.",
    )
    gate.add_argument(
        "--estimated-usd",
        type=float,
        default=0.25,
        help=(
            "Per-task pre-flight estimate (default: 0.25). With a nop-only "
            "request the stored estimate is zero; with --include-oracle it "
            "must be positive and is multiplied by the candidate count."
        ),
    )
    # The same flag `job-submit` carries, and for a sharper reason: the oracle
    # rung calls a judge, so a gate without a credential is a gate that cannot
    # complete on any task with a rubric. `enqueue_gate_run` auto-selects when
    # the submitter has exactly one stored credential and raises
    # `CredentialSelectionAmbiguous` when they have more -- which is the
    # ordinary case for anyone running R24's OAuth path, since an Anthropic
    # subscription for the agent and a Codex one for the judge is two. Without
    # this flag that user could not gate anything (found running 015 against
    # the vault).
    gate.add_argument(
        "--judge-credential-id",
        default=None,
        help=(
            "Credential the verifier's judge authenticates with. Never "
            "auto-selected: the rubric picks the judge model and we do not "
            "parse rubrics, so guessing would bill a subscription the "
            "submitter never pointed at this run."
        ),
    )
    gate.add_argument(
        "--env",
        action="append",
        default=None,
        metavar="NAME=VALUE",
        help=JOB_ENV_SELECTOR_HELP,
    )
    gate.add_argument(
        "--credential-id",
        default=None,
        help=(
            "Run on this stored credential (SPEC 5.3c). Omit to let the server "
            "pick the submitter's unambiguous one; required once they have "
            "more than one that could run the job."
        ),
    )
    gate.add_argument(
        "--as-user",
        default=DEFAULT_OWNER,
        help=f"user_id the run is metered against (default: {DEFAULT_OWNER}).",
    )

    # Named `job-submit`, not `job`, because `job` already means the opposite
    # direction: read a finished Harbor job directory someone else ran. Two
    # verbs, two directions, and the hyphenated name is what stops "run
    # `ge-ingest job`" being ambiguous in a runbook (ticket 014, harvest Q2).
    submit = sub.add_parser(
        "job-submit",
        help="Queue a Harbor run against one stored task (SPEC 8.7 item 1).",
        description=(
            "Enqueue one `harbor_run` job for a task already in the index. The "
            "worker claims it, materialises the bundle from the store, runs "
            "`harbor run`, and ingests the trials. This command only queues -- "
            "a worker has to be running for anything to happen."
        ),
    )
    submit.add_argument("task_id", help="tasks.task_id to run.")
    submit.add_argument(
        "--agent",
        action="append",
        dest="agents",
        default=None,
        help=(
            "Harbor agent name; repeat for fan-out, which Harbor does natively "
            "(default: nop, which is free -- a do-nothing agent writes no "
            "answer file, so a well-authored tests/test.sh never calls a judge)."
        ),
    )
    submit.add_argument(
        "--model",
        action="append",
        dest="models",
        default=None,
        help="Harbor model name; repeat for legacy Cartesian fan-out.",
    )
    submit.add_argument(
        "--target",
        action="append",
        dest="targets",
        default=None,
        metavar="HARNESS=PROVIDER_MODEL_ID",
        help=(
            "Exact ordered OpenRouter target; repeat for a non-Cartesian matrix. "
            "Cannot be combined with --agent or --model."
        ),
    )
    submit.add_argument(
        "--reasoning-effort",
        default=None,
        help=(
            "Level to run at, one launch target per job. Required by a CLI that "
            "lists its own levels and by a model listed with tiers."
        ),
    )
    submit.add_argument(
        "--n-attempts",
        type=int,
        default=1,
        help=(
            "Harbor's own repeat count, passed through untouched (default: 1). "
            "Attempts, retries and pass@k are Harbor's; we do not resample."
        ),
    )
    submit.add_argument(
        "--estimated-usd",
        type=float,
        default=None,
        help=(
            "Optional higher pre-flight estimate. The service always applies "
            "its tokens-by-rate floor, so zero cannot bypass the spend ceiling."
        ),
    )
    submit.add_argument(
        "--judge-credential-id",
        default=None,
        help=(
            "Credential the verifier's judge authenticates with. Never "
            "auto-selected: the rubric picks the judge model and we do not "
            "parse rubrics, so guessing would bill a subscription the "
            "submitter never pointed at this run."
        ),
    )
    submit.add_argument(
        "--env",
        action="append",
        default=None,
        metavar="NAME=VALUE",
        help=JOB_ENV_SELECTOR_HELP,
    )
    submit.add_argument(
        "--credential-id",
        default=None,
        help=(
            "Run on this stored credential (SPEC 5.3c). Omit to let the server "
            "pick the submitter's unambiguous one. Without one, the run is "
            "unattributed unless a platform provider is configured."
        ),
    )
    submit.add_argument(
        "--as-user",
        default=DEFAULT_OWNER,
        help=f"user_id the run is metered against (default: {DEFAULT_OWNER}).",
    )
    submit.add_argument(
        "--sandbox",
        choices=lane_providers(),
        default="docker",
        help=(
            "Execution lane (ticket 121): "
            + "; ".join(
                f"`{lane.provider}` {lane.description}" for lane in EXECUTION_LANES
            )
            + ". gcpbatch takes --project and --region naming this worker's estate."
        ),
    )
    submit.add_argument("--project", default=None, help="GCP project (gcpbatch).")
    submit.add_argument("--region", default=None, help="GCP region (gcpbatch).")
    submit.add_argument(
        "--machine-type", default=None, help="Batch VM machine type (gcpbatch)."
    )
    submit.add_argument(
        "--skill-overlay",
        default=None,
        type=UUID,
        help="Inject this uploaded skill overlay in place of the image's skills.",
    )

    gcpbatch = sub.add_parser(
        "gcpbatch",
        help="Operate the GCP Batch execution lane (ticket 121).",
    )
    gcpbatch_sub = gcpbatch.add_subparsers(dest="gcpbatch_command", required=True)
    gcpbatch_sub.add_parser(
        "reconcile",
        help=(
            "Provider-first sweep: cancel live Batch jobs no queued/running GE "
            "job explains, delete terminal ones past retention, and delete "
            "orphaned per-job secrets."
        ),
    )

    # Fork is here rather than in `ge` (the contributor's CLI) for the same
    # reason `gate` is: it operates on rows already in the index, by task_id,
    # and the first caller is an operator taking a copy of a corpus task to run
    # against (ticket 015).
    fork = sub.add_parser(
        "fork",
        help="Fork one indexed task into a new private task (SPEC 8.4g).",
        description=(
            "Materialise the parent's bundle from the store, rewrite `[task] "
            "name`, and index the result as a fork: `forked_from_digest` set "
            "to the parent's content digest, visibility forced to `private` by "
            "the database, and the parent's provenance carried over. Stored "
            "layered, so every unchanged file resolves to a blob the store "
            "already holds."
        ),
    )
    fork.add_argument("task_id", help="tasks.task_id to fork.")
    fork.add_argument(
        "--name",
        required=True,
        help="Name for the fork, without the org (e.g. cw134-aditi-01-fork).",
    )
    fork.add_argument(
        "--org",
        default=None,
        help="Org for the fork. Defaults to the parent's.",
    )
    fork.add_argument(
        "--as-user",
        default=DEFAULT_OWNER,
        help=f"user_id that owns the fork (default: {DEFAULT_OWNER}).",
    )

    # `credentials` is a group for the same reason `image` is: 101 ships
    # `import` and 102 will want `list`, and two sibling top-level verbs would
    # have to be renamed the moment the second arrived.
    credentials = sub.add_parser(
        "credentials",
        help="The per-user credential vault (SPEC 5.3c, 8.4j).",
    )
    credentials_sub = credentials.add_subparsers(
        dest="credentials_command", required=True
    )
    cred_import = credentials_sub.add_parser(
        "import",
        help="Import credentials already on this machine into the vault.",
        description=(
            "One-time migration, not a runtime fallback. Reads Claude Code's "
            "OAuth bundle (login keychain, or ~/.claude/.credentials.json), the "
            "platform's own Codex login in ~/.codex-platform/auth.json, and an API "
            "key from ~/.codex/auth.json, and registers them against a user. "
            "Idempotent by fingerprint, so running it twice reports already-present "
            "rather than duplicating. After this, the vault is the only path a "
            "run reads a credential through."
        ),
    )
    # Defaults to `GE_SECRETS__DEFAULT_USER_ID`, not to `DEFAULT_OWNER`. The
    # other commands import *platform* data and are owned by the platform
    # account; a credential belongs to the person whose subscription it is, and
    # pre-auth that person is the same principal the dev-header provider
    # returns for an unheadered request. One setting, so the CLI import and the
    # web settings page cannot address different people.
    cred_import.add_argument(
        "--as-user",
        default=None,
        help=(
            "user_id that owns the credentials (default: GE_SECRETS__DEFAULT_USER_ID)."
        ),
    )
    cred_import.add_argument(
        "--include-env",
        action="store_true",
        help=(
            "Also import ANTHROPIC_API_KEY / OPENAI_API_KEY / GOOGLE_API_KEY / "
            "GEMINI_API_KEY from this shell. Off by default: what an operator "
            "has exported is not obviously theirs to register."
        ),
    )
    cred_import.add_argument(
        "--dry-run",
        action="store_true",
        help="Report what would be imported without writing anything.",
    )
    cred_gc = credentials_sub.add_parser(
        "gc",
        help="Delete secret material no credential row references.",
        description=(
            "Sweeps orphaned plaintext out of the secret store. Material is "
            "written before its row commits, so a failure in between leaves a "
            "file nothing points at and nothing can otherwise delete. "
            "Idempotent and safe to run any time; --dry-run reports first."
        ),
    )
    cred_gc.add_argument(
        "--dry-run",
        action="store_true",
        help="Report what would be deleted without deleting it.",
    )
    cred_gc.add_argument(
        "--limit",
        type=_non_negative_int,
        default=None,
        help="Delete at most this many per run.",
    )

    cred_migrate = credentials_sub.add_parser(
        "migrate-store",
        help="Copy every secret to another vault backend, then move the references.",
        description=(
            "Stop the API and worker first. Every secret is copied under the same "
            "hex and read back before any reference changes; the source is left "
            "as the rollback. Both backends must be configured (GE_SECRETS__*)."
        ),
    )
    backends = [backend.value for backend in SecretsBackend]
    cred_migrate.add_argument("--from", dest="source", choices=backends, required=True)
    cred_migrate.add_argument("--to", dest="target", choices=backends, required=True)
    cred_migrate.add_argument(
        "--dry-run", action="store_true", help="Count the material, change nothing."
    )

    cred_list = credentials_sub.add_parser(
        "list", help="List a user's stored credentials (metadata only)."
    )
    cred_list.add_argument(
        "--as-user",
        default=None,
        help=(
            "user_id whose credentials to list (default: GE_SECRETS__DEFAULT_USER_ID)."
        ),
    )

    # `users` is how an operator promotes a friend to admin after their first
    # WorkOS login (ticket 402) -- provisioning itself is automatic, but
    # nobody starts as admin.
    users = sub.add_parser(
        "users", help="Roles and durable API keys for provisioned users (SPEC 402)."
    )
    users_sub = users.add_subparsers(dest="users_command", required=True)
    set_role = users_sub.add_parser("set-role", help="Change an existing user's role.")
    set_role.add_argument("user_id")
    set_role.add_argument("role", choices=[role.value for role in Role])

    api_key = users_sub.add_parser("api-key", help="Issue or revoke API keys.")
    api_key_sub = api_key.add_subparsers(dest="api_key_command", required=True)
    key_issue = api_key_sub.add_parser(
        "issue",
        help="Issue a new key and print it -- the only time the plaintext is shown.",
    )
    key_issue.add_argument("user_id")
    key_issue.add_argument("--expires-in-days", type=_expires_in_days, default=None)
    key_issue.add_argument("--label", default=None)
    key_revoke = api_key_sub.add_parser("revoke", help="Revoke a key by its prefix.")
    key_revoke.add_argument("prefix")

    # `image` is a group rather than a flat verb because ticket 018 adds
    # `image compose` beside `image check`, and two sibling top-level verbs
    # would have had to be renamed the moment the second arrived.
    image = sub.add_parser(
        "image", help="Environment base images: certify against the five-verb contract."
    )
    image_sub = image.add_subparsers(dest="image_command", required=True)
    check = image_sub.add_parser(
        "check",
        help="Certify one image against the five-verb contract (SPEC 5.3f, D16).",
        description=(
            "Exercise each of `entrypoint`, `stage`, `mcp`, `collect`, and "
            "optional `import` inside the image and report one line per verb. "
            "Exits 0 only when every mandatory verb passes."
        ),
    )
    check.add_argument("reference", help="e.g. apex-agents-env:0.2.0")
    check.add_argument(
        "--state-root",
        action="append",
        default=[],
        metavar="PATH",
        help=(
            "A directory `stage` populates and `collect` snapshots, e.g. "
            "/filesystem. Read from the image's own manifest when it has one; "
            "pass these for an image that does not, or `stage`'s release half "
            "and the MCP probes cannot be exercised. Repeatable."
        ),
    )
    check.add_argument(
        "--mcp-server",
        action="append",
        default=[],
        metavar="NAME",
        help=(
            "Probe this server with a real MCP initialize handshake. Defaults "
            "to whatever the image advertises. Repeatable."
        ),
    )
    check.add_argument(
        "--skip-mcp",
        action="store_true",
        help=(
            "Do not start any MCP server. A fast loop for 'did I break a verb', "
            "never a certification: the run reports `mcp: skipped` and exits "
            "non-zero."
        ),
    )
    check.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=(
            "Seconds for the whole in-container probe (default: "
            f"{DEFAULT_TIMEOUT_SECONDS:.0f})."
        ),
    )
    check.add_argument(
        "--mcp-timeout",
        type=float,
        default=DEFAULT_MCP_TIMEOUT_SECONDS,
        help=(
            "Seconds to wait for one server's initialize reply (default: "
            f"{DEFAULT_MCP_TIMEOUT_SECONDS:.0f})."
        ),
    )
    check.add_argument(
        "--origin",
        choices=[member.value for member in ImageOrigin],
        default=None,
        help=(
            "Where this image came from (SPEC 5.3e): `imported` if it came to "
            "us built and we cannot rebuild it, `platform` if we build it from "
            "`images/`, `composed` if it was built from an MCP selection. "
            "Required only when the image is not yet in the index, because "
            "that is when recording the check would create its row -- a "
            "capability check does not get to guess lineage. Checking an "
            "image already indexed needs no flag, and passing one that "
            "disagrees with the recorded origin is an error."
        ),
    )
    check.add_argument(
        "--no-record",
        action="store_true",
        help="Print the report without writing it to environment_images.",
    )
    check.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit the report as JSON instead of the per-verb lines.",
    )

    compose = image_sub.add_parser(
        "compose",
        help="Build a composed agent image from an MCP selection (SPEC 8.4c, 018).",
        description=(
            "Resolve a build spec, build the image if it is not already "
            "cached, certify it against the five-verb contract, and record it "
            "with image_origin = composed. The build-spec digest is the cache "
            "key: the same selection resolves to the same tag, and the second "
            "run never invokes `docker build`."
        ),
    )
    compose.add_argument(
        "--spec",
        type=Path,
        required=True,
        help=(
            "TOML build spec: `base`, optional `system_packages`, and [[mcp]] entries."
        ),
    )
    compose.add_argument(
        "--rebuild",
        action="store_true",
        help=(
            "Build even when the tag already exists. For proving a build is "
            "reproducible, never for routine use -- the cache hit is the point."
        ),
    )
    compose.add_argument(
        "--no-certify",
        action="store_true",
        help=(
            "Build without running the five-verb contract check. Leaves the "
            "spec `pending`, which is never usable: an uncertified composed "
            "image is exactly the thing 012 exists to refuse."
        ),
    )
    compose.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_BUILD_TIMEOUT_SECONDS,
        help=(
            "Seconds for `docker build` "
            f"(default: {DEFAULT_BUILD_TIMEOUT_SECONDS:.0f})."
        ),
    )
    compose.add_argument(
        "--mcp-timeout",
        type=float,
        default=DEFAULT_MCP_TIMEOUT_SECONDS,
        help=(
            "Seconds to wait for one server's initialize reply during "
            f"certification (default: {DEFAULT_MCP_TIMEOUT_SECONDS:.0f})."
        ),
    )
    compose.add_argument(
        "--as-user",
        default=None,
        help=(
            "user_id to record as the spec's author. `composed` is the only "
            "origin with a contributor behind it (R32), so this is the field a "
            "visibility rule will read. Omit for a platform-side composition."
        ),
    )
    compose.add_argument(
        "--no-record",
        action="store_true",
        help="Print the result without writing image_build_specs.",
    )
    compose.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit the result as JSON instead of the report lines.",
    )
    return parser


async def _ensure_user(session: AsyncSession, user_id: str) -> Principal:
    """Make sure the owning user row exists, since `contributor_id` is an FK.

    Created rather than demanded because there is no auth yet (D2) and a fresh
    development database has no users at all -- failing a hours-long import on a
    missing fixture row would be a poor trade.
    """
    existing = await session.scalar(sa.select(User).where(User.user_id == user_id))
    # No name is made from the id: a page reads an account without one as "Unnamed".
    if existing is None:
        from ge_api.services.account_profile import ensure_account_profile

        session.add(User(user_id=user_id, role=Role.ADMIN))
        await session.flush()
        await ensure_account_profile(session, user_id)
        return Principal(user_id=user_id, role=Role.ADMIN)
    # An old "<id> (import)" name is read as stored: nobody has used the CLI, and no
    # production account carries one, so no backfill is needed.
    return Principal(
        user_id=user_id, role=existing.role, display_name=existing.display_name
    )


async def _run_dataset(args: argparse.Namespace) -> int:
    if args.expected_digest is not None:
        # The canonical path shares nothing with the legacy one below but this
        # function: no `--limit`, no `--commit-every`, no digest-drift override,
        # no image resolution, no converter. A manifest that fails verification
        # has no supported route into the index, and the drift flag exists for a
        # path that reads no manifest at all -- offering it here would be
        # advising an operator to launder a failed check.
        identity: IdentityProvider = DevHeaderIdentity()
        authenticated = await identity.principal_for(args.as_user)
        if authenticated is None or authenticated.role is not Role.ADMIN:
            print(
                "canonical manifest import requires an admin identity", file=sys.stderr
            )
            return 2
        recorder: PostgresDatasetPublisher | None = None
        if args.dry_run:
            # Nothing to connect to and nothing to write: a dry run that opened
            # a pool or a bucket would make "verifies without writing" a claim
            # about intent rather than about reach.
            principal = authenticated
            publisher: DatasetPublisher = RejectingDatasetPublisher()
        else:
            if args.taxonomy_report is None:
                print(
                    "writing a canonical dataset requires --taxonomy-report",
                    file=sys.stderr,
                )
                return 2
            try:
                taxonomy_bytes = args.taxonomy_report.read_bytes()
                parsed_taxonomy = taxonomy_report_from_document(
                    json.loads(taxonomy_bytes)
                )
                if taxonomy_bytes != parsed_taxonomy.report_bytes:
                    raise ValueError
                taxonomy_report = parsed_taxonomy.document
            except (
                OSError,
                UnicodeDecodeError,
                json.JSONDecodeError,
                TaxonomyReportInvalid,
                ValueError,
            ):
                print("taxonomy report is invalid or noncanonical", file=sys.stderr)
                return 2
            storage = build_object_storage(get_settings())
            async with session_scope() as session:
                principal = await _ensure_user(session, args.as_user)
            # The header identity said admin; the database is what the
            # publication is attributed to, and a stored role that disagrees
            # with the header is the one that decides.
            if not principal.is_admin:
                print(
                    "canonical manifest import requires an admin identity",
                    file=sys.stderr,
                )
                return 2
            # `session_scope` rather than the session above: the publisher's
            # locks are `pg_advisory_xact_lock`, which only mean anything if it
            # owns the transaction they are scoped to.
            recorder = PostgresDatasetPublisher(
                principal=principal,
                storage=storage,
                session_scope=session_scope,
                taxonomy_report=taxonomy_report,
                taxonomy_report_digest=parsed_taxonomy.digest,
            )
            publisher = recorder
        importer = HarborDatasetImporter(
            principal=principal,
            reader=LocalManifestReader(),
            publisher=publisher,
            limits=ImportLimits.from_settings(get_api_settings()),
        )
        canonical_report = await importer.import_harbor_dataset(
            ManifestLocation(root=args.path),
            args.expected_digest,
            dry_run=args.dry_run,
        )
        # A refusal the importer decided on its own -- a digest mismatch,
        # an unsupported format version, a manifest that fails schema
        # validation. Terminal all the same, and the ones an operator is
        # most likely to hit, so they get the same durable receipt a
        # publication refusal gets (116-C5). Recorded here rather than in
        # M1 because M1 is the code a dry run runs and must stay
        # session-free; this branch is the only place that knows the run
        # was a write. Nothing is recorded for a report that reached
        # `publish`, which has already written its own row, and nothing at
        # all for an exception -- an import that raised is a retry, not an
        # outcome.
        #
        # And nothing for a refusal decided *before* the manifest could be
        # hashed -- a path that does not open, a manifest over the size
        # limit, the job timeout firing during either. Those carry no
        # manifest digest, so there is no manifest identity to file a
        # receipt under, which is exactly what the column's NOT NULL and
        # its `sha256:<64 hex>` CHECK say. `record_terminal` is
        # deliberately fail-closed, so handing it one of these raises
        # instead of refusing, and the commonest operator mistake there is
        # -- a wrong path -- would reach the terminal as an unhandled
        # `IntegrityError` rather than as `refused`. The three importer
        # refusals above are all decided after the hash and keep their
        # receipts unchanged.
        if (
            recorder is not None
            and not recorder.publish_reached
            and _MANIFEST_DIGEST_RE.match(canonical_report.manifest_digest)
        ):
            await recorder.record_terminal(canonical_report)
        print(
            f"{canonical_report.status} {canonical_report.manifest_digest} "
            f"apps={canonical_report.app_total} "
            f"private={canonical_report.private_app_total}"
        )
        for diagnostic in canonical_report.diagnostics:
            print(diagnostic.code, diagnostic.record_identity)
        return (
            0
            if canonical_report.status in {"accepted", "duplicate", "dry_run_valid"}
            else 2
        )
    storage = build_object_storage(get_settings())
    async with session_scope() as session:
        principal = await _ensure_user(session, args.as_user)
        try:
            report = await ingest_dataset(
                session,
                storage,
                principal,
                args.path,
                limit=args.limit,
                dry_run=args.dry_run,
                provenance=TaskProvenance(args.provenance),
                # Batch commits, so an interrupted import resumes from where it
                # stopped instead of re-packing everything it had already done.
                commit_every=None if args.dry_run else args.commit_every,
                record_images=not args.no_images,
                allow_digest_drift=args.allow_digest_drift,
                verify_all=args.verify_all,
                sample_seed=args.sample_seed,
                layered=not args.no_layers,
                extra_images=args.extra_image,
            )
        except DigestMismatchError as exc:
            # Not a stack trace: the message *is* the finding, and it is the
            # one thing about this run anybody needs to read.
            print(f"\nSTOPPED -- digest verification failed\n\n{exc}", file=sys.stderr)
            if not args.commit_every:
                await session.rollback()  # one transaction: a stopped run saves nothing
            return 2
        if not args.commit_every and report.repaired_task_ids:
            # One transaction, committed by this block: revalidate once it is durable.
            await session.commit()
            await revalidate_returns(session, report.repaired_task_ids)
    _print_dataset_report(report)
    return 1 if report.failed else 0


#: Exit codes for `dataset-curate`, which an operator's script reads to decide
#: what to do next. 3 is gone with the curation file: there is no longer a
#: class of refusal a human closes by editing a declaration, because there is
#: no declaration -- every refusal is now about the tree on disk. 5 is the
#: frozen-sample check.
_CURATE_OK = 0
_CURATE_REFUSED = 4
_CURATE_DIGEST_MISMATCH = 5


def _run_dataset_curate(args: argparse.Namespace) -> int:
    """Curate a strict Harbor tree into an envelope and print what it cost.

    Prints one `key=value` line per number, for publication acceptance to compare.
    Synchronous on purpose: file work only, holding one core for hours on a real corpus.
    """
    start_pass("dataset_curate", args.path.resolve().name)
    try:
        envelope = curate_dataset(
            args.path,
            args.out,
            limits=ImportLimits.from_settings(get_api_settings()),
            limit=args.limit,
        )
        end_pass()
    except CurationRefused as exc:
        print(f"refused: {exc.code}: {exc.detail}", file=sys.stderr)
        return _CURATE_REFUSED
    finally:
        end_pass("stopped")  # a no-op unless the curate pass failed

    metrics = envelope.metrics
    values: dict[str, object] = {
        "manifest_digest": envelope.manifest_digest,
        "envelope_root": str(envelope.root),
        "task_total": len(envelope.manifest.tasks),
        "failure_total": len(envelope.manifest.conversion_failures),
        "file_count": metrics.file_count,
        "object_count": metrics.object_count,
        "logical_bytes": metrics.logical_bytes,
        "unique_bytes": metrics.unique_bytes,
        "dedup_ratio": round(metrics.dedup_ratio, 4),
        "largest_file_bytes": metrics.largest_file_bytes,
        "walk_seconds": round(metrics.walk_seconds, 3),
    }
    for key, value in values.items():
        print(f"{key}={value}")
    for failure in envelope.manifest.conversion_failures:
        print(f"failure {failure.source_task_id} {failure.category}", file=sys.stderr)
    if args.metrics_json is not None:
        args.metrics_json.write_text(json.dumps(values, indent=2) + "\n")

    if (
        args.expect_manifest_digest is not None
        and args.expect_manifest_digest != envelope.manifest_digest
    ):
        # The envelope stays on disk. A digest that moved is a question about
        # what changed, and answering it needs the document that changed.
        print(
            f"expected {args.expect_manifest_digest}, got {envelope.manifest_digest}",
            file=sys.stderr,
        )
        return _CURATE_DIGEST_MISMATCH
    return _CURATE_OK


async def _run_dataset_attempts(args: argparse.Namespace) -> int:
    """Print what a canonical import did, after the process that did it exited.

    A read-only projection of `import_attempts` through the same publication
    module the write path uses -- no new HTTP route, and no second copy of
    the query (116-E1). One line per attempt, oldest first, so a replay reads
    as an event after the publication rather than as a correction to it.

    Admin-only, matching the write path. The earlier reasoning here was that
    the read returns nothing a `ge-ingest` operator could not get out of
    Postgres by hand, which is true and is not the point: `dataset` refuses a
    non-admin (`:801`) and this is the only `ge-ingest` verb over canonical
    dataset state with no identity at all. An asymmetry that has to be
    argued for in a docstring is one a later reader takes for an oversight and
    copies. The gate is answered before the session opens, like the write
    path's, so an unauthorized read reaches neither a pool nor a row.
    """
    identity: IdentityProvider = DevHeaderIdentity()
    authenticated = await identity.principal_for(args.as_user)
    if authenticated is None or authenticated.role is not Role.ADMIN:
        print(
            "reading canonical import attempts requires an admin identity",
            file=sys.stderr,
        )
        return 2
    async with session_scope() as session:
        attempts = await read_import_attempts(session, args.manifest_digest)
    if not attempts:
        print(
            f"no import attempts recorded for {args.manifest_digest}",
            file=sys.stderr,
        )
        return 1
    for attempt in attempts:
        print(
            attempt.created_at.isoformat(),
            attempt.status,
            attempt.task_total,
            attempt.app_total,
            attempt.private_app_total,
            attempt.dataset_id if attempt.dataset_id is not None else "-",
        )
        for diagnostic in attempt.diagnostics:
            print("   ", diagnostic["code"], diagnostic["record_identity"])
    return 0


async def _pipeline_operator(user_id: str) -> Principal | None:
    principal = await DevHeaderIdentity().principal_for(user_id)
    if principal is None or not principal.is_admin:
        print("dataset pipeline operation requires an admin identity", file=sys.stderr)
        return None
    return principal


async def _run_dataset_pipeline_sync(args: argparse.Namespace) -> int:
    if await _pipeline_operator(args.as_user) is None:
        return 2
    settings = get_api_settings()
    catalog = args.catalog or settings.dataset_catalog_root
    try:
        snapshot = await asyncio.to_thread(load_catalog_snapshot, catalog)
    except CatalogCheckoutRefused as exc:
        print(f"refused: {exc.code}: {exc.detail}", file=sys.stderr)
        return 4
    async with session_scope() as session:
        report = await replace_catalog_snapshot(session, snapshot)
    print(f"active={report.active}")
    print(f"blocked={report.blocked}")
    print(f"catalog_digest={snapshot.catalog_digest}")
    return 0


async def _run_dataset_pipeline_list(args: argparse.Namespace) -> int:
    principal = await DevHeaderIdentity().principal_for(args.as_user)
    if principal is None:
        print("dataset pipeline list requires an identity", file=sys.stderr)
        return 2
    async with session_scope() as session:
        rows, _ = await list_definitions(
            session, limit=get_api_settings().max_page_size, offset=0
        )
    for row in rows:
        blockers = ",".join(row.blocked_reasons) or "-"
        print(
            row.definition_id,
            row.catalog_dataset_id,
            row.readiness,
            row.task_count,
            blockers,
        )
    return 0


async def _run_dataset_pipeline_status(args: argparse.Namespace) -> int:
    """Read a single run without loading its admission report."""
    from sqlalchemy.orm import defer

    from ge_api.db.tables import DatasetPipelineRun
    from ge_api.schemas import DatasetPipelineRunRead

    if await _pipeline_operator(args.as_user) is None:
        return 2
    async with session_scope() as session:
        run = await session.get(
            DatasetPipelineRun,
            args.run_id,
            options=[defer(DatasetPipelineRun.admission_report)],
        )
        if run is None:
            print("dataset pipeline not found", file=sys.stderr)
            return 3
        print(DatasetPipelineRunRead.model_validate(run).model_dump_json())
    return 0


async def _run_dataset_pipeline_start(args: argparse.Namespace) -> int:
    """Start a dataset pipeline run and print its ids; exit codes below. 0 started,
    2 refused, 3 not found, 4 blocked, 5 dispatch failed, 6 another run unfinished."""
    principal = await _pipeline_operator(args.as_user)
    if principal is None:
        return 2
    workflow = TemporalDatasetWorkflowClient(get_settings().temporal)
    async with session_scope() as session:
        stored = await _ensure_user(session, principal.user_id)
        if not stored.is_admin:
            print("dataset pipeline operation requires an admin row", file=sys.stderr)
            return 2
        try:
            if args.command == "dataset-pipeline-resume":
                from ge_api.services.owner_key_spend import may_spend_owner_keys

                if not may_spend_owner_keys(principal, get_settings()):
                    print("dataset resume requires owner access", file=sys.stderr)
                    return 2
                run = await resume_run(
                    session, workflow, run_id=args.run_id, requested_by=stored.user_id
                )
            else:
                run = await start_run(
                    session,
                    workflow,
                    definition_id=args.definition_id,
                    requested_by=stored.user_id,
                )
        except (PipelineNotFound, PipelineRunNotFound):
            print("dataset pipeline not found", file=sys.stderr)
            return 3
        except PipelineBlocked as exc:
            print(f"dataset pipeline blocked: {','.join(exc.reasons)}", file=sys.stderr)
            return 4
        except PipelineRunActive as exc:
            print(f"dataset pipeline run active: run_id={exc.run_id}", file=sys.stderr)
            return 6
        except PipelineWorkflowDispatchFailed as exc:
            print(
                f"dataset pipeline start dispatch failed: run_id={exc.run_id}: {exc}",
                file=sys.stderr,
            )
            return 5
    print(f"run_id={run.run_id}")
    print(f"workflow_id={run.workflow_id}")
    return 0


async def _run_dataset_license_refresh(args: argparse.Namespace) -> int:
    """Print one line per publication and a tally; write only under --apply."""
    if await _pipeline_operator(args.as_user) is None:
        return 2
    settings = get_api_settings()
    try:
        async with session_scope() as session:
            if not args.apply:
                # Postgres itself refuses any write in this transaction.
                await session.execute(sa.text("SET TRANSACTION READ ONLY"))
            # The stored role decides, as on the publication path it writes beside.
            stored = await session.scalar(
                sa.select(User.role).where(User.user_id == args.as_user)
            )
            if (
                stored is not None
                and not Principal(
                    user_id=args.as_user, role=stored, display_name=args.as_user
                ).is_admin
            ):
                print(
                    "dataset licence refresh requires an admin identity",
                    file=sys.stderr,
                )
                return 2
            rows = await refresh_licenses(
                session,
                args.catalog or settings.dataset_catalog_root,
                names=args.dataset,
                apply=args.apply,
                limits=ImportLimits.from_settings(settings),
            )
    except PublicationNotFound as exc:
        print(f"no publication named: {exc}", file=sys.stderr)
        return 3
    for row in rows:
        read = " ".join(f"{path}@{digest}" for path, digest in row.evidence)
        print(
            f"{row.action}\t{row.name}@{row.version}\t"
            f"{row.current} -> {row.found}\t{row.source or '-'}\t{read or '-'}"
        )
    tally = Counter(row.action for row in rows)
    print(" ".join(f"{action}={count}" for action, count in sorted(tally.items())))
    written = tally["update"] if args.apply else 0
    print(f"written={written}" + ("" if args.apply else " (dry run; pass --apply)"))
    return 0


async def _run_mcp_catalog_start() -> int:
    """Start the workflow; the worker walks the index and stores the change."""
    workflow = TemporalDatasetWorkflowClient(get_settings().temporal)
    try:
        handle = await workflow.start_mcp_catalog_sync()
    except Exception as exc:  # noqa: BLE001 -- report, not a traceback
        print(f"mcp-catalog-start: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(handle.id)
    return 0


async def _run_mcp_catalog_sync(args: argparse.Namespace) -> int:
    """Run the catalogue sync through the service loop the workflow also uses."""
    root = args.root or get_api_settings().mcp_catalog_index_root
    if root is None:
        print("pass --root or set GE_API_MCP_CATALOG_INDEX_ROOT", file=sys.stderr)
        return 2
    core = get_settings()
    tally = await sync_catalog(
        root,
        storage=build_object_storage(core),
        platform_key_prefix=core.identity.api_key_prefix,
    )
    for slug, reason in tally.refused:
        print(f"refused {slug}: {reason}")
    for slug, reason in tally.failed:
        print(f"failed {slug}: {reason}", file=sys.stderr)
    print(
        f"stored={tally.stored} unchanged={tally.unchanged} "
        f"refused={len(tally.refused)} failed={len(tally.failed)}"
    )
    return 1 if tally.failed else 0


async def _dataset_orgs(session: AsyncSession) -> list[str]:
    rows = await session.scalars(
        sa.select(Task.org).where(Task.archive_digest.is_not(None)).distinct()
    )
    return sorted(rows)


async def _run_dataset_images(args: argparse.Namespace) -> int:
    if bool(args.dataset) == bool(args.all):
        print("dataset-images: give one dataset or --all", file=sys.stderr)
        return 2
    api_settings = get_api_settings()
    core = get_settings()
    async with session_scope() as session:
        datasets = [args.dataset] if args.dataset else await _dataset_orgs(session)
    workflow_failed = False
    if args.action == "publish":
        workflow = TemporalDatasetWorkflowClient(core.temporal)
        started: list[StartedImages] = []
        for dataset in datasets:
            try:
                run = await workflow.start_images(dataset, force=args.force)
            except Exception as exc:  # noqa: BLE001 -- report, not a traceback
                workflow_failed = True
                print(
                    f"{dataset}\t-\tworkflow_start_failed\t{type(exc).__name__}",
                    file=sys.stderr,
                )
                continue
            print(f"{dataset}\t{run.workflow_id}")
            started.append(run)
        if not args.wait:
            return 1 if workflow_failed else 0
        for run in started:
            try:
                # Bound to the run we started, not just the reusable id (PR 230).
                await workflow.await_images(run.workflow_id, run_id=run.run_id)
            except Exception as exc:  # noqa: BLE001 -- report readiness, not a traceback
                workflow_failed = True
                print(
                    f"{run.workflow_id}\t-\tworkflow_incomplete\t{type(exc).__name__}",
                    file=sys.stderr,
                )
    host = api_settings.image_build_host
    shell: Shell = SshShell(host) if host else LocalShell()
    catalog_root = PurePosixPath(api_settings.dataset_catalog_root)
    try:
        publisher = DatasetImagePublisher(
            registry=batch_registry(api_settings, core),
            catalog_root=catalog_root,
            build_shell=shell,
        )
        storage = build_object_storage(core)
    except ImagePublishError as exc:
        # A config fault (e.g. image_registry_unset) is a coded refusal like any
        # other; report it as a diagnostic row and exit non-zero, not a raw
        # traceback the sibling per-dataset errors never produce (PR 230 review).
        print(f"-\t-\t{exc.code}\t{exc.detail}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 -- storage/creds fault reports, not traceback
        # build_object_storage can raise non-domain errors (no GCS ADC, an
        # unwritable local root); same controlled exit, not a traceback (PR 230).
        print(f"-\t-\tsetup_failed\t{type(exc).__name__}", file=sys.stderr)
        return 1
    failures = 0
    not_ready = 0
    async with session_scope() as session:
        for dataset in datasets:
            try:
                dataset_dir = await dataset_dir_for(session, dataset)
                readiness = await dataset_images_ready(
                    session,
                    storage,
                    publisher,
                    dataset=dataset,
                    dataset_dir=dataset_dir,
                    catalog_root=catalog_root,
                    build_shell=shell,
                    bundle_root=core.bundle_root,
                    force=args.force if args.action == "plan" else False,
                    planning=args.action == "plan",
                )
                if args.action == "plan":
                    for image in readiness.images:
                        print(
                            f"{dataset}\t{image.reference}\t"
                            f"{image.action or 'unavailable'}\t{image.registry_ref}"
                        )
                    continue
                for image in readiness.images:
                    state = (
                        "build_on_run"
                        if image.action == "build_on_run"
                        else "ready"
                        if image.ready
                        else (image.detail or image.action or "unmapped")
                    )
                    print(f"{dataset}\t{image.reference}\t{state}")
                if not readiness.ready:
                    not_ready += 1
                    if args.action == "publish" and not args.force:
                        print(
                            f"{dataset}\t-\thint\trerun with --force to republish",
                            file=sys.stderr,
                        )
            except ImagePublishError as exc:
                # A failed query poisons the shared session; roll back so the
                # next dataset is not lost to PendingRollbackError (PR 230 review).
                await session.rollback()
                failures += 1
                print(f"{dataset}\t-\t{exc.code}\t{exc.detail}")
            except Exception as exc:  # noqa: BLE001 -- one dataset must not abort --all
                await session.rollback()
                failures += 1
                print(f"{dataset}\t-\terror\t{type(exc).__name__}", file=sys.stderr)
    return 1 if (failures or not_ready or workflow_failed) else 0


async def _run_dataset_taxonomy_backfill(args: argparse.Namespace) -> int:
    """Run the backfill as an admin, write its report JSON and print its counts:
    `skipped` in memberships, `changed` and `unchanged` in label values."""
    principal = await _pipeline_operator(args.as_user)
    if principal is None:
        return 2
    catalog = args.catalog or get_api_settings().dataset_catalog_root
    try:
        async with session_scope() as session:
            stored = await _ensure_user(session, principal.user_id)
            if not stored.is_admin:
                print(
                    "dataset taxonomy operation requires an admin row", file=sys.stderr
                )
                return 2
            report = await backfill_task_taxonomy(
                session, catalog_root=catalog, apply=args.apply
            )
    except CatalogCheckoutRefused as exc:
        print(f"refused: {exc.code}: {exc.detail}", file=sys.stderr)
        return 4
    args.report_json.write_text(
        json.dumps(report.to_dict(), sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )
    print(f"datasets={len(report.datasets)}")
    print(f"changed={report.changed}")
    print(f"unchanged={report.unchanged}")
    print(f"missing={len(report.missing)}")
    print(f"suggestions={len(report.suggestions)}")
    print(f"errors={len(report.errors)}")
    print(f"skipped={report.skipped}")
    return 0


_TAXONOMY_INCOMPLETE = TaxonomyExit.INCOMPLETE
_TAXONOMY_UNRESOLVED = TaxonomyExit.UNRESOLVED
_TAXONOMY_BUDGET_EXHAUSTED = TaxonomyExit.BUDGET_EXHAUSTED
_TAXONOMY_LOCKED = TaxonomyExit.LOCKED
_TAXONOMY_ACCOUNTING_BLOCKED = TaxonomyExit.ACCOUNTING_BLOCKED
_TAXONOMY_LOCK_HEARTBEAT_SECONDS = 30.0


class _TaxonomyRolloutLease:
    def __init__(self, connection) -> None:
        self.connection = connection
        self.failure: asyncio.Future[BaseException] = (
            asyncio.get_running_loop().create_future()
        )
        self.heartbeat = asyncio.create_task(self._heartbeat())

    def __bool__(self) -> bool:
        return True

    async def _heartbeat(self) -> None:
        while True:
            await asyncio.sleep(_TAXONOMY_LOCK_HEARTBEAT_SECONDS)
            try:
                await self.connection.scalar(sa.text("SELECT 1"))
                await self.connection.commit()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if not self.failure.done():
                    self.failure.set_result(exc)
                return

    def raise_if_lost(self) -> None:
        if self.failure.done():
            raise ControlledTaxonomyAccountingBlocked(
                "taxonomy advisory lock connection was lost"
            ) from self.failure.result()

    async def run[TaxonomyResult](
        self, operation: Awaitable[TaxonomyResult]
    ) -> TaxonomyResult:
        task: asyncio.Future[TaxonomyResult] = asyncio.ensure_future(operation)
        done, _ = await asyncio.wait(
            cast(set[asyncio.Future[object]], {task, self.failure}),
            return_when=asyncio.FIRST_COMPLETED,
        )
        if self.failure in done:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise ControlledTaxonomyAccountingBlocked(
                "taxonomy advisory lock connection was lost"
            ) from self.failure.result()
        return await task

    async def close(self) -> bool:
        self.heartbeat.cancel()
        await asyncio.gather(self.heartbeat, return_exceptions=True)
        if not self.failure.done():
            self.failure.cancel()
            return True
        self.failure.result()
        return False


async def _under_taxonomy_lock[TaxonomyResult](
    lock: bool | _TaxonomyRolloutLease,
    operation: Awaitable[TaxonomyResult],
) -> TaxonomyResult:
    if isinstance(lock, _TaxonomyRolloutLease):
        return await lock.run(operation)
    return await operation


def _ensure_taxonomy_lock(lock: bool | _TaxonomyRolloutLease) -> None:
    if isinstance(lock, _TaxonomyRolloutLease):
        lock.raise_if_lost()


@asynccontextmanager
async def _taxonomy_rollout_lock(
    settings: ApiSettings,
) -> AsyncIterator[Literal[False] | _TaxonomyRolloutLease]:
    """Hold one taxonomy lease without an open database transaction."""
    async with get_engine(settings).connect() as connection:
        locked = bool(
            await connection.scalar(
                sa.text(
                    "SELECT pg_try_advisory_lock("
                    "hashtextextended('ge:controlled-taxonomy:v1', 0))"
                )
            )
        )
        await connection.commit()
        lease = _TaxonomyRolloutLease(connection) if locked else None
        try:
            yield lease or False
        finally:
            healthy = True if lease is None else await lease.close()
            try:
                await connection.rollback()
            except Exception:
                if healthy:
                    raise
            if locked:
                try:
                    await connection.scalar(
                        sa.text(
                            "SELECT pg_advisory_unlock("
                            "hashtextextended('ge:controlled-taxonomy:v1', 0))"
                        )
                    )
                    await connection.commit()
                except Exception:
                    if healthy:
                        raise


def _taxonomy_commit_sha(explicit: str | None) -> str:
    repository = Path(__file__).resolve().parents[4]
    completed = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
        cwd=repository,
    )
    head = completed.stdout.strip()
    value = explicit or os.environ.get("GE_COMMIT_SHA") or head
    if re.fullmatch(r"[0-9a-f]{40}", value) is None:
        raise ControlledTaxonomyRolloutRefused("a full merged commit SHA is required")
    if value != head:
        raise ControlledTaxonomyRolloutRefused(
            "taxonomy commit SHA does not match the running HEAD"
        )
    dirty = subprocess.run(
        ["git", "status", "--porcelain=v1", "--untracked-files=normal"],
        check=True,
        capture_output=True,
        text=True,
        cwd=repository,
    )
    if dirty.stdout:
        raise ControlledTaxonomyRolloutRefused(
            "controlled taxonomy rollout requires a clean source checkout"
        )
    merged = subprocess.run(
        ["git", "merge-base", "--is-ancestor", value, "origin/main"],
        check=False,
        capture_output=True,
        text=True,
        cwd=repository,
    )
    if merged.returncode != 0:
        raise ControlledTaxonomyRolloutRefused(
            "taxonomy commit SHA is not reachable from origin/main"
        )
    return value


def _taxonomy_identity(
    args: argparse.Namespace,
    *,
    metadata: OpenRouterKeyMetadata,
    commit_sha: str,
    fallback_transport: str = "openrouter",
) -> dict[str, object]:
    # Earlier journals carry no transport and stay resumable under the ones they ran
    # with; a stage that keeps Jev's best guess never mixes with one that falls back.
    policy = {"fallback_transport": "none"} if fallback_transport == "none" else {}
    return {
        **policy,
        "taxonomy_version": TAXONOMY_REGISTRY.version,
        "classifier_version": TAXONOMY_CLASSIFIER_VERSION,
        "commit_sha": commit_sha,
        "mode": _taxonomy_mode(args),
        "scope": _taxonomy_scope(args),
        "max_tasks": args.max_tasks,
        "batch_size": args.batch_size,
        "max_cost_usd": args.max_cost_usd,
        "concurrency": args.concurrency,
        "seed": args.seed,
        "task_ids": sorted(str(task_id) for task_id in args.task_id),
        "key_label": metadata.label,
        "provider_limit": metadata.limit,
        "provider_limit_reset": metadata.limit_reset,
        "starting_usage": metadata.usage,
    }


async def _reconcile_taxonomy_batch(
    session: AsyncSession,
    journal: ControlledTaxonomyJournal,
    metadata: OpenRouterKeyMetadata,
    *,
    acknowledge_accounting_change: bool = False,
) -> bool:
    opened = journal.open_batch
    if opened is None:
        return False
    reset_changed = opened.get("provider_limit_reset") != metadata.limit_reset
    if reset_changed and not acknowledge_accounting_change:
        raise ControlledTaxonomyRolloutRefused(
            "the OpenRouter key reset changed during an open taxonomy batch"
        )
    checkpoint = Decimal(str(opened["provider_usage"]))
    provider_cost = Decimal(0) if reset_changed else metadata.usage - checkpoint
    if provider_cost < 0:
        raise ControlledTaxonomyRolloutRefused(
            "OpenRouter usage moved backwards during an open taxonomy batch"
        )
    raw_task_ids = opened.get("task_ids")
    if not isinstance(raw_task_ids, list) or not all(
        isinstance(value, str) for value in raw_task_ids
    ):
        raise ControlledTaxonomyRolloutRefused(
            "open taxonomy batch has invalid task identities"
        )
    task_ids = tuple(UUID(value) for value in raw_task_ids)
    raw_operation_id = opened.get("rollout_operation_id")
    try:
        rollout_operation_id = (
            None if raw_operation_id is None else UUID(raw_operation_id)
        )
    except (AttributeError, TypeError, ValueError):
        raise ControlledTaxonomyRolloutRefused(
            "open taxonomy batch has an invalid rollout operation identity"
        ) from None
    assigned = 0
    changed_assignment_task_ids: set[str] = set()
    accepted_task_ids: set[str] = set()
    accepted_classifications: set[tuple[str, str]] = set()
    unresolved_task_ids: set[str] = set()
    database_cost_complete = True
    if task_ids:
        rows = (
            await session.execute(
                sa.select(
                    TaskTaxonomyAssignment.task_id,
                    TaskTaxonomyAssignment.classification_id,
                ).where(
                    TaskTaxonomyAssignment.task_id.in_(task_ids),
                    TaskTaxonomyAssignment.taxonomy_version
                    == TAXONOMY_REGISTRY.version,
                )
            )
        ).all()
        current: dict[str, set[str]] = {}
        for task_id, classification_id in rows:
            current.setdefault(str(task_id), set()).add(str(classification_id))
        raw_baseline = opened.get("baseline_assignments", {})
        if not isinstance(raw_baseline, dict) or not all(
            isinstance(task_id, str)
            and isinstance(classification_ids, list)
            and all(isinstance(value, str) for value in classification_ids)
            for task_id, classification_ids in raw_baseline.items()
        ):
            raise ControlledTaxonomyRolloutRefused(
                "open taxonomy batch has invalid baseline assignments"
            )
        baseline = {
            task_id: set(classification_ids)
            for task_id, classification_ids in raw_baseline.items()
        }
        changed_assignment_task_ids = {
            str(task_id)
            for task_id in task_ids
            if bool(current.get(str(task_id)))
            and current.get(str(task_id)) != baseline.get(str(task_id), set())
        }
        assigned = len(changed_assignment_task_ids)
        run_query = sa.select(
            TaskTaxonomyClassificationRun.task_id,
            TaskTaxonomyClassificationRun.classification_id,
            TaskTaxonomyClassificationRun.status,
            TaskTaxonomyClassificationRun.cost_usd,
        ).where(
            TaskTaxonomyClassificationRun.task_id.in_(task_ids),
            TaskTaxonomyClassificationRun.taxonomy_version == TAXONOMY_REGISTRY.version,
            TaskTaxonomyClassificationRun.classifier_version
            == TAXONOMY_CLASSIFIER_VERSION,
        )
        if rollout_operation_id is not None:
            run_query = run_query.where(
                TaskTaxonomyClassificationRun.rollout_operation_id
                == rollout_operation_id
            )
        run_rows = (await session.execute(run_query)).all()
        raw_run_baseline = opened.get("baseline_classifications", {})
        if not isinstance(raw_run_baseline, dict) or not all(
            isinstance(task_id, str)
            and isinstance(classification_ids, list)
            and all(isinstance(value, str) for value in classification_ids)
            for task_id, classification_ids in raw_run_baseline.items()
        ):
            raise ControlledTaxonomyRolloutRefused(
                "open taxonomy batch has invalid baseline classifications"
            )
        run_baseline = {
            task_id: set(classification_ids)
            for task_id, classification_ids in raw_run_baseline.items()
        }
        for task_id, classification_id, status, cost_usd in run_rows:
            identity = str(task_id)
            if str(classification_id) in run_baseline.get(identity, set()):
                continue
            database_cost_complete = database_cost_complete and cost_usd is not None
            if status == "accepted":
                accepted_task_ids.add(identity)
                accepted_classifications.add((identity, str(classification_id)))
            elif status == "unresolved":
                unresolved_task_ids.add(identity)
    classified = journal.classified_batch
    if (
        classified is None
        and journal.identity.get("mode") in {"apply", "correction"}
        and rollout_operation_id is None
    ):
        raise ControlledTaxonomyRolloutRefused(
            "open taxonomy batch has no durable rollout operation identity"
        )
    if classified is not None:
        report = classified.get("report")
        tasks = report.get("tasks") if isinstance(report, dict) else None
        if not isinstance(tasks, list):
            raise ControlledTaxonomyRolloutRefused(
                "classified taxonomy batch has an invalid report"
            )
        for task in tasks:
            if not isinstance(task, dict) or not isinstance(task.get("task_id"), str):
                raise ControlledTaxonomyRolloutRefused(
                    "classified taxonomy batch has an invalid report"
                )
            if task.get("status") in {"accepted", "already_assigned"}:
                accepted_task_ids.add(task["task_id"])
                classification_id = task.get("classification_id")
                if task.get("status") == "accepted" and isinstance(
                    classification_id, str
                ):
                    accepted_classifications.add((task["task_id"], classification_id))
            elif task.get("status") == "unresolved":
                unresolved_task_ids.add(task["task_id"])
    committed = (
        len(accepted_task_ids)
        if classified is None
        else int(classified.get("committed", 0))
    )
    reported_cost = (
        Decimal(0)
        if classified is None
        else Decimal(str(classified.get("cost_usd", 0)))
    )
    report = None if classified is None else classified.get("report")
    cost_complete = (
        database_cost_complete
        if classified is None
        else bool(report.get("cost_complete"))
        if isinstance(report, dict)
        else False
    )
    cost_complete = cost_complete and (not reset_changed or classified is not None)
    record: dict[str, object] = {
        "type": "batch_reconciled",
        "batch": opened["batch"],
        "selected": len(task_ids),
        "assigned": assigned,
        "committed": committed,
        "accepted_task_ids": sorted(accepted_task_ids),
        "accepted_classifications": [
            {"task_id": task_id, "classification_id": classification_id}
            for task_id, classification_id in sorted(accepted_classifications)
        ],
        "unresolved_task_ids": sorted(unresolved_task_ids),
        "cost_usd": max(provider_cost, reported_cost),
        "reported_cost_usd": reported_cost,
        "provider_cost_usd": provider_cost,
        "provider_usage": metadata.usage,
        "cost_complete": cost_complete,
    }
    journal.append(record)
    return bool(unresolved_task_ids)


def _validate_taxonomy_spend(
    journal: ControlledTaxonomyJournal,
    metadata: OpenRouterKeyMetadata,
) -> None:
    if metadata.usage < journal.last_provider_usage:
        raise ControlledTaxonomyRolloutRefused(
            "OpenRouter usage moved backwards since the last taxonomy checkpoint"
        )


def _reconcile_taxonomy_spend(
    journal: ControlledTaxonomyJournal,
    metadata: OpenRouterKeyMetadata,
) -> None:
    _validate_taxonomy_spend(journal, metadata)
    delta = metadata.usage - journal.last_provider_usage
    if delta > 0:
        blocked_batch = journal.accounting_blocked_batch
        if blocked_batch is None:
            journal.append(
                {
                    "type": "provider_checkpoint_advanced",
                    "provider_usage": metadata.usage,
                }
            )
        else:
            journal.append(
                {
                    "type": "provider_usage_reconciled",
                    "batch": blocked_batch,
                    "cost_usd": delta,
                    "provider_cost_usd": delta,
                    "provider_usage": metadata.usage,
                }
            )


def _committed_taxonomy_tasks(report: ControlledBackfillReport) -> int:
    return report.classified + sum(
        task.status == "already_assigned" for task in report.tasks
    )


def _next_taxonomy_worklist_batch(
    planned_task_ids: tuple[UUID, ...],
    completed_task_ids: set[UUID],
    attempted_task_ids: set[UUID],
    *,
    fresh_cursor: int,
    retry_cursor: int,
    batch_size: int,
    retry_unresolved: bool,
) -> tuple[tuple[UUID, ...], int, int]:
    selected: list[UUID] = []
    if retry_unresolved:
        while retry_cursor < len(planned_task_ids) and len(selected) < batch_size:
            task_id = planned_task_ids[retry_cursor]
            retry_cursor += 1
            if task_id not in completed_task_ids and task_id in attempted_task_ids:
                selected.append(task_id)
    while fresh_cursor < len(planned_task_ids) and len(selected) < batch_size:
        task_id = planned_task_ids[fresh_cursor]
        fresh_cursor += 1
        if task_id not in completed_task_ids and task_id not in attempted_task_ids:
            selected.append(task_id)
    return tuple(selected), fresh_cursor, retry_cursor


def _taxonomy_provider_cost(
    before: OpenRouterKeyMetadata,
    after: OpenRouterKeyMetadata,
) -> Decimal:
    if after.limit_reset != before.limit_reset:
        raise ControlledTaxonomyRolloutRefused(
            "OpenRouter key reset changed during the taxonomy batch"
        )
    cost = after.usage - before.usage
    if cost < 0:
        raise ControlledTaxonomyRolloutRefused(
            "OpenRouter usage moved backwards during the taxonomy batch"
        )
    return cost


async def _taxonomy_batch(
    args: argparse.Namespace,
    *,
    settings: ApiSettings,
    core: Settings,
    client: httpx.AsyncClient,
    secret: str,
    metadata: OpenRouterKeyMetadata,
    journal: ControlledTaxonomyJournal,
    storage: ObjectStorage,
    limit: int,
    max_cost_usd: Decimal,
    candidate_task_ids: tuple[UUID, ...] | None = None,
) -> tuple[
    ControlledBackfillReport | None,
    int | None,
    OpenRouterKeyMetadata,
]:
    if metadata.limit_remaining > max_cost_usd:
        raise ControlledTaxonomyRolloutRefused(
            "OpenRouter remaining hard cap exceeds the remaining application budget"
        )
    batch = journal.next_batch
    rollout_operation_id = uuid4()
    started = False
    scope = _taxonomy_scope(args)
    completed_task_ids = set(journal.completed_task_ids)
    correction_task_ids = tuple(
        task_id for task_id in args.task_id if task_id not in completed_task_ids
    )
    pending_selected_ids = set(correction_task_ids or candidate_task_ids or ())
    resume_tasks = tuple(
        report
        for report in journal.retryable_task_reports
        if not pending_selected_ids or UUID(report.task_id) in pending_selected_ids
    )[:limit]

    async def record_start(task_ids: tuple[str, ...]) -> None:
        nonlocal started
        assignment_rows = (
            await session.execute(
                sa.select(
                    TaskTaxonomyAssignment.task_id,
                    TaskTaxonomyAssignment.classification_id,
                ).where(
                    TaskTaxonomyAssignment.task_id.in_(
                        tuple(UUID(value) for value in task_ids)
                    ),
                    TaskTaxonomyAssignment.taxonomy_version
                    == TAXONOMY_REGISTRY.version,
                )
            )
        ).all()
        baseline: dict[str, list[str]] = {}
        for task_id, classification_id in assignment_rows:
            baseline.setdefault(str(task_id), []).append(str(classification_id))
        classification_rows = (
            await session.execute(
                sa.select(
                    TaskTaxonomyClassificationRun.task_id,
                    TaskTaxonomyClassificationRun.classification_id,
                ).where(
                    TaskTaxonomyClassificationRun.task_id.in_(
                        tuple(UUID(value) for value in task_ids)
                    ),
                    TaskTaxonomyClassificationRun.taxonomy_version
                    == TAXONOMY_REGISTRY.version,
                    TaskTaxonomyClassificationRun.classifier_version
                    == TAXONOMY_CLASSIFIER_VERSION,
                )
            )
        ).all()
        classification_baseline: dict[str, list[str]] = {}
        for task_id, classification_id in classification_rows:
            classification_baseline.setdefault(str(task_id), []).append(
                str(classification_id)
            )
        journal.append(
            {
                "type": "batch_started",
                "batch": batch,
                "task_ids": task_ids,
                "provider_usage": metadata.usage,
                "provider_limit_reset": metadata.limit_reset,
                "rollout_operation_id": str(rollout_operation_id),
                "baseline_assignments": {
                    task_id: sorted(classification_ids)
                    for task_id, classification_ids in baseline.items()
                },
                "baseline_classifications": {
                    task_id: sorted(classification_ids)
                    for task_id, classification_ids in classification_baseline.items()
                },
            }
        )
        started = True

    try:
        async with session_scope(settings) as session:
            with tempfile.TemporaryDirectory(
                prefix="controlled-taxonomy-",
                dir=core.bundle_root.parent,
            ) as temporary_bundle_root:
                report = await backfill_controlled_taxonomy(
                    session,
                    storage=storage,
                    bundle_root=Path(temporary_bundle_root),
                    primary=OpenRouterJevTaxonomyClassifier(client, api_key=secret),
                    fallback=_taxonomy_fallback(settings, client, secret),
                    apply=args.apply,
                    limit=limit,
                    concurrency=args.concurrency,
                    task_ids=correction_task_ids or None,
                    candidate_task_ids=candidate_task_ids,
                    exclude_task_ids=(
                        journal.completed_task_ids
                        if not args.apply and candidate_task_ids is None
                        else ()
                    ),
                    scope=scope,
                    sample_seed=(
                        args.seed if not args.apply and scope == "current" else None
                    ),
                    max_cost_usd=max_cost_usd,
                    include_remaining=not args.apply,
                    before_model_calls=record_start,
                    resume_tasks=resume_tasks,
                    rollout_operation_id=(rollout_operation_id if args.apply else None),
                )
    except ControlledBackfillRetryableError as exc:
        if started:
            try:
                current = await fetch_openrouter_key_metadata(client, api_key=secret)
                provider_cost = _taxonomy_provider_cost(metadata, current)
                cost = max(exc.cost_usd, provider_cost)
                opened = journal.open_batch
                assert opened is not None
                journal.append(
                    {
                        "type": "batch_retryable",
                        "batch": batch,
                        "selected": len(opened["task_ids"]),
                        "cost_usd": cost,
                        "reported_cost_usd": exc.cost_usd,
                        "provider_cost_usd": provider_cost,
                        "provider_usage": current.usage,
                        "tasks": exc.tasks,
                        "retry_after_seconds": exc.retry_after_seconds,
                        "error": str(exc),
                        "cost_complete": exc.cost_complete,
                    }
                )
            except (httpx.HTTPError, ControlledTaxonomyRolloutRefused) as accounting:
                print(f"taxonomy accounting blocked: {accounting}", file=sys.stderr)
                return None, _TAXONOMY_ACCOUNTING_BLOCKED, metadata
        wait = (
            ""
            if exc.retry_after_seconds is None
            else f" retry_after_seconds={exc.retry_after_seconds:g}"
        )
        if started and not exc.cost_complete:
            print("taxonomy accounting is incomplete", file=sys.stderr)
            return None, _TAXONOMY_ACCOUNTING_BLOCKED, current
        print(
            f"controlled taxonomy backfill retry required: {exc}{wait}",
            file=sys.stderr,
        )
        return None, 75, current if started else metadata
    if report.selected:
        committed = _committed_taxonomy_tasks(report)
        journal.append(
            {
                "type": "batch_classified",
                "batch": batch,
                "selected": report.selected,
                "committed": committed,
                "cost_usd": report.cost_usd,
                "report": report,
            }
        )
        try:
            current = await fetch_openrouter_key_metadata(client, api_key=secret)
            provider_cost = _taxonomy_provider_cost(metadata, current)
        except (httpx.HTTPError, ControlledTaxonomyRolloutRefused) as accounting:
            print(f"taxonomy accounting blocked: {accounting}", file=sys.stderr)
            return report, _TAXONOMY_ACCOUNTING_BLOCKED, metadata
        journal.append(
            {
                "type": "batch_completed",
                "batch": batch,
                "selected": report.selected,
                "committed": committed,
                "cost_usd": max(report.cost_usd, provider_cost),
                "reported_cost_usd": report.cost_usd,
                "provider_cost_usd": provider_cost,
                "provider_usage": current.usage,
                "cost_complete": report.cost_complete,
            }
        )
        if not report.cost_complete:
            print("taxonomy accounting is incomplete", file=sys.stderr)
            return report, _TAXONOMY_ACCOUNTING_BLOCKED, current
        return report, None, current
    return report, None, metadata


async def _run_controlled_taxonomy_backfill(args: argparse.Namespace) -> int:
    """Map refused accounting and invalid selections to the rollout exit contract."""
    try:
        return await _run_controlled_taxonomy_backfill_operation(args)
    # AccountingBlocked inherits RolloutRefused, so application ledger failures
    # already reach status 7 here; a separate subclass catch would be redundant.
    except ControlledTaxonomyRolloutRefused as exc:
        print(f"taxonomy accounting blocked: {exc}", file=sys.stderr)
        return _TAXONOMY_ACCOUNTING_BLOCKED
    except ControlledBackfillInvalidSelection as exc:
        print(f"controlled taxonomy operation refused: {exc}", file=sys.stderr)
        return 2


async def _run_controlled_taxonomy_backfill_operation(
    args: argparse.Namespace,
) -> int:
    principal = await _pipeline_operator(args.as_user)
    if principal is None:
        return 2
    settings = get_api_settings()
    try:
        # Provider mode's budget is the raw key's own balance, which OpenRouter answers.
        secret, gateway_url = taxonomy_openrouter_route(
            settings, gateway=args.budget_mode == "application"
        )
    except TaxonomyRouteNotConfigured as exc:
        print(f"{exc} is required", file=sys.stderr)
        return 2
    if (
        args.max_tasks < 1
        or args.batch_size < 1
        or args.concurrency < 1
        or (args.task_id and not args.apply)
        or (args.task_id and (args.current_only or args.historical_only))
        or len(set(args.task_id)) != len(args.task_id)
        or len(args.task_id) > min(args.max_tasks, args.batch_size)
    ):
        print("invalid controlled taxonomy limits or mode", file=sys.stderr)
        return 2
    core = get_settings()
    try:
        commit_sha = _taxonomy_commit_sha(args.commit_sha)
    except (
        OSError,
        subprocess.SubprocessError,
        ControlledTaxonomyRolloutRefused,
    ) as exc:
        print(f"controlled taxonomy operation refused: {exc}", file=sys.stderr)
        return 2
    async with session_scope(settings) as authorization_session:
        stored = await _ensure_user(authorization_session, principal.user_id)
        if not stored.is_admin:
            print(
                "controlled taxonomy operation requires an admin row",
                file=sys.stderr,
            )
            return 2
    async with _taxonomy_rollout_lock(settings) as locked:
        if not locked:
            print(
                "another controlled taxonomy operation holds the lock",
                file=sys.stderr,
            )
            return _TAXONOMY_LOCKED
        if args.budget_mode == "application":
            from ge_api.services.application_taxonomy_rollout import (
                run_application_taxonomy_rollout,
            )

            return await run_application_taxonomy_rollout(
                args,
                settings=settings,
                core=core,
                secret=secret,
                gateway_url=gateway_url,
                commit_sha=commit_sha,
                lease=locked,
                storage=build_object_storage(core),
            )
        async with httpx.AsyncClient() as client:
            try:
                metadata = await fetch_openrouter_key_metadata(client, api_key=secret)
            except (httpx.HTTPError, ControlledTaxonomyRolloutRefused) as exc:
                print(f"taxonomy accounting blocked: {exc}", file=sys.stderr)
                return _TAXONOMY_ACCOUNTING_BLOCKED
            try:
                if metadata.limit <= 0:
                    raise ControlledTaxonomyRolloutRefused(
                        "OpenRouter taxonomy key has no positive hard limit"
                    )
                if not args.report_json.exists() and metadata.limit_remaining <= 0:
                    raise ControlledTaxonomyRolloutRefused(
                        "OpenRouter taxonomy key has no remaining capped allowance"
                    )
                journal = ControlledTaxonomyJournal(
                    args.report_json,
                    _taxonomy_identity(
                        args,
                        metadata=metadata,
                        commit_sha=commit_sha,
                        fallback_transport=settings.taxonomy_fallback_transport,
                    ),
                    acknowledge_accounting_change=args.acknowledge_provider_reset,
                )
            except ControlledTaxonomyAccountingBlocked as exc:
                print(f"taxonomy accounting blocked: {exc}", file=sys.stderr)
                return _TAXONOMY_ACCOUNTING_BLOCKED
            except ControlledTaxonomyRolloutRefused as exc:
                print(
                    f"controlled taxonomy operation refused: {exc}",
                    file=sys.stderr,
                )
                return 2
            try:
                async with session_scope(settings) as reconciliation_session:
                    reconciled_unresolved = await _under_taxonomy_lock(
                        locked,
                        _reconcile_taxonomy_batch(
                            reconciliation_session,
                            journal,
                            metadata,
                            acknowledge_accounting_change=(
                                args.acknowledge_provider_reset
                            ),
                        ),
                    )
                _ensure_taxonomy_lock(locked)
                _reconcile_taxonomy_spend(journal, metadata)
                _ensure_taxonomy_lock(locked)
            except ControlledTaxonomyRolloutRefused as exc:
                print(f"taxonomy accounting blocked: {exc}", file=sys.stderr)
                return _TAXONOMY_ACCOUNTING_BLOCKED
            blocked_batch = journal.accounting_blocked_batch
            if blocked_batch is not None:
                if args.acknowledge_accounting_block != blocked_batch:
                    print(
                        "taxonomy accounting remains blocked; reconcile the provider "
                        "charge and rerun with "
                        f"--acknowledge-accounting-block {blocked_batch}",
                        file=sys.stderr,
                    )
                    return _TAXONOMY_ACCOUNTING_BLOCKED
                _ensure_taxonomy_lock(locked)
                try:
                    journal.append(
                        {
                            "type": "accounting_acknowledged",
                            "batch": blocked_batch,
                            "provider_usage": metadata.usage,
                        }
                    )
                except ControlledTaxonomyRolloutRefused as exc:
                    print(f"taxonomy accounting blocked: {exc}", file=sys.stderr)
                    return _TAXONOMY_ACCOUNTING_BLOCKED
                _ensure_taxonomy_lock(locked)
            elif args.acknowledge_accounting_block is not None:
                print(
                    "taxonomy accounting acknowledgement does not name an active "
                    "blocked batch",
                    file=sys.stderr,
                )
                return _TAXONOMY_ACCOUNTING_BLOCKED
            if reconciled_unresolved:
                print(
                    "controlled taxonomy reconciliation found unresolved work",
                    file=sys.stderr,
                )
                return _TAXONOMY_UNRESOLVED
            if (
                not args.task_id
                and not journal.has_worklist
                and journal.processed_tasks < args.max_tasks
                and journal.cumulative_cost_usd < args.max_cost_usd
                and metadata.limit_remaining > 0
            ):
                async with session_scope(settings) as planning_session:
                    planned_task_ids = await _under_taxonomy_lock(
                        locked,
                        controlled_taxonomy_candidate_task_ids(
                            planning_session,
                            limit=None if args.apply else args.max_tasks,
                            scope=_taxonomy_scope(args),
                            sample_seed=(
                                args.seed
                                if not args.apply and _taxonomy_scope(args) == "current"
                                else None
                            ),
                        ),
                    )
                _ensure_taxonomy_lock(locked)
                try:
                    journal.append(
                        {
                            "type": "worklist_planned",
                            "task_ids": [str(task_id) for task_id in planned_task_ids],
                        }
                    )
                except ControlledTaxonomyRolloutRefused as exc:
                    print(f"taxonomy accounting blocked: {exc}", file=sys.stderr)
                    return _TAXONOMY_ACCOUNTING_BLOCKED
                _ensure_taxonomy_lock(locked)
            storage = build_object_storage(core)
            latest = metadata
            provider_exhausted = latest.limit_remaining <= 0
            planned_task_ids = journal.planned_task_ids
            completed_task_ids = set(journal.completed_task_ids)
            attempted_task_ids = set(journal.attempted_task_ids)
            fresh_cursor = 0
            retry_cursor = 0
            while True:
                if journal.processed_tasks >= args.max_tasks:
                    break
                if journal.cumulative_cost_usd >= args.max_cost_usd:
                    break
                if latest.limit_remaining <= 0:
                    provider_exhausted = True
                    break
                pending_corrections = tuple(
                    task_id
                    for task_id in args.task_id
                    if task_id not in completed_task_ids
                )
                if args.task_id:
                    selected_task_ids = pending_corrections
                else:
                    (
                        selected_task_ids,
                        fresh_cursor,
                        retry_cursor,
                    ) = _next_taxonomy_worklist_batch(
                        planned_task_ids,
                        completed_task_ids,
                        attempted_task_ids,
                        fresh_cursor=fresh_cursor,
                        retry_cursor=retry_cursor,
                        batch_size=min(
                            args.batch_size,
                            args.max_tasks - journal.processed_tasks,
                        ),
                        retry_unresolved=args.retry_unresolved,
                    )
                if not selected_task_ids:
                    break
                if not args.task_id:
                    async with session_scope(settings) as assignment_session:
                        already_assigned = set(
                            await _under_taxonomy_lock(
                                locked,
                                assignment_session.scalars(
                                    sa.select(TaskTaxonomyAssignment.task_id).where(
                                        TaskTaxonomyAssignment.task_id.in_(
                                            selected_task_ids
                                        ),
                                        TaskTaxonomyAssignment.taxonomy_version
                                        == TAXONOMY_REGISTRY.version,
                                    )
                                ),
                            )
                        )
                    if already_assigned:
                        _ensure_taxonomy_lock(locked)
                        try:
                            journal.append(
                                {
                                    "type": "worklist_skipped",
                                    "task_ids": [
                                        str(task_id)
                                        for task_id in selected_task_ids
                                        if task_id in already_assigned
                                    ],
                                }
                            )
                        except ControlledTaxonomyRolloutRefused as exc:
                            print(
                                f"taxonomy accounting blocked: {exc}", file=sys.stderr
                            )
                            return _TAXONOMY_ACCOUNTING_BLOCKED
                        _ensure_taxonomy_lock(locked)
                        completed_task_ids.update(already_assigned)
                        selected_task_ids = tuple(
                            task_id
                            for task_id in selected_task_ids
                            if task_id not in already_assigned
                        )
                        if not selected_task_ids:
                            continue
                        remaining_task_budget = args.max_tasks - journal.processed_tasks
                        if remaining_task_budget <= 0:
                            break
                        selected_task_ids = selected_task_ids[:remaining_task_budget]
                batch_limit = len(selected_task_ids)
                try:
                    report, exit_status, latest = await _under_taxonomy_lock(
                        locked,
                        _taxonomy_batch(
                            args,
                            settings=settings,
                            core=core,
                            client=client,
                            secret=secret,
                            metadata=latest,
                            journal=journal,
                            storage=storage,
                            limit=batch_limit,
                            candidate_task_ids=(
                                None if args.task_id else selected_task_ids
                            ),
                            max_cost_usd=(
                                args.max_cost_usd - journal.cumulative_cost_usd
                            ),
                        ),
                    )
                except ControlledTaxonomyRolloutRefused as exc:
                    print(f"taxonomy accounting blocked: {exc}", file=sys.stderr)
                    return _TAXONOMY_ACCOUNTING_BLOCKED
                if exit_status is not None:
                    return exit_status
                if report is None or not report.cost_complete:
                    print("taxonomy accounting is incomplete", file=sys.stderr)
                    return _TAXONOMY_ACCOUNTING_BLOCKED
                completed_task_ids.update(journal.completed_task_ids)
                attempted_task_ids.update(journal.attempted_task_ids)
                provider_exhausted = latest.limit_remaining <= 0
                committed = _committed_taxonomy_tasks(report)
                if report.selected == 0 or report.unresolved > 0 or committed == 0:
                    break
        try:
            async with session_scope(settings) as session:
                status = await _under_taxonomy_lock(
                    locked,
                    controlled_taxonomy_status(session),
                )
        except ControlledTaxonomyAccountingBlocked as exc:
            print(f"taxonomy accounting blocked: {exc}", file=sys.stderr)
            return _TAXONOMY_ACCOUNTING_BLOCKED
        _ensure_taxonomy_lock(locked)
        try:
            journal.append(
                {
                    "type": "summary",
                    "processed_tasks": journal.processed_tasks,
                    "attempted_tasks": journal.attempted_tasks,
                    "cost_usd": journal.cumulative_cost_usd,
                    "status": status,
                }
            )
        except ControlledTaxonomyRolloutRefused as exc:
            print(f"taxonomy accounting blocked: {exc}", file=sys.stderr)
            return _TAXONOMY_ACCOUNTING_BLOCKED
        _ensure_taxonomy_lock(locked)
        print(f"processed={journal.processed_tasks}")
        print(f"cost_usd={journal.cumulative_cost_usd}")
        print(f"pending={status.reachable_pending}")
        print(f"latest_unresolved={status.latest_unresolved}")
        pending_corrections = tuple(
            task_id
            for task_id in args.task_id
            if task_id not in set(journal.completed_task_ids)
        )
        if pending_corrections:
            if journal.cumulative_cost_usd >= args.max_cost_usd or provider_exhausted:
                return _TAXONOMY_BUDGET_EXHAUSTED
            if status.latest_unresolved:
                return _TAXONOMY_UNRESOLVED
            return _TAXONOMY_INCOMPLETE
        if status.complete:
            return 0
        if status.latest_unresolved:
            return _TAXONOMY_UNRESOLVED
        if journal.cumulative_cost_usd >= args.max_cost_usd:
            return _TAXONOMY_BUDGET_EXHAUSTED
        if provider_exhausted:
            return _TAXONOMY_BUDGET_EXHAUSTED
        return _TAXONOMY_INCOMPLETE


async def _run_controlled_taxonomy_status(args: argparse.Namespace) -> int:
    principal = await _pipeline_operator(args.as_user)
    if principal is None:
        return 2
    settings = get_api_settings()
    async with session_scope(settings) as session:
        stored = await _ensure_user(session, principal.user_id)
        if not stored.is_admin:
            print("controlled taxonomy status requires an admin row", file=sys.stderr)
            return 2
        status = await controlled_taxonomy_status(session)
    document = {**asdict(status), "complete": status.complete}
    print(json.dumps(document, sort_keys=True, default=str))
    if args.require_complete and not status.complete:
        return (
            _TAXONOMY_UNRESOLVED if status.latest_unresolved else _TAXONOMY_INCOMPLETE
        )
    return 0


async def _run_fork_taxonomy_backfill(args: argparse.Namespace) -> int:
    """Report or apply the fork backfill, one transaction, for an admin operator."""
    principal = await _pipeline_operator(args.as_user)
    if principal is None:
        return 2
    async with session_scope() as session:
        stored = await _ensure_user(session, principal.user_id)
        if not stored.is_admin:
            print("fork taxonomy backfill requires an admin row", file=sys.stderr)
            return 2
        report = await backfill_fork_taxonomy(session, apply=args.apply)
    print(f"applied={report.applied}")
    print(f"selected={report.selected}")
    print(f"skipped={len(report.skipped)}")
    for task_id in report.skipped:
        print(f"skipped_task_id={task_id}")
    return 0


async def _run_dataset_taxonomy_alias_set(args: argparse.Namespace) -> int:
    principal = await _pipeline_operator(args.as_user)
    if principal is None:
        return 2
    async with session_scope() as session:
        stored = await _ensure_user(session, principal.user_id)
        if not stored.is_admin:
            print("dataset taxonomy operation requires an admin row", file=sys.stderr)
            return 2
        try:
            alias = await set_taxonomy_alias(
                session,
                kind=args.kind,
                alias=args.alias,
                canonical_label=args.canonical_label,
                created_by=stored.user_id,
            )
        except ValueError as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 4
    print(f"kind={alias.kind}")
    print(f"alias={alias.normalized_alias}")
    print(f"canonical_key={alias.canonical_key}")
    return 0


async def _run_image_check(args: argparse.Namespace) -> int:
    """Certify one image, print the verdict, then record it.

    Printed before the database is touched, on purpose. The report is the
    finding; a Postgres that is not running should not be able to swallow it.
    """
    report = await certify_image(
        args.reference,
        mcp_servers=args.mcp_server,
        state_roots=args.state_root,
        skip_mcp=args.skip_mcp,
        timeout=args.timeout,
        mcp_timeout=args.mcp_timeout,
    )

    if args.as_json:
        print(
            json.dumps(
                {
                    "reference": report.reference,
                    "contract_version": report.contract_version,
                    "contract_ok": report.contract_ok,
                    "manifest_source": report.manifest_source,
                    "checked_at": report.checked_at.isoformat(),
                    "advertised_mcp_servers": list(report.advertised_mcp_servers),
                    "error": report.error,
                    "verbs": [
                        {
                            "verb": verb.verb,
                            "status": verb.status.value,
                            "path": verb.path,
                            "detail": verb.detail,
                        }
                        for verb in report.verbs
                    ],
                },
                indent=2,
            )
        )
    else:
        print()
        print(report.render())

    if not args.no_record:
        try:
            async with session_scope() as session:
                await record_contract_check(
                    session,
                    report,
                    origin=ImageOrigin(args.origin) if args.origin else None,
                )
        except ContractCheckError as exc:
            print(f"\nnot recorded: {exc}", file=sys.stderr)
            return 2

    return 0 if report.contract_ok else 1


async def _run_image_compose(args: argparse.Namespace) -> int:
    """Build one composed image from a selection, certify it, and record it.

    Exit codes carry the distinction the whole ticket turns on: 0 for a usable
    image, 1 for one that built and failed certification -- a *build* failure
    with evidence to read -- and 2 for a spec or an environment that never got
    as far as producing an image.
    """
    try:
        result = await compose_image(
            args.spec,
            rebuild=args.rebuild,
            build_timeout=args.timeout,
            certify=not args.no_certify,
            mcp_timeout=args.mcp_timeout,
        )
    except (SpecError, ComposeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.as_json:
        print(
            json.dumps(
                {
                    "spec_digest": result.spec.digest,
                    "schema": result.spec.preimage()["schema"],
                    "tag": result.tag,
                    "base_reference": result.spec.base_reference,
                    "base_digest": result.spec.base_digest,
                    "mcp_servers": list(result.spec.mcp_names),
                    "system_packages": list(result.spec.system_packages),
                    "cache_hit": result.cache_hit,
                    "image_digest": result.image_digest,
                    "size_bytes": result.size_bytes,
                    "status": result.status.value,
                    "contract_ok": (
                        result.report.contract_ok if result.report else None
                    ),
                    "error": result.error,
                    "elapsed_seconds": round(result.elapsed_seconds, 2),
                },
                indent=2,
            )
        )
    else:
        print()
        print(result.render())
        if result.spec.mcps:
            print("\nselection:")
            print(format_selection(result.spec))
        print(f"\nelapsed            {result.elapsed_seconds:.1f}s")

    if not args.no_record:
        async with session_scope() as session:
            author = None
            if args.as_user:
                author = (await _ensure_user(session, args.as_user)).user_id
            try:
                spec_id = await record_composition(session, result, author_id=author)
            except ContractCheckError as exc:
                print(f"\nnot recorded: {exc}", file=sys.stderr)
                return 2
        print(f"build spec row     {spec_id}")

    return 0 if result.usable else 1


async def _run_job(args: argparse.Namespace) -> int:
    """Ingest a retained job with the configured storage and pricing catalog."""
    settings = get_settings()
    api_settings = get_api_settings()
    secrets = build_secret_store(settings)
    model_catalogs = build_model_catalog_service(
        build_model_gateway(settings, secrets),
        secret_store=secrets,
        catalog_refresh_seconds=api_settings.catalog_refresh_seconds,
        catalog_keys=resolved_catalog_keys(api_settings),
    )
    storage = build_object_storage(settings)
    async with session_scope() as session:
        principal = await _ensure_user(session, args.as_user)
        report = await ingest_job(
            session,
            storage,
            principal,
            args.path,
            limit=args.limit,
            dry_run=args.dry_run,
            model_catalogs=model_catalogs,
        )
    _print_job_report(report)
    return 1 if report.failed else 0


def _parse_run_ids(values: list[str]) -> dict[str, str]:
    selected: dict[str, str] = {}
    for value in values:
        dataset, separator, run_id = value.partition("=")
        if not separator or not dataset or not run_id:
            raise ValueError("--run-id expects DATASET=RUN_ID")
        previous = selected.get(dataset)
        if previous is not None and previous != run_id:
            raise ValueError(f"--run-id selects two runs for {dataset}")
        selected[dataset] = run_id
    return selected


def _parse_publication_targets(
    values: list[str],
) -> tuple[DatasetPublicationTarget, ...]:
    selected: dict[str, UUID] = {}
    for value in values:
        dataset, separator, raw_publication_id = value.partition("=")
        if not separator or not dataset or not raw_publication_id:
            raise ValueError("--publication-id expects DATASET=UUID")
        try:
            publication_id = UUID(raw_publication_id)
        except ValueError as exc:
            raise ValueError("--publication-id expects DATASET=UUID") from exc
        previous = selected.get(dataset)
        if previous is not None and previous != publication_id:
            raise ValueError(f"--publication-id selects two publications for {dataset}")
        selected[dataset] = publication_id
    return tuple(
        DatasetPublicationTarget(dataset, publication_id)
        for dataset, publication_id in selected.items()
    )


async def _cli_run_principal(user_id: str) -> Principal:
    principal = await DevHeaderIdentity().principal_for(user_id)
    if principal is None or not principal.is_admin:
        raise ValueError("CLI run import requires an admin identity")
    return principal


def _failed_cli_run_report(
    dataset: DatasetRunInventory,
    issues: tuple[CliRunImportIssue, ...],
    *,
    dry_run: bool,
) -> CliRunImportReport:
    return CliRunImportReport(
        catalog_dataset_id=dataset.catalog_dataset_id,
        verification_run_id=dataset.verification_run_id,
        dry_run=dry_run,
        candidate_runs=len(dataset.trials),
        candidate_analyses=len(dataset.trials),
        would_create_runs=0,
        would_create_analyses=0,
        created_runs=0,
        created_analyses=0,
        already_present=0,
        artifact_snapshots_attached=0,
        conflicts=sum(issue.code == "import_conflict" for issue in issues),
        quarantined=issues,
        observed_task_run_count=0,
    )


def _atomic_json_report(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    temporary_path = Path(temporary)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_path, path)
    except BaseException:
        temporary_path.unlink(missing_ok=True)
        raise


def _inventory_issue(issue: InventoryIssue) -> CliRunImportIssue:
    return CliRunImportIssue(issue.code, issue.detail, issue.artifact_ref)


async def _run_cli_runs(args: argparse.Namespace) -> int:
    """Plan by default; apply only explicit, exact catalog-selected evidence."""
    if args.concurrency < 1:
        print("error: --concurrency must be at least 1", file=sys.stderr)
        return 2
    if args.follow_up and (args.dataset or args.run_id or args.publication_id):
        print(
            "error: --follow-up cannot be combined with --dataset, --run-id, "
            "or --publication-id",
            file=sys.stderr,
        )
        return 2
    if args.dataset and args.publication_id:
        print(
            "error: --dataset cannot be combined with --publication-id",
            file=sys.stderr,
        )
        return 2

    existing_publication_evidence = getattr(
        args, "existing_publication_evidence", False
    )
    raw_evidence_policy = getattr(args, "evidence_policy", None)
    selected_policy = raw_evidence_policy or "full"
    evidence_policy: EvidencePolicy
    if selected_policy == "full":
        evidence_policy = "full"
    elif selected_policy == "numeric-grading-v1":
        evidence_policy = "numeric-grading-v1"
    else:
        print("error: unknown evidence policy", file=sys.stderr)
        return 2
    policy_kwargs: _EvidencePolicyKwargs = (
        {"evidence_policy": evidence_policy}
        if evidence_policy != "full"
        or existing_publication_evidence
        and raw_evidence_policy is not None
        else {}
    )
    if existing_publication_evidence and (
        not args.publication_id or args.follow_up or args.dataset
    ):
        print(
            "error: --existing-publication-evidence requires --publication-id "
            "and cannot use --dataset or --follow-up",
            file=sys.stderr,
        )
        return 2
    follow_up_candidates: tuple[DatasetPublicationTarget, ...] = ()
    try:
        run_ids = _parse_run_ids(args.run_id)
        publication_targets = _parse_publication_targets(args.publication_id)
        if args.follow_up:
            async with session_scope() as session:
                follow_up_candidates = await list_cli_run_followup_candidates(session)
            inventory = CliRunInventory((), ()) if not follow_up_candidates else None
        else:
            inventory = None
        principal = await _cli_run_principal(args.as_user)
        if inventory is None:
            inventory = inventory_cli_runs(
                args.catalog_root,
                args.jobs_root,
                dataset_ids=tuple(args.dataset),
                run_ids=run_ids,
                publication_targets=follow_up_candidates or publication_targets,
                existing_publication_evidence=existing_publication_evidence,
                jobs_twin_root=args.jobs_twin_root,
            )
    except (CatalogCheckoutRefused, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    issues_by_dataset: dict[str, list[CliRunImportIssue]] = {}
    for inventory_issue in inventory.issues:
        issues_by_dataset.setdefault(inventory_issue.dataset_id, []).append(
            _inventory_issue(inventory_issue)
        )
    reports: list[CliRunImportReport] = []
    if not args.apply:
        for dataset in inventory.datasets:
            dataset_issues = tuple(
                issues_by_dataset.get(dataset.catalog_dataset_id, ())
            )
            if dataset_issues:
                reports.append(
                    _failed_cli_run_report(dataset, dataset_issues, dry_run=True)
                )
                continue
            try:
                async with session_scope() as session:
                    planned = await plan_cli_run_import(
                        session, dataset, principal, **policy_kwargs
                    )
                reports.append(planned)
            except CliRunImportConflict as exc:
                conflict_issue = CliRunImportIssue("import_conflict", str(exc))
                issues_by_dataset.setdefault(dataset.catalog_dataset_id, []).append(
                    conflict_issue
                )
                reports.append(
                    _failed_cli_run_report(dataset, (conflict_issue,), dry_run=True)
                )
            except Exception as exc:  # noqa: BLE001 - a plan failure is a coded issue
                logging.getLogger(__name__).exception(
                    "cli-runs planning failed for %s", dataset.catalog_dataset_id
                )
                error_issue = CliRunImportIssue(
                    "import_error", f"{type(exc).__name__}: {exc}"
                )
                issues_by_dataset.setdefault(dataset.catalog_dataset_id, []).append(
                    error_issue
                )
                reports.append(
                    _failed_cli_run_report(dataset, (error_issue,), dry_run=True)
                )
    else:
        settings = get_settings()
        api_settings = get_api_settings()
        artifact_storage = build_object_storage(settings)
        secrets = build_secret_store(settings)
        model_catalogs = build_model_catalog_service(
            build_model_gateway(settings, secrets),
            secret_store=secrets,
            catalog_refresh_seconds=api_settings.catalog_refresh_seconds,
            catalog_keys=resolved_catalog_keys(api_settings),
        )
        private_storage_kwargs: _PrivateStorageKwargs = {}
        if evidence_policy != "full":
            try:
                private_storage_kwargs["private_storage"] = (
                    build_private_evidence_storage(
                        settings, api_settings, artifact_storage
                    )
                )
            except (OSError, ValueError) as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 2
        snapshot_root = settings.bundle_root / "trial-artifacts"

        async def apply_one(
            dataset: DatasetRunInventory,
            semaphore: asyncio.Semaphore,
        ) -> tuple[CliRunImportReport, CliRunImportIssue | None]:
            """Import one dataset; any failure is a coded issue, never a lost report."""
            try:
                return await apply_dataset(dataset, semaphore)
            except Exception as exc:  # noqa: BLE001 - one dataset must not end the batch
                logging.getLogger(__name__).exception(
                    "cli-runs import failed for %s", dataset.catalog_dataset_id
                )
                issue = CliRunImportIssue(
                    "import_error", f"{type(exc).__name__}: {exc}"
                )
                return _failed_cli_run_report(dataset, (issue,), dry_run=False), issue

        async def apply_dataset(
            dataset: DatasetRunInventory,
            semaphore: asyncio.Semaphore,
        ) -> tuple[CliRunImportReport, CliRunImportIssue | None]:
            """Import one dataset's selected runs under the shared semaphore."""
            dataset_issues = tuple(
                issues_by_dataset.get(dataset.catalog_dataset_id, ())
            )
            if dataset_issues:
                return (
                    _failed_cli_run_report(dataset, dataset_issues, dry_run=False),
                    None,
                )
            async with semaphore:
                try:
                    async with session_scope() as session:
                        persisted = await _ensure_user(session, principal.user_id)
                        if not persisted.is_admin:
                            raise CliRunImportConflict(
                                "CLI run import requires an admin identity"
                            )
                    report = await apply_cli_run_import(
                        session_scope,
                        dataset,
                        persisted,
                        storage=artifact_storage,
                        snapshot_root=snapshot_root,
                        model_catalogs=model_catalogs,
                        **policy_kwargs,
                        **private_storage_kwargs,
                        max_snapshot_bytes=(
                            api_settings.trial_artifact_snapshot_max_bytes
                        ),
                        max_snapshot_files=(
                            api_settings.trial_artifact_snapshot_max_files
                        ),
                    )
                    return report, None
                except CliRunImportConflict as exc:
                    conflict_issue = CliRunImportIssue("import_conflict", str(exc))
                    return (
                        _failed_cli_run_report(
                            dataset, (conflict_issue,), dry_run=False
                        ),
                        conflict_issue,
                    )
                except CliRunArtifactError as exc:
                    artifact_issue = CliRunImportIssue("artifact_error", str(exc))
                    return (
                        _failed_cli_run_report(
                            dataset, (artifact_issue,), dry_run=False
                        ),
                        artifact_issue,
                    )
                except sa.exc.IntegrityError as integrity_error:
                    try:
                        async with session_scope() as verification_session:
                            converged = await plan_cli_run_import(
                                verification_session,
                                dataset,
                                principal,
                                **policy_kwargs,
                            )
                    except Exception as verification_error:
                        raise integrity_error from verification_error
                    expected = len(dataset.trials) - len(converged.skipped)
                    # Every publishable run sits in another publication: a rival
                    # importer finished the work, which is the safe end state.
                    all_elsewhere = expected == 0 and any(
                        issue.code == "attached_to_other_publication"
                        for issue in converged.skipped
                    )
                    if (
                        (expected > 0 or all_elsewhere)
                        and converged.candidate_runs == expected
                        and converged.candidate_analyses == expected
                        and converged.would_create_runs == 0
                        and converged.would_create_analyses == 0
                        and converged.already_present == expected * 2
                    ):
                        return replace(converged, dry_run=False), None
                    raise integrity_error

        semaphore = asyncio.Semaphore(args.concurrency)
        applied = await asyncio.gather(
            *(apply_one(dataset, semaphore) for dataset in inventory.datasets)
        )
        for report, applied_issue in applied:
            if applied_issue is not None:
                issues_by_dataset.setdefault(report.catalog_dataset_id, []).append(
                    applied_issue
                )
            reports.append(report)

    payload: dict[str, object] = {
        "schema_version": "ge.cli-run-import-report/v1",
        "dry_run": not args.apply,
        "catalog_root": str(args.catalog_root.resolve()),
        "jobs_root": str(args.jobs_root.resolve()),
        "follow_up": args.follow_up,
        "existing_publication_evidence": existing_publication_evidence,
        "evidence_policy": evidence_policy,
        "follow_up_candidates": [
            {
                "catalog_dataset_id": candidate.catalog_dataset_id,
                "publication_dataset_id": str(candidate.publication_dataset_id),
            }
            for candidate in follow_up_candidates
        ],
        "publication_targets": [
            {
                "catalog_dataset_id": candidate.catalog_dataset_id,
                "publication_dataset_id": str(candidate.publication_dataset_id),
            }
            for candidate in (follow_up_candidates or publication_targets)
        ],
        "datasets": [asdict(report) for report in reports],
        "inventory_issues": [asdict(issue) for issue in inventory.issues],
    }
    try:
        _atomic_json_report(args.report, payload)
    except OSError as exc:
        print(f"error: cannot write report: {exc}", file=sys.stderr)
        return 2

    print(f"mode               {'apply' if args.apply else 'dry-run'}")
    print(f"datasets           {len(reports)}")
    print(f"inventory issues   {len(inventory.issues)}")
    print(
        f"attached by name   {sum(report.attached_by_name for report in reports)} runs"
    )
    print(f"skipped tasks      {sum(len(report.skipped) for report in reports)}")
    print(f"report             {args.report}")
    failed = bool(inventory.issues) or any(
        report.conflicts
        or report.quarantined
        or (
            report.candidate_runs == 0
            and any(issue.code == "task_not_published" for issue in report.skipped)
        )
        for report in reports
    )
    return 1 if failed else 0


async def _run_cost_backfill(args: argparse.Namespace) -> int:
    if args.limit is not None and args.limit <= 0:
        print("error: --limit must be positive", file=sys.stderr)
        return 2
    async with session_scope() as session:
        report = await backfill_cost_metrics(
            session,
            agent_name=args.agent,
            dry_run=args.dry_run,
            limit=args.limit,
        )
    for field in (
        "scanned",
        "would_update",
        "updated",
        "already_current",
        "preserved_existing",
        "skipped_no_cost",
        "skipped_unreadable",
    ):
        print(f"{field.replace('_', ' '):20s} {getattr(report, field)}")
    return 0


async def _run_cache_write_backfill(args: argparse.Namespace) -> int:
    """Pace a cache-write backfill and print its report.
    The fields are scanned, would-update, updated, and left-unknown."""
    if args.batch_size < 1:
        print("error: --batch-size must be positive", file=sys.stderr)
        return 2
    if args.sleep_seconds < 0:
        print("error: --sleep-seconds must be non-negative", file=sys.stderr)
        return 2
    async with session_scope() as session:
        report = await backfill_cache_write_tokens(
            session,
            batch_size=args.batch_size,
            sleep_seconds=args.sleep_seconds,
            dry_run=args.dry_run,
        )
    for field in ("scanned", "would_update", "updated", "left_unknown"):
        print(f"{field.replace('_', ' '):20s} {getattr(report, field)}")
    return 0


async def _run_campaign_viewer_repair(args: argparse.Namespace) -> int:
    """Audit or repair sparse viewers and report only campaign IDs and counts."""
    from ge_api.services.campaign_viewer_repair import (
        audit_campaign_viewers,
        repair_campaign_viewers,
    )

    if args.audit:
        async with get_sessionmaker()() as session:
            missing, extra = await audit_campaign_viewers(session)
        print(f"missing or different: {missing}; extra or different: {extra}")
        return int(bool(missing or extra))
    await repair_campaign_viewers(
        get_sessionmaker(),
        after=args.after,
        dry_run=args.dry_run,
        emit=lambda campaign_id, count: print(f"campaign {campaign_id} pairs {count}"),
    )
    return 0


async def _run_display_backfill(args: argparse.Namespace) -> int:
    """Enqueue one bounded UUID page and optionally prepare queued work serially."""
    from ge_api.services.display_preparation import (
        backfill_display_jobs,
        prepare_one_display,
    )

    if not 1 <= args.limit <= 1000:
        print("error: --limit must be between 1 and 1000", file=sys.stderr)
        return 2
    async with session_scope() as session:
        scanned, cursor = await backfill_display_jobs(
            session, kind=args.kind, after=args.after, limit=args.limit
        )
        if args.dry_run:
            await session.rollback()
    print(f"scanned {scanned} next_cursor {cursor or '-'}")
    if args.drain and not args.dry_run:
        settings = get_settings()
        storage = build_object_storage(settings)
        secrets = build_secret_store(settings)
        outputs = lane_output_storage_for(settings, storage)
        from ge_api.services.cli_evidence_storage import build_private_evidence_storage

        original = build_private_evidence_storage(settings, get_api_settings(), storage)
        prepared = 0
        while await prepare_one_display(
            get_sessionmaker(), storage, secrets, outputs, original
        ):
            prepared += 1
        print(f"prepared {prepared}")
    return 0


def _printable(value: object) -> str:
    """`value` with control characters escaped: trace tool names and reward
    dimensions come from task authors and agents, never raw to a terminal."""
    return str(value).encode("unicode_escape").decode()


async def _run_score_projection_check(args: argparse.Namespace) -> int:
    """Print every stored outcome and metric value that differs from its source rows;
    exit 1 on a difference or a queued family, so a reader switch waits for both."""
    from ge_api.services.reward_map_rescore import mapped_families, rescore_report
    from ge_api.services.score_projection import (
        families_with_runs,
        harbor_run_families,
        projection_differences,
        requeue_families,
        unknown_tool_names,
    )

    families = None
    if args.family:
        families = []
        for family in args.family:
            org, slash, name = family.partition("/")
            if not slash or not org or not name:
                print(
                    f"error: --family must be ORG/NAME, got {family}", file=sys.stderr
                )
                return 2
            families.append((org, name))
    mapped: dict[tuple[str, str], str] = {}
    async with session_scope() as session:
        # Checked before `--reward-map` narrows to mapped ones, so a typo still fails.
        if families is not None:
            known = set(
                (
                    await session.execute(
                        sa.select(Task.org, Task.name)
                        .where(sa.tuple_(Task.org, Task.name).in_(families))
                        .distinct()
                    )
                ).all()
            )
            if unknown := [
                f"{org}/{name}" for org, name in families if (org, name) not in known
            ]:
                print(f"error: no task in family {', '.join(unknown)}", file=sys.stderr)
                return 2
        if args.reward_map:
            mapped = await mapped_families(session)
            if families is not None:
                mapped = {key: mapped[key] for key in families if key in mapped}
            families = sorted(mapped)
        if args.requeue:
            targets = await families_with_runs(session, families)
        else:
            checked = (
                families if families is not None else await harbor_run_families(session)
            )
    if args.requeue:
        # One family per commit: each commit projects its family under that lock alone.
        for target in targets:
            async with session_scope() as session:
                await requeue_families(session, [target])
        print(f"requeued_families {len(targets)}")
        return 0
    # One family per transaction, so DDL waits on one family's read, not the whole run.
    deltas = await rescore_report(session_scope, mapped) if args.reward_map else []
    differences, skipped = [], 0
    # Review note: sessions are READ COMMITTED, so the old single transaction also took
    # a new snapshot per statement; reading the queue inside each family's transaction
    # keeps its skip decision current with its rows. The queue holds only pending
    # refreshes, and 3 families timed 1037 ms here against 1133 ms on main.
    for family in checked:
        async with session_scope() as session:
            found, queued = await projection_differences(session, [family])
        differences += found
        skipped += queued
    async with session_scope() as session:
        tool_gaps = await unknown_tool_names(session, families)
    for delta in deltas:
        print(
            f"reward_map {_printable(delta.key)} trials={delta.trials} "
            f"changed={delta.changed} mean={delta.mean_before}->{delta.mean_after} "
            f"solved={delta.solved_before}->{delta.solved_after}"
        )
    for difference in differences:
        print(
            f"{difference.table} {_printable(difference.key)} {difference.field}: "
            f"stored={difference.stored!r} expected={difference.expected!r}"
        )
    # A data gap, not drift: the tool counts as "other" until it has a TOOL_CLASSES row.
    for harness, tool, trials in tool_gaps:
        print(
            f"unknown_tool harness={_printable(harness)} name={_printable(tool)} "
            f"trials={trials}"
        )
    print(f"differences {len(differences)} skipped_queued_families {skipped}")
    return 1 if differences or skipped else 0


async def _backfill_trials(
    args: argparse.Namespace,
    find: Callable[[AsyncSession], Awaitable[list[UUID]]],
    make_saver: Callable[[], TrialSaver],
) -> int:
    """Run the saver *make_saver* returns over the trials *find* lists."""
    if (args.limit is not None and args.limit <= 0) or args.concurrency <= 0:
        print("error: --limit and --concurrency must be positive", file=sys.stderr)
        return 2
    async with session_scope() as session:
        trial_ids = await find(session)
    print(f"{'missing':20s} {len(trial_ids)}")
    # With nothing to save no saver is made, so no secret store is built.
    if args.dry_run or not trial_ids:
        return 0
    storage = build_object_storage(get_settings())
    outcomes = await refresh_trials(
        session_scope,
        trial_ids,
        saver=make_saver(),
        storage=storage,
        lane_output_storage=lane_output_storage_for(get_settings(), storage),
        concurrency=args.concurrency,
        report=lambda trial_id, exc: print(
            f"failed {trial_id}: {type(exc).__name__}: {exc}", file=sys.stderr
        ),
    )
    for state, count in sorted(outcomes.items()):
        print(f"{state:20s} {count}")
    return 1 if outcomes["failed"] else 0


async def _run_trace_metrics_backfill(args: argparse.Namespace) -> int:
    """Save trace metrics for finished trials whose saved copy is missing or old."""

    async def find(session: AsyncSession) -> list[UUID]:
        """The trials with no current metrics."""
        return await trials_missing_metrics(session, limit=args.limit)

    return await _backfill_trials(args, find, lambda: save_trial_metrics)


async def _run_trial_records_backfill(args: argparse.Namespace) -> int:
    """Copy finished trials with no current record, of the named saved groups if any."""

    async def find(session: AsyncSession) -> list[UUID]:
        """The trials with no current record, of the saved groups' tasks if named."""
        task_ids = (
            await saved_group_tasks(session, args.saved_group)
            if args.saved_group
            else None
        )
        return await trials_missing_records(
            session, task_ids=task_ids, limit=args.limit
        )

    def make_saver() -> TrialSaver:
        """The record saver bound to a secret store built only when saving."""
        secrets = build_secret_store(get_settings())
        return partial(save_trial_records, secrets=secrets)

    return await _backfill_trials(args, find, make_saver)


async def _run_pricing_backfill(args: argparse.Namespace) -> int:
    """Run the Harbor pricing backfill for one agent and print its report."""
    if args.limit is not None and args.limit <= 0:
        print("error: --limit must be positive", file=sys.stderr)
        return 2
    async with session_scope() as session:
        report = await backfill_harbor_pricing(
            session,
            agent_name=args.agent,
            price_map=fetch_runner_price_map(),
            dry_run=args.dry_run,
            limit=args.limit,
        )
    for field in (
        "scanned",
        "would_update",
        "updated",
        "skipped_unpriced",
        "summaries_repaired",
    ):
        print(f"{field.replace('_', ' '):20s} {getattr(report, field)}")
    return 0


async def _run_analysis_findings_backfill() -> int:
    """Project every report not yet kept as rows, and name any that cannot be read."""
    read, failures = await backfill_findings(
        get_sessionmaker(), build_object_storage(get_settings())
    )
    print(f"reports read: {read}")
    for failure in failures:
        print(f"  failed: {failure}")
    return 1 if failures else 0


async def _run_task_runtime_backfill(args: argparse.Namespace) -> int:
    if (args.limit is not None and args.limit <= 0) or args.concurrency <= 0:
        print("error: --limit and --concurrency must be positive", file=sys.stderr)
        return 2
    settings = get_settings()
    async with session_scope() as session:
        report = await backfill_task_runtime(
            session,
            build_object_storage(settings),
            limit=args.limit,
            dataset_id=args.dataset_id,
            concurrency=args.concurrency,
            force=args.force,
            after=args.after,
        )
    print(f"runtime metadata updated: {report.updated}")
    for failure in report.failures:
        print(f"  failed: {failure}")
    if report.last_task_id is not None and not report.page_exhausted:
        print(f"next page: --after {report.last_task_id}")
    return 1 if report.failures else 0


def _stage_public_score_output(path: Path, text: str, cleanup: ExitStack) -> Path:
    """Stage a local operator output with the mode of any existing regular file."""
    existing_mode = None
    with suppress(FileNotFoundError):
        existing_mode = path.lstat().st_mode
    if existing_mode is not None and S_ISDIR(existing_mode):
        raise IsADirectoryError(f"public score destination is a directory: {path}")

    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", newline="\n", dir=path.parent, delete=False
    ) as file:
        temporary = Path(file.name)
        cleanup.callback(temporary.unlink, missing_ok=True)
        file.write(text)
    if existing_mode is not None and S_ISREG(existing_mode):
        temporary.chmod(S_IMODE(existing_mode) & 0o777)
    return temporary


def _run_public_scores(args: argparse.Namespace) -> int:
    """List verified source provenance or extract local score snapshots."""
    from duckdb import Error as DuckDBError

    from ge_api.services.benchmark_public_scores import (
        extract_benchmark_public_scores,
        get_benchmark_public_score_source,
        list_benchmark_public_score_sources,
    )
    from ge_api.services.public_score_extract import extract_public_scores
    from ge_api.services.public_score_registry import (
        get_public_score_source,
        list_public_score_sources,
    )

    if args.public_scores_command in ("sources", "benchmark-sources"):
        sources = (
            list_public_score_sources()
            if args.public_scores_command == "sources"
            else list_benchmark_public_score_sources()
        )
        records = [
            {
                **asdict(spec.source()),
                "adapter_id": spec.adapter_id,
                "artifact_path_hint": spec.artifact_path_hint,
                "notes": spec.notes,
            }
            for spec in sources
        ]
        print(json.dumps(records, indent=2, sort_keys=True))
        return 0
    try:
        is_benchmark = args.public_scores_command == "extract-benchmark"
        paths = [args.input.resolve(), args.output.resolve()]
        if args.report_json is not None:
            paths.append(args.report_json.resolve())
        if len(paths) != len(set(paths)):
            raise ValueError("input, output, and report paths must be distinct")
        export = (
            extract_benchmark_public_scores(
                get_benchmark_public_score_source(args.benchmark), args.input
            )
            if is_benchmark
            else extract_public_scores(
                get_public_score_source(args.benchmark), args.input
            )
        )
        destinations = [(args.output, export.jsonl)]
        if args.report_json is not None:
            destinations.append((args.report_json, export.report_json))
        with ExitStack() as cleanup:
            staged = [
                (_stage_public_score_output(path, text, cleanup), path)
                for path, text in destinations
            ]
            for temporary, path in staged:
                temporary.replace(path)
    except (OSError, ValueError, DuckDBError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(export.report_json, end="")
    return 0


async def _run_public_scores_import(args: argparse.Namespace) -> int:
    """Validate and import public score JSONL snapshots with optional JSON report."""
    from ge_api.services.public_score_import import import_public_scores

    if args.report is not None:
        if args.input.resolve() == args.report.resolve():
            print("error: input and report paths must be distinct", file=sys.stderr)
            return 2
        if args.report.exists() and args.report.is_dir():
            print(
                f"error: public score destination is a directory: {args.report}",
                file=sys.stderr,
            )
            return 2
        if not args.report.parent.is_dir():
            print(
                f"error: report parent directory does not exist: {args.report.parent}",
                file=sys.stderr,
            )
            return 2
    try:
        async with session_scope() as session:
            report = await import_public_scores(
                session, args.input, apply=bool(args.apply)
            )
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    rendered = json.dumps(report.as_json(), indent=2, sort_keys=True) + "\n"
    print(rendered, end="")
    if args.report is not None:
        try:
            with ExitStack() as cleanup:
                temporary = _stage_public_score_output(args.report, rendered, cleanup)
                temporary.replace(args.report)
        except OSError as exc:
            print(
                f"error: failed to write report after import completed: {exc}",
                file=sys.stderr,
            )
            return 2
    return 1 if report.failed else 0


async def _run_search_metrics(args: argparse.Namespace) -> int:
    """Roll up audience-separated task and benchmark search metrics."""
    apply = bool(args.apply)
    try:
        async with session_scope() as session:
            report = await rollup_search_metrics(
                session,
                apply=apply,
                benchmark=args.benchmark,
            )
            if not apply:
                await session.rollback()
    except RollupBenchmarkNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report.as_json(), indent=2, sort_keys=True))
    return 0


async def _run_task_metadata_import(args: argparse.Namespace) -> int:
    """Import the JSONL at --input and print the report."""
    if args.concurrency <= 0:
        print("error: --concurrency must be positive", file=sys.stderr)
        return 2
    generator = None
    if args.generator is not None:
        try:
            generator = json.loads(args.generator)
        except json.JSONDecodeError:
            generator = None
        if not isinstance(generator, dict) or not generator:
            print("error: --generator must be a non-empty JSON object", file=sys.stderr)
            return 2
    async with session_scope() as session:
        report = await import_task_metadata(
            session,
            build_object_storage(get_settings()),
            args.input,
            apply=args.apply,
            concurrency=args.concurrency,
            default_generator=generator,
        )
    document = report.as_json()
    if args.report_json is not None:
        args.report_json.write_text(json.dumps(document, indent=2), encoding="utf-8")
    print(json.dumps(document, indent=2))
    return 1 if report.failed else 0


async def _run_task_search_mcps_backfill(args: argparse.Namespace) -> int:
    """Refresh the sparse projection and report how many documents were scanned."""
    if args.batch_size <= 0:
        print("error: --batch-size must be positive", file=sys.stderr)
        return 2
    async with session_scope() as session:
        scanned = await backfill_task_search_mcps(session, batch_size=args.batch_size)
    print(json.dumps({"scanned": scanned}))
    return 0


async def _run_restore_layered(args: argparse.Namespace) -> int:
    settings = get_settings()
    async with session_scope() as session:
        report = await restore_layered_bundles(
            session,
            build_object_storage(settings),
            archive_digests=args.archive_digest,
            dry_run=args.dry_run,
        )
    print(f"tarball bundles: {len(report.tarballs)}")
    for old, new in report.restored.items():
        print(f"  restored {old} -> {new}")
    for failure in report.failures:
        print(f"  failed: {failure}")
    return 1 if report.failures else 0


def _admin_trial_resolver(
    user_id: str, *, secrets: SecretStore | None = None
) -> Resolve:
    """Read trials' artifacts as an admin with every store the API serves them from,
    each in its own session: resolving closes it before object I/O."""
    settings = get_settings()
    storage = build_object_storage(settings)
    original = build_private_evidence_storage(settings, get_api_settings(), storage)
    lane_outputs = lane_output_storage_for(settings, storage)

    async def resolve(trial_id: UUID) -> ResolvedTrialArtifacts | None:
        """The trial's artifacts, as an admin backfill sees them; with *secrets*, masked
        by the run's exact credentials or refused when they cannot be built."""
        async with session_scope() as session:
            return await resolve_trial_artifacts(
                session,
                Principal(user_id=user_id, role=Role.ADMIN),
                trial_id,
                storage=storage,
                original_storage=original,
                lane_output_storage=lane_outputs,
                secrets=secrets,
            )

    return resolve


async def _run_verifier_details_backfill(args: argparse.Namespace) -> int:
    """451: read retained trees exactly as the trial page does, as an admin."""
    if args.limit is not None and args.limit <= 0:
        print("error: --limit must be positive", file=sys.stderr)
        return 2
    resolve = _admin_trial_resolver(
        "verifier-details-backfill", secrets=build_secret_store(get_settings())
    )
    async with session_scope() as session:
        report = await backfill_verifier_details(
            session,
            resolve,
            task_bundle_root=get_settings().bundle_root,
            task_storage=build_object_storage(get_settings()),
            job_id=args.job_id,
            limit=args.limit,
            after=args.after,
            dry_run=args.dry_run,
        )
    verb = "would backfill" if args.dry_run else "backfilled"
    print(
        f"verifier details: considered={report.considered} "
        f"{verb}={len(report.backfilled_trial_ids)} "
        f"skipped={len(report.skipped_trial_ids)} "
        f"failed={len(report.failed_trial_ids)}"
    )
    for trial_id in report.backfilled_trial_ids[:50]:
        print(f"  {trial_id}")
    for trial_id in report.failed_trial_ids[:50]:
        print(f"  failed: {trial_id}")
    if report.last_trial_id is not None and not report.page_exhausted:
        print(f"next page: --after {report.last_trial_id}")
    return 1 if report.failed_trial_ids else 0


async def _run_reasoning_effort_backfill(args: argparse.Namespace) -> int:
    """Store each default trial's levels (its logs', its source's, else its route's),
    then mark the pages that show a default effort once every trial is read."""
    if (args.limit is not None and args.limit <= 0) or args.concurrency <= 0:
        print("error: --limit and --concurrency must be positive", file=sys.stderr)
        return 2
    resolve = _admin_trial_resolver("backfill-reasoning-efforts")
    async with session_scope() as session:
        report = await backfill_reasoning_efforts(
            session,
            resolve,
            limit=args.limit,
            after=args.after,
            dry_run=args.dry_run,
            concurrency=args.concurrency,
        )
    verb = "would store" if args.dry_run else "stored"
    print(
        f"reasoning efforts: considered={report.considered} "
        f"{verb}={len(report.found)} none_stated={len(report.none_stated)} "
        f"unreadable={len(report.unreadable)} failed={len(report.failed)}"
    )
    for trial_id in report.failed[:50]:
        print(f"  failed: {trial_id}")
    if not report.page_exhausted:
        print(f"next page: --after {report.last_trial_id}")
    elif not args.dry_run:
        marked = await mark_default_effort_pages(get_sessionmaker())
        print(f"pages marked for rebuild: {marked}")
    return 1 if report.failed else 0


async def _run_docker_output_backfill(args: argparse.Namespace) -> int:
    """457: a docker job whose worker never shipped its folder to the bucket,
    or (`--remove-shipped`) one whose shipped folder is safe to free."""
    if args.limit is not None and args.limit <= 0:
        print("error: --limit must be positive", file=sys.stderr)
        return 2
    settings = get_settings()
    storage = build_object_storage(settings)
    if args.remove_shipped:
        async with session_scope() as session:
            removal = await remove_shipped_docker_run_outputs(
                session,
                storage,
                job_id=args.job_id,
                limit=args.limit,
                dry_run=args.dry_run,
            )
        verb = "would remove" if args.dry_run else "removed"
        print(
            f"docker output: considered={removal.considered} "
            f"{verb}={len(removal.removed_job_ids)} "
            f"bytes_freed={removal.bytes_freed} "
            f"skipped={len(removal.skipped_job_ids)}"
        )
        for job_id in removal.removed_job_ids:
            print(f"  {job_id}")
        return 0
    async with session_scope() as session:
        report = await backfill_docker_run_outputs(
            session,
            storage,
            job_id=args.job_id,
            limit=args.limit,
            dry_run=args.dry_run,
        )
    verb = "would upload" if args.dry_run else "uploaded"
    print(
        f"docker output: considered={report.considered} "
        f"{verb}={len(report.uploaded_job_ids)} "
        f"skipped={len(report.skipped_job_ids)} "
        f"failed={len(report.failed_job_ids)}"
    )
    for job_id in report.uploaded_job_ids:
        print(f"  {job_id}")
    for job_id in report.failed_job_ids:
        print(f"  failed: {job_id}")
    return 1 if report.failed_job_ids else 0


async def _run_storage_sync(args: argparse.Namespace) -> int:
    """Exits 1 while a digest is corrupt, lost or mismatched; clean is the proof."""
    if not args.from_root.is_dir():
        print(f"error: {args.from_root} is not a directory", file=sys.stderr)
        return 2
    settings = get_settings()
    target = build_object_storage(settings)
    # A remote lane's tree lives in its own bucket; only a referenced sweep asks.
    elsewhere = (
        [
            store
            async for name, store in configured_content_stores(settings, target)
            if name != "default" and not name.startswith("protected:")
        ]
        if args.referenced_only
        else []
    )
    async with session_scope() as session:
        report = await sync_storage(
            session,
            LocalFileStorage(args.from_root.resolve()),
            target,
            referenced_only=args.referenced_only,
            dry_run=args.dry_run,
            elsewhere=elsewhere,
        )
    verb = "would copy" if args.dry_run else "copied"
    print(
        f"storage sync: scanned={report.scanned} present={report.present} "
        f"{verb}={len(report.copied)} corrupt={len(report.corrupt)} "
        f"lost={len(report.lost)} mismatched={len(report.mismatched)}"
    )
    for label, digests in (
        ("corrupt", report.corrupt),
        ("lost", report.lost),
        ("mismatched", report.mismatched),
    ):
        for digest in digests:
            print(f"  {label} {digest}")
    return 1 if report.corrupt or report.lost or report.mismatched else 0


async def _run_retag_deployment(args: argparse.Namespace) -> int:
    """Hand a stopped stack's job rows and plugin runs to the stack replacing it."""
    try:
        async with session_scope() as session:
            report = await retag_job_deployment(
                session, source=args.source, target=args.target, dry_run=args.dry_run
            )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    verb = "would move" if args.dry_run else "moved"
    print(
        f"deployment {args.source} -> {args.target}: {verb} rows={report.rows} "
        f"analyses={report.analyses} active={report.active}"
    )
    return 0


async def _run_content_store_sweep(args: argparse.Namespace) -> int:
    """Report trees, or reclaim them during operator-confirmed storage maintenance."""
    if args.delete and not args.writers_stopped:
        print("error: --delete requires --writers-stopped; see --help", file=sys.stderr)
        return 2
    if args.limit is not None and args.limit <= 0:
        print("error: --limit must be positive", file=sys.stderr)
        return 2
    settings = get_settings()
    default_storage = build_object_storage(settings)
    verb = "deleted" if args.delete else "would delete"
    async with session_scope() as session:
        async for name, storage in configured_content_stores(settings, default_storage):
            try:
                report = await sweep_content_store(
                    session,
                    storage,
                    store=name,
                    limit=args.limit,
                    delete=args.delete,
                    writers_stopped=args.writers_stopped,
                )
            except SweepRefused as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 1
            reclaim = (
                (len(report.deleted), report.deleted_bytes)
                if args.delete
                else (report.from_purged_runs, report.from_purged_runs_bytes)
            )
            print(
                f"{name}: scanned={report.scanned} ({report.scanned_bytes} bytes) "
                f"referenced={report.referenced} "
                f"from_purged_runs={report.from_purged_runs} "
                f"({report.from_purged_runs_bytes} bytes) "
                f"unknown={report.unknown} ({report.unknown_bytes} bytes) "
                f"{verb}={reclaim[0]} ({reclaim[1]} bytes)"
                + (" [truncated by --limit; roots kept]" if report.truncated else "")
            )
            for item in report.samples:
                kind = "from a purged run" if item.from_purged_run else "unknown"
                print(f"  {kind}: {item.digest} ({item.size_bytes} bytes)")
    return 0


async def _demote_failed_jobs(
    job_ids: list[UUID], *, dry_run: bool, job_id: UUID | None = None
) -> None:
    """Fail the jobs a backfill left with no counted attempt, plus *job_id*'s (or all)
    left by an interrupted run, after its commit; a dry run writes nothing."""
    if dry_run:
        return
    # The stranded sweep lies outside any page, so it ignores `--limit` and `--after`
    # and only `--job-id` scopes it.
    async with session_scope() as session:
        stranded = await jobs_with_stored_failures(session, job_id)
        demoted = await demote_failed_jobs(session, {*job_ids, *stranded})
    if demoted:
        print(f"jobs failed with their attempts: {len(demoted)}")
    for identifier in demoted:
        print(f"  demoted_job: {identifier}")


async def _run_soft_refusal_backfill(args: argparse.Namespace) -> int:
    """`attempt-outcome-backfill --include-soft-refusals`, run alone because it pages
    its own candidates; exits 1 when a candidate could not be read or repaired."""
    others = [
        name
        for name, value in vars(args).items()
        if name.startswith("include_") and name != "include_soft_refusals" and value
    ]
    if others:
        print(
            "error: --include-soft-refusals runs alone; run the other passes apart",
            file=sys.stderr,
        )
        return 2
    async with session_scope() as session:
        report = await backfill_soft_refusals(
            session,
            _admin_trial_resolver("attempt-outcome-backfill"),
            job_id=args.job_id,
            limit=args.limit,
            after=args.after,
            dry_run=args.dry_run,
        )
    verb = "would repair" if args.dry_run else "repaired"
    print(
        f"soft refusals: {verb}={len(report.repaired)} "
        f"failed={len(report.failed_trial_ids)}"
    )
    for row in report.repaired:
        print(
            f"  soft_refusal: {row.trial_id} task={row.task_name} "
            f"requested={row.requested_model} "
            f"filed={row.filed_under}->{row.filed_after} "
            f"reward={row.reward_before}->0"
        )
    for trial_id in report.failed_trial_ids:
        print(f"  soft_refusal_failed: {trial_id}")
    if report.last_trial_id is not None and not report.page_exhausted:
        print(f"next page: --after {report.last_trial_id}")
    return 1 if report.failed_trial_ids else 0


async def _run_attempt_outcome_backfill(args: argparse.Namespace) -> int:
    """The `attempt-outcome-backfill` command: report, and apply unless dry run."""
    if args.limit is not None and args.limit <= 0:
        print("error: --limit must be positive", file=sys.stderr)
        return 2
    if args.include_soft_refusals:
        return await _run_soft_refusal_backfill(args)
    if args.include_grader_refusals and (args.limit is not None or args.after):
        print(
            "error: --include-grader-refusals reads every candidate; scope it with "
            "--job-id, not --limit or --after",
            file=sys.stderr,
        )
        return 2
    # Review (1545): score reasons and grader refusals read stored trees, so each is
    # its own flag and the default agent-failure pass stays database-only.
    resolve = (
        _admin_trial_resolver("attempt-outcome-backfill")
        if args.include_score_reasons or args.include_grader_refusals
        else None
    )
    verb = "would reclassify" if args.dry_run else "reclassified"
    refusals = GraderRefusalBackfillReport()
    if args.include_grader_refusals:
        # First, so the graded-timeout pass never promotes a job on a refused grade.
        async with session_scope() as session:
            refusals = await backfill_grader_refusals(
                session,
                # With the secret store: a stored reason is masked by exact value.
                _admin_trial_resolver(
                    "attempt-outcome-backfill",
                    secrets=build_secret_store(get_settings()),
                ),
                task_bundle_root=get_settings().bundle_root,
                job_id=args.job_id,
                dry_run=args.dry_run,
                task_storage=build_object_storage(get_settings()),
            )
        await _demote_failed_jobs(
            refusals.failed_job_ids, dry_run=args.dry_run, job_id=args.job_id
        )
        print(
            f"grader refusals: {verb}={len(refusals.refused)} "
            f"failed={len(refusals.failed_trial_ids)}"
        )
        for trial_id in refusals.refused:
            print(f"  grader_refusal: {trial_id}")
        for trial_id in refusals.failed_trial_ids:
            print(f"  grader_refusal_failed: {trial_id}")
        if refusals.failed_trial_ids:
            # An unread candidate may be a refusal whose job the timeout pass must not
            # promote, so stop here; rerunning the command resumes the refusal pass.
            return 1
    async with (
        session_scope() as session,
        preview_grader_refusals(session, refusals.refused if args.dry_run else {}),
    ):
        report = await backfill_attempt_outcomes(
            session,
            resolve=resolve,
            limit=args.limit,
            job_id=args.job_id,
            dry_run=args.dry_run,
            after=args.after,
            include_score_reasons=args.include_score_reasons,
            include_graded_timeouts=args.include_graded_timeouts,
            include_stored_failures=args.include_stored_failures,
        )
    await _demote_failed_jobs(
        report.failed_job_ids, dry_run=args.dry_run, job_id=args.job_id
    )
    print(
        f"attempt outcomes: considered={report.considered} {verb}="
        f"{report.reclassified} rewards_errored={report.rewards_errored} "
        f"no_answer={len(report.no_answer_trial_ids)} "
        f"refusal={len(report.refusal_trial_ids)} "
        f"graded_agent_errors={len(report.graded_agent_error_trial_ids)} "
        f"rescored_agent_exits={len(report.rescored_agent_exit_trial_ids)} "
        f"repaired_jobs={len(report.repaired_job_ids)}"
    )
    for trial_id in report.graded_agent_error_trial_ids:
        print(f"  graded_agent_error: {trial_id}")
    for trial_id in report.rescored_agent_exit_trial_ids:
        print(f"  rescored_agent_exit: {trial_id}")
    for identifier in report.repaired_job_ids:
        print(f"  repaired_job: {identifier}")
    for trial_id in report.reclassified_trial_ids:
        print(f"  {trial_id}")
    for trial_id in report.replacement_trial_ids:
        print(f"  replacement: {trial_id}")
    for trial_id in report.no_answer_trial_ids:
        print(f"  no_answer: {trial_id}")
    for trial_id in report.refusal_trial_ids:
        print(f"  refusal: {trial_id}")
    if report.last_trial_id is not None and not report.page_exhausted:
        print(f"next page: --after {report.last_trial_id}")
    rescored = [
        *report.graded_agent_error_trial_ids,
        *report.rescored_agent_exit_trial_ids,
    ]
    if args.dry_run or not rescored:
        return 0
    # Ingest deleted these attempts' criteria when it failed them; read them back.
    async with session_scope() as session:
        criteria = await backfill_verifier_details(
            session,
            _admin_trial_resolver(
                "attempt-outcome-backfill", secrets=build_secret_store(get_settings())
            ),
            task_bundle_root=get_settings().bundle_root,
            task_storage=build_object_storage(get_settings()),
            trial_ids=rescored,
        )
    print(
        f"criteria_restored={len(criteria.backfilled_trial_ids)} "
        f"failed={len(criteria.failed_trial_ids)}"
    )
    for trial_id in criteria.failed_trial_ids:
        print(f"  criteria_failed: {trial_id}")
    return 1 if criteria.failed_trial_ids else 0


async def _run_evaluation_config_backfill(args: argparse.Namespace) -> int:
    if args.limit is not None and args.limit <= 0:
        print("error: --limit must be positive", file=sys.stderr)
        return 2
    async with session_scope() as session:
        report = await backfill_evaluation_configs(
            session,
            limit=args.limit,
            job_id=args.job_id,
            dry_run=args.dry_run,
            after=args.after,
        )
    verb = "would project" if args.dry_run else "projected"
    print(
        f"evaluation configs: considered={report.considered} "
        f"{verb}={report.projected} unresolved={report.unresolved} "
        f"raced={report.raced}"
    )
    for reason, count in sorted(report.unresolved_reasons.items()):
        print(f"  unresolved because {reason}: {count}")
    for trial_id in report.unresolved_trial_ids[:50]:
        print(f"  unresolved: {trial_id}")
    for trial_id in report.raced_trial_ids[:50]:
        print(f"  raced: {trial_id}")
    if report.last_trial_id is not None and not report.page_exhausted:
        print(f"next page: --after {report.last_trial_id}")
    return 0


def _validate_gate_batch(
    args: argparse.Namespace,
) -> tuple[UUID | None, UUID | None, dict[str, str]]:
    if args.limit is None or args.limit <= 0:
        raise ValueError("--all requires a positive --limit")
    if args.include_oracle:
        if (
            args.max_oracle_usd is None
            or not math.isfinite(args.max_oracle_usd)
            or args.max_oracle_usd <= 0
        ):
            raise ValueError("--include-oracle requires a positive --max-oracle-usd")
        if not math.isfinite(args.estimated_usd) or args.estimated_usd <= 0:
            raise ValueError("--include-oracle requires a positive --estimated-usd")
    elif args.max_oracle_usd is not None:
        raise ValueError("--max-oracle-usd requires --include-oracle")
    agent = UUID(args.credential_id) if args.credential_id else None
    judge = UUID(args.judge_credential_id) if args.judge_credential_id else None
    return agent, judge, _parse_env(args.env)


def _enforce_gate_batch_cap(candidate_count: int, args: argparse.Namespace) -> None:
    if not args.include_oracle:
        return
    worst_case = candidate_count * args.estimated_usd
    if worst_case > args.max_oracle_usd:
        safe = math.floor(args.max_oracle_usd / args.estimated_usd)
        raise ValueError(
            f"{candidate_count} candidates could cost ${worst_case:.2f}; "
            f"cap is ${args.max_oracle_usd:.2f}; use --limit {safe} or lower"
        )


def _validate_gate_single(args: argparse.Namespace) -> tuple[bool, float]:
    """Return the explicit oracle authorization and effective stored estimate."""
    if not args.include_oracle:
        if args.max_oracle_usd is not None:
            raise ValueError("--max-oracle-usd requires --include-oracle")
        return False, 0.0
    if (
        args.max_oracle_usd is None
        or not math.isfinite(args.max_oracle_usd)
        or args.max_oracle_usd <= 0
    ):
        raise ValueError("--include-oracle requires a positive --max-oracle-usd")
    if not math.isfinite(args.estimated_usd) or args.estimated_usd <= 0:
        raise ValueError("--include-oracle requires a positive --estimated-usd")
    _enforce_gate_batch_cap(1, args)
    return True, args.estimated_usd


def _nop_complete(gate: ValidityGateResult | None) -> bool:
    return bool(
        gate is not None
        and gate.checked_at is None
        and gate.nop_reward == 0.0
        and gate.nop_exceptions == 0
        and gate.oracle_reward is None
        and gate.oracle_exceptions is None
        and gate.gate_error is None
    )


async def _run_gate_all(args: argparse.Namespace) -> int:
    """Queue the nop rung for every task that has never been checked.

    This command populates the authoritative `validity_gate_results` rows the
    UI reads directly. `GateOutcome` is computed server-side; clients never
    reconstruct it from trial evidence.

    Only the free rung is authorized by default. Paid oracle chaining requires
    `--include-oracle`, a positive estimate, and an invocation cap checked
    against every candidate before the first insert.

    Queues only -- a worker has to be running for any of it to happen. Printing
    a count of queued jobs and calling the corpus gated would be the same class
    of overclaim as a digest report saying 480 checks when 24 ran.
    """
    try:
        credential_id, judge_credential_id, env = _validate_gate_batch(args)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    settings = get_settings()
    queued = refused = active = awaiting_oracle = 0
    async with session_scope() as session:
        principal = await _ensure_user(session, args.as_user)
        active_ladder = sa.exists(
            sa.select(1)
            .select_from(ValidityGateRun)
            .join(JobSubmission, JobSubmission.job_id == ValidityGateRun.job_id)
            .where(
                ValidityGateRun.task_id == Task.task_id,
                JobSubmission.status.in_((RunStatus.PENDING, RunStatus.RUNNING)),
            )
        )
        resumable_nop = sa.and_(
            ValidityGateResult.task_id.is_not(None),
            ValidityGateResult.checked_at.is_(None),
            ValidityGateResult.nop_reward == 0.0,
            ValidityGateResult.nop_exceptions == 0,
            ValidityGateResult.oracle_reward.is_(None),
            ValidityGateResult.oracle_exceptions.is_(None),
            ValidityGateResult.gate_error.is_(None),
        )
        base = (
            sa.select(Task, ValidityGateResult)
            .outerjoin(ValidityGateResult, ValidityGateResult.task_id == Task.task_id)
            .where(ValidityGateResult.checked_at.is_(None))
        )
        if args.org:
            base = base.where(Task.org == args.org)
        if args.original_only:
            base = base.where(Task.forked_from_digest.is_(None))
        active = int(
            (
                await session.execute(
                    sa.select(sa.func.count()).select_from(
                        base.where(active_ladder).subquery()
                    )
                )
            ).scalar_one()
        )
        if not args.include_oracle:
            awaiting_oracle = int(
                (
                    await session.execute(
                        sa.select(sa.func.count()).select_from(
                            base.where(resumable_nop, ~active_ladder).subquery()
                        )
                    )
                ).scalar_one()
            )
            base = base.where(resumable_nop.is_not(True))
        rows = list(
            (
                await session.execute(
                    base.where(~active_ladder)
                    .order_by(Task.org, Task.name)
                    .limit(args.limit)
                    .with_for_update(of=Task, skip_locked=True)
                )
            ).all()
        )
        try:
            _enforce_gate_batch_cap(len(rows), args)
        except ValueError as exc:
            await session.rollback()
            print(f"error: {exc}", file=sys.stderr)
            return 2
        meter = build_cost_meter(settings)
        cached_storage: ObjectStorage | None = None

        def _gate_storage() -> ObjectStorage:
            """Construct object storage once only when a judge read is needed."""
            nonlocal cached_storage
            if cached_storage is None:
                cached_storage = build_object_storage(settings)
            return cached_storage

        for task, gate in rows:
            try:
                rung = (
                    GateRung.ORACLE
                    if args.include_oracle and _nop_complete(gate)
                    else GateRung.NOP
                )
                requires_judge = await gate_requires_judge(
                    _gate_storage,
                    task.archive_digest,
                    env=env,
                    judge_credential_id=judge_credential_id,
                )
                result = await enqueue_gate_run_idempotent(
                    session,
                    task,
                    meter=meter,
                    submitted_by=principal.user_id,
                    estimated_usd=args.estimated_usd if args.include_oracle else 0.0,
                    environment=settings.runner.environment.value,
                    credential_id=credential_id,
                    judge_credential_id=judge_credential_id,
                    env=env,
                    oracle_authorized=args.include_oracle,
                    rung=rung,
                    requires_judge=requires_judge,
                )
                if result.created:
                    queued += 1
                else:
                    active += 1
            except (
                GateRunRefused,
                SpendRefused,
                TaskStorageUnreachable,
                *CREDENTIAL_ERRORS,
            ) as exc:
                # One task's refusal is not the run's. A corpus where some
                # bundles are missing should gate the rest, and say how many it
                # could not.
                refused += 1
                print(f"  refused {task.name}: {exc}", file=sys.stderr)

    print(f"queued  {queued} gate rungs")
    if refused:
        print(f"refused {refused}")
    if active:
        print(f"active  {active} ladders skipped or reused")
    if awaiting_oracle:
        print(f"awaiting {awaiting_oracle} paid oracle authorizations")
    print("a worker must be running for these to execute")
    return 0 if queued or active or awaiting_oracle else 1


async def _run_gate(args: argparse.Namespace) -> int:
    """`ge-api gate`: run the gate ladder for one task, or every task with --all."""
    if args.all:
        return await _run_gate_all(args)
    if not args.task_id:
        print("error: give a task_id, or --all", file=sys.stderr)
        return 2
    try:
        oracle_authorized, estimated_usd = _validate_gate_single(args)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    settings = get_settings()
    async with session_scope() as session:
        principal = await _ensure_user(session, args.as_user)
        task = await session.get(Task, UUID(args.task_id))
        if task is None:
            # `_ensure_user` has already added and flushed a user row, and a
            # bare `return` from inside `session_scope` is a *success* exit that
            # commits it -- so a mistyped task id durably created an account.
            # Same reasoning as the refusal handlers below: an error path must
            # undo its writes, not merely stop adding to them.
            await session.rollback()
            print(f"error: no task {args.task_id}", file=sys.stderr)
            return 2
        try:
            gate_env = _parse_env(args.env)
            judge_cred = (
                UUID(args.judge_credential_id) if args.judge_credential_id else None
            )
            requires_judge = await gate_requires_judge(
                lambda: build_object_storage(settings),
                task.archive_digest,
                env=gate_env,
                judge_credential_id=judge_cred,
            )
            enqueue = await enqueue_gate_run_idempotent(
                session,
                task,
                meter=build_cost_meter(settings),
                submitted_by=principal.user_id,
                estimated_usd=estimated_usd,
                environment=settings.runner.environment.value,
                credential_id=UUID(args.credential_id) if args.credential_id else None,
                judge_credential_id=judge_cred,
                env=gate_env,
                oracle_authorized=oracle_authorized,
                requires_judge=requires_judge,
            )
            job = enqueue.job
        except (
            ValueError,
            GateRunRefused,
            SpendRefused,
            TaskStorageUnreachable,
            *CREDENTIAL_ERRORS,
        ) as exc:
            # Roll back explicitly. `session_scope` is commit-on-success, and a
            # bare `return` from inside `async with` is a *success* exit --
            # `__aexit__(None, None, None)` runs the commit. So printing a
            # refusal and returning would durably queue the very job we just
            # refused: `enqueue_gate_run` adds and flushes the JobSubmission
            # before the refusal is raised, a worker claims it, and it launches
            # with none of the env that was rejected. The refusal has to undo
            # the write, not merely stop describing it.
            await session.rollback()
            print(f"error: {exc}", file=sys.stderr)
            return 2

    print(f"{'queued' if enqueue.created else 'reused'} gate run   {job.job_id}")
    print(f"task              {task.qualified_name} v{task.version} ({task.task_id})")
    print(f"digest            {task.digest}")
    bound = {b.role.value: b.credential_id for b in job.credentials}
    print(f"credentials       {bound or 'none (unattributed)'}")
    selectors = safe_job_env_selectors({row.name: row.value for row in job.env})
    print(f"selectors         {selectors or 'none'}")
    print(f"estimated         ${estimated_usd:.2f}")
    print("\nrun a worker to execute it: uv run python -m ge_worker.main")
    return 0


async def _run_job_submit(args: argparse.Namespace) -> int:
    """`ge-api job submit`: queue a run of the given task for each target."""
    settings = get_settings()
    api_settings = get_api_settings()
    if args.targets and (args.agents or args.models):
        print(
            "error: --target cannot be combined with --agent or --model",
            file=sys.stderr,
        )
        return 2
    try:
        targets = tuple(_parse_model_target(value) for value in (args.targets or ()))
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    agents = [] if targets else (args.agents or [NOP_AGENT])
    secrets = build_secret_store(settings)
    async with session_scope() as session:
        principal = await _ensure_user(session, args.as_user)
        task = await session.get(Task, UUID(args.task_id))
        if task is None:
            # `_ensure_user` has already added and flushed a user row, and a
            # bare `return` from inside `session_scope` is a *success* exit that
            # commits it -- so a mistyped task id durably created an account.
            # Same reasoning as the refusal handlers below: an error path must
            # undo its writes, not merely stop adding to them.
            await session.rollback()
            print(f"error: no task {args.task_id}", file=sys.stderr)
            return 2
        try:
            require_stored_archive(task)
            environment, environment_kwargs = await resolve_sandbox(
                SandboxSelection(
                    provider=args.sandbox,
                    project_id=args.project,
                    region=args.region,
                    machine_type=args.machine_type,
                ),
                settings=settings,
                storage=build_object_storage(settings),
                task=task,
                session=session,
            )
            harness_versions = await freeze_launch_versions(
                session,
                targets=[target.harness for target in targets],
                agents=agents,
                requested={},
                enabled=settings.harness_versions_enabled,
                refusal=JobSubmissionRefused,
            )
            job = await submit_task_job(
                session,
                task,
                meter=build_cost_meter(settings),
                model_catalogs=api_settings.credential_model_catalogs,
                agents=agents,
                targets=targets,
                model_gateway=build_model_gateway(settings, secrets),
                # The CLI validates against the same live catalogs the API
                # does — omitting this refused every CLI run (Devin, PR 103).
                catalogs=build_model_catalog_service(
                    build_model_gateway(settings, secrets),
                    secret_store=secrets,
                    catalog_refresh_seconds=api_settings.catalog_refresh_seconds,
                    catalog_keys=resolved_catalog_keys(api_settings),
                ),
                credential_id=UUID(args.credential_id) if args.credential_id else None,
                judge_credential_id=(
                    UUID(args.judge_credential_id) if args.judge_credential_id else None
                ),
                env=_parse_env(args.env),
                models=args.models,
                agent_options=(
                    {EFFORT_OPTION: args.reasoning_effort}
                    if args.reasoning_effort
                    else None
                ),
                n_attempts=args.n_attempts,
                submitted_by=principal.user_id,
                may_spend_owner_keys=False,
                estimated_usd=args.estimated_usd,
                environment=environment,
                environment_kwargs=environment_kwargs,
                estimated_tokens_per_trial=api_settings.job_estimated_tokens_per_trial,
                blended_usd_per_million_tokens=(
                    api_settings.job_blended_usd_per_million_tokens
                ),
                harness_versions=harness_versions,
                picked_harnesses=frozenset(),
                task_continuation=await read_task_continuation(
                    build_object_storage(settings), task.archive_digest
                ),
                skill_overlay=await launch_overlay_record(
                    session, principal, args.skill_overlay
                ),
            )
        except (
            ValueError,
            JobSubmissionRefused,
            SkillOverlayNotFound,
            SpendRefused,
            TaskStorageUnreachable,
            *CREDENTIAL_ERRORS,
        ) as exc:
            # See the gate handler above: a bare `return` inside `session_scope`
            # commits, so a printed refusal would still queue the job.
            await session.rollback()
            print(f"error: {exc}", file=sys.stderr)
            return 2

    print(f"queued job        {job.job_id}")
    print(f"task              {task.qualified_name} v{task.version} ({task.task_id})")
    print(f"digest            {task.digest}")
    if targets:
        print(
            "targets           "
            + ", ".join(
                f"{target.harness}={target.provider_model_id}" for target in targets
            )
        )
    else:
        print(f"agents            {', '.join(agents)}")
    if args.models:
        print(f"models            {', '.join(args.models)}")
    selectors = safe_job_env_selectors({row.name: row.value for row in job.env})
    print(f"selectors         {selectors or 'none'}")
    print(f"estimated         ${(job.estimated_usd or 0.0):.2f}")
    print("\nrun a worker to execute it: uv run python -m ge_worker.main")
    return 0


async def _run_fork(args: argparse.Namespace) -> int:
    settings = get_settings()
    async with session_scope() as session:
        hosted = fork_admission_bound()
        if hosted:
            principal = await DatabasePrincipalRepository.read_principal(
                session, args.as_user
            )
            if principal is None:
                print(f"error: no signable user {args.as_user}", file=sys.stderr)
                return 2
        else:
            # Unbound public dev keeps its legacy admin creation and no runnable check.
            principal = await _ensure_user(session, args.as_user)
        parent = await session.get(Task, UUID(args.task_id))
        if parent is None:
            print(f"error: no task {args.task_id}", file=sys.stderr)
            return 2
        resolved_org = args.org
        if hosted:
            try:
                resolved_org = args.org or await fork_org(
                    session, principal.user_id, parent.org
                )
                # Match deletion and fork_for_user: identities precede task rows,
                # then benchmarks, so a concurrent delete cannot invert the order.
                await lock_task_identities(
                    session,
                    [(parent.org, parent.name), (resolved_org, args.name)],
                )
                parents = await lock_fork_sources(session, principal, [parent.task_id])
            except ForkSourceMissing:
                print(f"error: no forkable task {args.task_id}", file=sys.stderr)
                return 2
            parent = parents[parent.task_id]
        try:
            organization_id = await admit_fork(session, user_id=principal.user_id)
            result = await fork_task(
                session,
                build_object_storage(settings),
                principal,
                parent,
                name=args.name,
                org=resolved_org,
                organization_id=organization_id,
            )
        except SpendRefused as exc:
            await session.rollback()
            print(f"error: {exc}", file=sys.stderr)
            return 2
        except (ForkRefused, BundleError) as exc:
            await session.rollback()
            print(f"error: {exc}", file=sys.stderr)
            return 2
        fork = result.task

    print(f"forked            {parent.qualified_name} v{parent.version}")
    print(f"parent digest     {parent.digest}")
    print(f"fork              {fork.qualified_name} v{fork.version} ({fork.task_id})")
    print(f"fork digest       {result.digest}")
    print(f"archive digest    {result.archive_digest}")
    print(f"visibility        {fork.visibility.value}")
    print(f"provenance        {fork.provenance.value}")
    print(f"created           {result.created}")
    return 0


async def _run_credentials_import(args: argparse.Namespace) -> int:
    """Seed the vault from what is already on this machine.

    Prints one line per credential and **never a secret value** -- provider,
    kind, label, status, and the same non-reversible hint the settings page
    shows. That is what makes the output safe to paste into a ticket, which is
    the whole reason an operator runs this with `--dry-run` first.
    """
    settings = get_settings()
    args.as_user = args.as_user or settings.secrets.default_user_id
    store = build_secret_store(settings)
    async with session_scope() as session:
        # The vault hangs off a real `users` row (a foreign key, per SPEC 7.1
        # category B), and on a fresh checkout the dev principal exists only as
        # a fixture in `ge_core`. Creating it here is what makes the import work
        # on first run rather than failing on an integrity error nobody expects
        # from a command that reads files.
        await _ensure_user(session, args.as_user)
        report = await import_credentials(
            session,
            store,
            user_id=args.as_user,
            salt=settings.secrets.fingerprint_salt,
            include_env=args.include_env,
            dry_run=args.dry_run,
        )

    if not report.outcomes:
        print("no importable credentials found on this machine")
        print(
            f"looked in: the login keychain, {CLAUDE_CREDENTIALS_FILE}, "
            f"{CODEX_AUTH_FILE}, {CODEX_KEY_FILE} (API key only)"
        )
        return 1

    print(f"user               {args.as_user}")
    print(f"discovered         {len(report.outcomes) - report.unreadable}")
    print(f"imported           {report.imported}")
    print(f"refused            {report.refused}")
    print(f"unreadable         {report.unreadable}\n")
    # No in-app guide documents this output or exit: `ge-ingest` runs from a checkout
    # against the database, so the dev-stack runbook and the vaulting note do.
    for outcome in report.outcomes:
        line = (
            f"  [{outcome.status}] {outcome.provider}/{outcome.kind} "
            f"{outcome.label!r} from {outcome.source}"
        )
        if outcome.hint:
            line += f" ({outcome.hint})"
        print(line)
        if outcome.detail and outcome.status in {
            "refused",
            "already-present",
            "unreadable",
        }:
            print(f"      {outcome.detail}")
    # A found Claude credential would otherwise hide that no Codex sign-in came in,
    # whether its file is missing, unreadable or holds no sign-in.
    if not any(
        o.provider == CredentialProvider.OPENAI
        and o.kind == CredentialKind.OAUTH_SUBSCRIPTION
        and o.status != "unreadable"
        for o in report.outcomes
    ):
        print(
            f"\nno Codex sign-in found in {CODEX_AUTH_FILE}; unless one is already "
            "saved, sign in with the platform login CONTRIBUTING.md shows"
        )
    # A refused credential or unreadable source exits 2: a run that would use it fails,
    # and a green exit would hide that behind a wall of successful lines.
    return 2 if report.refused or report.unreadable else 0


def _parse_model_target(value: str) -> ModelTarget:
    harness, separator, provider_model_id = value.partition("=")
    if not separator or not harness or not provider_model_id:
        raise ValueError("--target must be HARNESS=PROVIDER_MODEL_ID")
    return ModelTarget(harness, provider_model_id)


def _parse_env(pairs: list[str] | None) -> dict[str, str]:
    """`NAME=VALUE` strings into a mapping, refusing anything malformed.

    Split on the first `=` only, because a value may legitimately contain one
    (`REWARDKIT_MODEL=gpt-5.2` does not, but a base64 blob would --
    and the whole point of this channel is that a blob does *not* belong in
    it, which the database enforces separately).
    """
    parsed: dict[str, str] = {}
    for pair in pairs or []:
        name, sep, value = pair.partition("=")
        if not sep or not name:
            # The malformed text is untrusted and may itself be a credential.
            # Report the contract, never the supplied bytes.
            raise ValueError("--env expects NAME=VALUE")
        parsed[name] = value
    return parsed


async def _run_gcpbatch_reconcile(args: argparse.Namespace) -> int:
    """Sweep the Batch estate against the queue. Names only, never values."""
    settings = get_settings()
    runner = build_gcp_batch_runner(settings)
    if runner is None:
        print(
            "error: gcpbatch is not configured here: "
            + ", ".join(settings.gcpbatch.missing()),
            file=sys.stderr,
        )
        return 2
    async with session_scope() as session:
        active = list(
            await session.scalars(
                sa.select(JobSubmission.job_id).where(
                    JobSubmission.environment == "gcpbatch",
                    JobSubmission.status.in_((RunStatus.PENDING, RunStatus.RUNNING)),
                )
            )
        )
        known = list(
            await session.scalars(
                sa.select(JobSubmission.job_id).where(
                    JobSubmission.environment == "gcpbatch"
                )
            )
        )
    report = await runner.reconcile(active, known)
    print(f"active jobs       {len(active)}")
    print(f"foreign jobs      {len(report.foreign_jobs)}")
    print(f"kept jobs         {len(report.kept_jobs)}")
    print(f"deleted jobs      {len(report.deleted_jobs)}")
    for name in report.deleted_jobs:
        print(f"  {name}")
    print(f"deleted secrets   {len(report.deleted_secrets)}")
    for name in report.deleted_secrets:
        print(f"  {name}")
    return 0


async def _run_credentials_gc(args: argparse.Namespace) -> int:
    """Sweep orphaned secret material. Prints references, never values."""
    settings = get_settings()
    store = build_secret_store(settings)
    refs = [ref async for ref in store.iter_refs()]
    # Review (a gateway that fails to build hides the list) does not hold: a worker
    # on these settings builds the same one, so it would not start.
    _, lifecycle = build_litellm_gateway(settings, store)
    async with session_scope() as session:
        orphaned = await orphaned_secrets(
            session,
            refs,
            lifecycle,
            keep=settings_secret_refs(settings),
        )
    orphaned = orphaned[: args.limit]
    failed: set[str] = set()
    if not args.dry_run:
        for ref in orphaned:
            try:
                await store.delete(ref)
            except Exception as exc:  # noqa: BLE001 -- the rest are still tried
                failed.add(ref)
                print(f"error: {ref} was not deleted: {exc}", file=sys.stderr)
    swept = [ref for ref in orphaned if ref not in failed]
    verb = "would delete" if args.dry_run else "deleted"
    print(f"secret store      {settings.secrets.backend.value}")
    print(f"{verb:<17} {len(swept)}")
    for ref in swept:
        print(f"  {ref}")
    return 1 if failed else 0


async def _run_credentials_migrate_store(args: argparse.Namespace) -> int:
    """Move the vault between backends with zero loss; prints counts only."""
    if args.source == args.target:
        print("error: --from and --to must differ", file=sys.stderr)
        return 2
    settings = get_settings()

    def store(backend: str) -> EnumerableSecretStore:
        fields = {**settings.secrets.model_dump(), "backend": backend}
        secrets = type(settings.secrets).model_validate(fields)
        return build_secret_store(settings.model_copy(update={"secrets": secrets}))

    try:
        stores = store(args.source), store(args.target)
    except ValidationError as exc:
        print(f"error: {exc.errors()[0]['msg']}", file=sys.stderr)
        return 2
    try:
        async with session_scope() as session:
            report = await migrate_secret_store(session, *stores, dry_run=args.dry_run)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(
        f"secrets {args.source} -> {args.target}: material={report.material} "
        f"copied={report.copied} verified={report.verified} retired={report.retired}"
    )
    for column, count in report.rewritten.items():
        print(f"  {column}: {count}")
    return 0


async def _run_credentials_list(args: argparse.Namespace) -> int:
    args.as_user = args.as_user or get_settings().secrets.default_user_id
    async with session_scope() as session:
        credentials = await list_credentials(
            session, user_id=args.as_user, include_revoked=True
        )
    if not credentials:
        print(f"{args.as_user} has no stored credentials")
        return 0
    for credential in credentials:
        # Health rather than a live/revoked flag: "expiring_soon" is the line
        # worth reading, and it is the one a boolean cannot say.
        health = credential_health(credential)
        expiry = (
            f" expires {credential.expires_at:%Y-%m-%d %H:%M}"
            if credential.expires_at
            else " expiry unknown"
        )
        print(
            f"  [{health.value}] {credential.provider.value}/"
            f"{credential.kind.value} {credential.label!r} {credential.hint} "
            f"added {credential.created_at:%Y-%m-%d}{expiry}"
        )
    return 0


async def _leave_queued() -> None:
    """A drain start that starts nothing: the command drains its rows after commit."""


async def _run_users_set_role(args: argparse.Namespace) -> int:
    """Change a user's role; its score rows wait for the commit, which releases the
    board-key lock, and project after it."""
    set_score_drain_starter(_leave_queued)
    try:
        async with session_scope() as session:
            before = await set_role(session, args.user_id, Role(args.role))
    except RoleChangeRefused as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    finally:
        set_score_drain_starter(None)
    await drain_queued(get_sessionmaker())
    print(f"{args.user_id}: {before.value} -> {args.role}")
    return 0


def _api_key_repository() -> ApiKeyRepository:
    sessions = get_sessionmaker()
    return ApiKeyRepository(
        sessions,
        key_prefix=get_settings().identity.api_key_prefix,
    )


async def _grant_issued_key(user_id: str, key: str, days: int | None) -> bool:
    """Set up a just-issued key on the gateway; False leaves it API-only."""
    settings = get_settings()
    try:
        _, lifecycle = build_litellm_gateway(settings, build_secret_store(settings))
    except Exception:  # noqa: BLE001 -- the key is issued and printed; only models are off
        return False
    prefix = key.removeprefix(settings.identity.api_key_prefix).partition(".")[0]
    try:
        async with session_scope() as session:
            return await grant_se_key(
                session,
                lifecycle,
                prefix=prefix,
                user_id=user_id,
                key=key,
                expires_in_days=days,
                byok_enabled=settings.cheaperinference_byok_enabled,
            )
    except Exception:  # noqa: BLE001 -- the key is issued and printed; only models are off
        return False


async def _run_users_api_key_issue(args: argparse.Namespace) -> int:
    # Only the OIDC provider is wrapped in `ApiKeyIdentity`; under dev_header
    # the API never reads api_keys, so a key issued there would never work.
    if get_settings().identity.backend is not IdentityBackend.OIDC:
        print(
            "error: API keys require GE_IDENTITY__BACKEND=oidc "
            "(the dev_header backend never accepts them)",
            file=sys.stderr,
        )
        return 2
    async with session_scope() as session:
        user = await session.get(User, args.user_id)
        if user is None:
            print(f"error: no user {args.user_id!r}", file=sys.stderr)
            return 2
        if not user.is_active:
            print(f"error: user {args.user_id!r} is inactive", file=sys.stderr)
            return 2
        # Same-session check (see _run_users_set_role); `issue()` re-checks
        # this itself under lock, so this is a fast, friendlier-message path.
        if await DatabasePrincipalRepository._principal(session, args.user_id) is None:
            print(
                f"error: {args.user_id!r} has a deleted identity and cannot "
                "be issued a key",
                file=sys.stderr,
            )
            return 2
    try:
        key = await _api_key_repository().issue(
            args.user_id, label=args.label, expires_in_days=args.expires_in_days
        )
    except ApiKeyRefused as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    # Printed once and never logged elsewhere -- this is the only copy.
    print(key)
    if not await _grant_issued_key(args.user_id, key, args.expires_in_days):
        print("warning: this key cannot call models", file=sys.stderr)
    return 0


async def _run_users_api_key_revoke(args: argparse.Namespace) -> int:
    # Idempotent: an unknown or already-revoked prefix is a no-op success,
    # not an operator error (the runbook promises "revoke" is safe to repeat).
    if await _api_key_repository().revoke(args.prefix):
        print(f"revoked {args.prefix}")
    else:
        print(f"already revoked or unknown: {args.prefix}")
    return 0


def _print_dataset_report(report: DatasetIngestReport) -> None:
    rate = report.digest_match_rate
    print()
    print(f"dataset            {report.dataset_name} {report.dataset_version or ''}")
    print(f"manifest tasks     {report.manifest_task_count}")
    suffix = "  (dry run)" if report.dry_run else ""
    print(f"attempted          {report.attempted}{suffix}")
    # Says which mode ran, so the line can never imply more verification than
    # happened -- "digests: 480/480" after a sampled run would be a lie told by
    # a true number.
    if report.verify_all:
        print(
            f"digests: verified {report.digest_matched}/{report.digest_checked} "
            "(all rehashed)"
        )
    else:
        print(
            f"digests: sample-checked {report.digest_checked}/{report.attempted} "
            "(manifest trusted)"
        )
    if report.digest_checked and rate is not None and rate < 1.0:
        print(
            f"  MISMATCHES       {report.digest_checked - report.digest_matched}"
            f" of {report.digest_checked} sampled"
        )
    print(f"ingested           {report.ingested}")
    if report.ingested_drifted:
        print(
            f"  of which drifted {report.ingested_drifted}  "
            "(manifest stale; indexed under the computed digest)"
        )
    print(f"already indexed    {report.already_indexed}")
    if report.verified_only:
        print(f"would ingest       {report.verified_only}")
    print(f"failed             {report.failed}")
    print(f"bytes stored       {report.bytes_stored / 1e9:.2f} GB")
    print(f"elapsed            {report.elapsed_seconds:.1f}s")
    # Reported beside the match rate on purpose: a mismatch has two possible
    # causes -- our packer is wrong, or the manifest was written by a different
    # Harbor than we pin -- and this is what separates them.
    print(f"harbor version     {report.harbor_version or 'unknown'}")
    if report.dataset_id:
        print(f"dataset row        {report.dataset_id}  {report.content_hash}")
    if report.parts:
        # The package beside the bundles. `layered` is printed rather than
        # implied because the byte column means different things across the two
        # modes -- archive size for one, bytes newly stored for the other -- and
        # a `world` line reading 0.0 MB is the headline finding, not a bug.
        print(f"\npackage parts ({len(report.parts)}):")
        for part in report.parts:
            mode = "layered, new bytes" if part.layered else "archived"
            print(
                f"  {part.name:<12} {part.bytes_stored / 1e6:>9.1f} MB  "
                f"{part.file_count:>6} files  ({mode})"
            )
            print(f"               {part.digest}")

    if report.images:
        print(f"\nenvironment images ({len(report.images)}):")
        for reference, resolved in sorted(report.images.items()):
            size = f"{resolved.size_bytes / 1e9:.1f} GB" if resolved.size_bytes else "-"
            detail = resolved.resolution_error or (
                f"{resolved.digest_source.value}  {resolved.resolved_digest}"
            )
            print(f"  {reference}  {size}  {detail}")
        unportable = report.unportable_images
        if unportable:
            # Not a warning about our ingest -- a statement about the package.
            # These images cannot be obtained from the reference as written, so
            # handing someone the bundles alone does not let them run anything.
            print(
                f"\n  NOT PORTABLE: {len(unportable)} of {len(report.images)} "
                "image(s) name no registry, so the bytes exist only on this "
                "machine. The build context above is what makes them "
                "reproducible; push the images to pin them by registry digest."
            )

    problems = [
        o
        for o in report.outcomes
        if o.status
        in {
            "failed",
            "missing",
            "unparseable",
            "digest_mismatch",
            "identity_conflict",
        }
    ]
    if problems:
        print(f"\nproblems ({len(problems)}):")
        for outcome in problems[:20]:
            print(f"  [{outcome.status}] {outcome.name}: {outcome.detail}")
        if len(problems) > 20:
            print(f"  ... and {len(problems) - 20} more")


def _print_job_report(report: JobIngestReport) -> None:
    print()
    print(f"job row            {report.job_id or '(dry run)'}")
    print(f"harbor job id      {report.harbor_job_id}")
    print(f"trial dirs         {report.trial_dirs}")
    print(f"trials ingested    {report.ingested}")
    print(f"already indexed    {report.already_indexed}")
    print(f"incomplete         {report.incomplete}")
    print(f"unreadable         {report.unreadable}")
    print(f"failed             {report.failed}")
    print(f"reward rows        {report.rewards_written}")
    print(f"tasks resolved     {report.tasks_resolved}/{len(report.outcomes)}")
    print(f"elapsed            {report.elapsed_seconds:.1f}s")

    noteworthy = [
        o for o in report.outcomes if o.status in {"incomplete", "unreadable", "failed"}
    ]
    if noteworthy:
        print(f"\nnot indexed ({len(noteworthy)}):")
        for outcome in noteworthy:
            print(f"  [{outcome.status}] {outcome.trial_name}: {outcome.detail}")
    unresolved = [
        o for o in report.outcomes if o.status == "ingested" and not o.task_resolved
    ]
    if unresolved:
        # Worth surfacing loudly: a trial that does not resolve to a task is a
        # result nobody can attribute, and the usual cause is ingesting the job
        # before the dataset.
        print(f"\ntrials with no matching task ({len(unresolved)}):")
        for outcome in unresolved:
            print(f"  {outcome.trial_name}  task_digest={outcome.task_digest}")


#: Owners this command's commits asked a pass for; a CLI starts no workflow.
_asked_passes: set[tuple[str, UUID]] = set()


async def _ask_after_command(kind: str, owner: UUID, run_finished: bool) -> None:
    """Keep an owner's asked pass for the end of the command; *run_finished* only
    shortens the worker's wait, which a pass here does not have."""
    del run_finished
    _asked_passes.add((kind, owner))


#: Whether this command's commits marked a dataset for the round registry.
_registry_asked = False


async def _ask_registry_after_command() -> None:
    """Hold the registry pass a marking commit asked for until the command ends."""
    global _registry_asked
    _registry_asked = True


async def _run_asked_registry() -> None:
    """Register every marked dataset once, as the workflow's pass does; a failure keeps
    the marks for the next mark's pass or a process's start pass."""
    global _registry_asked
    if not _registry_asked:
        return
    _registry_asked = False
    from ge_api.services.completed_rounds import register_completed_rounds

    try:
        async with get_sessionmaker()() as session:
            await register_completed_rounds(session)
    except Exception as exc:  # noqa: BLE001 -- the command's own commits stand
        # Review (pre-push, a failed CLI pass is only logged) does not hold: the rebuild
        # passes below fail the same way, and the kept marks reach the next mark's pass
        # or a process's start pass (`ask_marked_beside`); the warning says how.
        # A retry here would end with the command, and a CLI has no workflow to wake.
        logging.getLogger(__name__).warning(
            "round registry pass failed (kept marks wait for the next mark or process"
            " start): %s",
            exc,
        )


async def _run_asked_passes() -> None:
    """Run each pass this command's commits asked for, as the worker's does; a listing's
    refresh runs last, so it reads the boards the other passes stored."""
    await drain_beside()
    await _run_asked_registry()
    # Review (PR 07, a stamp's listing ask during these passes is dropped) does not
    # hold: a stamp asks only a listed benchmark's listing, and the commit that asked
    # its pass already put that listing here (`ask_listings_on_commit`).
    last = sorted(_asked_passes, key=lambda asked: (asked[0] == LISTING, asked))
    for kind, owner in last:
        try:
            with timed_pass(kind, owner) as tally:
                rebuilt = await rebuild_owner(get_sessionmaker(), kind, owner)
                tally.counts["again"] = int(rebuilt.again)
            if rebuilt.failed:
                raise RuntimeError("a rebuild step failed and kept its marks")
        except Exception as exc:  # noqa: BLE001 -- the command's own commits stand
            # Review (PR 1529, keep failed CLI refreshes for a retry) does not hold:
            # this recovers as every lost ask does (set_listed); the warning says how.
            logging.getLogger(__name__).warning(
                "%s pass for %s failed (kept marks wait for the next write or process"
                " start; Refresh public page retries a listing): %s",
                kind,
                owner,
                exc,
            )
    _asked_passes.clear()


async def _main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "public-scores" and args.public_scores_command in (
        "sources",
        "extract",
        "benchmark-sources",
        "extract-benchmark",
    ):
        return _run_public_scores(args)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )
    set_rebuild_starter(_ask_after_command)
    set_round_registry_starter(_ask_registry_after_command)
    try:
        if args.command == "dataset-curate":
            return _run_dataset_curate(args)
        if args.command == "dataset-attempts":
            return await _run_dataset_attempts(args)
        if args.command == "dataset-pipeline-sync":
            return await _run_dataset_pipeline_sync(args)
        if args.command == "dataset-pipeline-list":
            return await _run_dataset_pipeline_list(args)
        if args.command == "dataset-pipeline-status":
            return await _run_dataset_pipeline_status(args)
        if args.command in ("dataset-pipeline-start", "dataset-pipeline-resume"):
            return await _run_dataset_pipeline_start(args)
        if args.command == "dataset-license-refresh":
            return await _run_dataset_license_refresh(args)
        if args.command == "mcp-catalog-sync":
            return await _run_mcp_catalog_sync(args)
        if args.command == "mcp-catalog-start":
            return await _run_mcp_catalog_start()
        if args.command == "dataset-images":
            return await _run_dataset_images(args)
        if args.command == "dataset-taxonomy-backfill":
            return await _run_dataset_taxonomy_backfill(args)
        if args.command == "controlled-taxonomy-backfill":
            return await _run_controlled_taxonomy_backfill(args)
        if args.command == "controlled-taxonomy-status":
            return await _run_controlled_taxonomy_status(args)
        if args.command == "fork-taxonomy-backfill":
            return await _run_fork_taxonomy_backfill(args)
        if args.command == "dataset-taxonomy-alias-set":
            return await _run_dataset_taxonomy_alias_set(args)
        if args.command == "dataset":
            return await _run_dataset(args)
        if args.command == "cli-runs":
            return await _run_cli_runs(args)
        if args.command == "image":
            if args.image_command == "compose":
                return await _run_image_compose(args)
            return await _run_image_check(args)
        if args.command == "gate":
            return await _run_gate(args)
        if args.command == "job-submit":
            return await _run_job_submit(args)
        if args.command == "cost-backfill":
            return await _run_cost_backfill(args)
        if args.command == "backfill-cache-write-tokens":
            return await _run_cache_write_backfill(args)
        if args.command == "campaign-viewer-repair":
            return await _run_campaign_viewer_repair(args)
        if args.command == "display-backfill":
            return await _run_display_backfill(args)
        if args.command == "trace-metrics-backfill":
            return await _run_trace_metrics_backfill(args)
        if args.command == "trial-records-backfill":
            return await _run_trial_records_backfill(args)
        if args.command == "score-projection-check":
            return await _run_score_projection_check(args)
        if args.command == "pricing-backfill":
            return await _run_pricing_backfill(args)
        if args.command == "analysis-findings-backfill":
            return await _run_analysis_findings_backfill()
        if args.command == "task-runtime-backfill":
            return await _run_task_runtime_backfill(args)
        if args.command == "public-scores":
            return await _run_public_scores_import(args)
        if args.command == "task-metadata-import":
            return await _run_task_metadata_import(args)
        if args.command == "task-search-mcps-backfill":
            return await _run_task_search_mcps_backfill(args)
        if args.command == "zero-search-build":
            report = await build_zero_search(get_sessionmaker(), full=args.full)
            print(json.dumps(report, sort_keys=True))
            return 0
        if args.command == "search-metrics":
            return await _run_search_metrics(args)
        if args.command == "restore-layered":
            return await _run_restore_layered(args)
        if args.command == "attempt-outcome-backfill":
            return await _run_attempt_outcome_backfill(args)
        if args.command == "evaluation-config-backfill":
            return await _run_evaluation_config_backfill(args)
        if args.command == "verifier-details-backfill":
            return await _run_verifier_details_backfill(args)
        if args.command == "backfill-reasoning-efforts":
            return await _run_reasoning_effort_backfill(args)
        if args.command == "docker-output-backfill":
            return await _run_docker_output_backfill(args)
        if args.command == "content-store-sweep":
            return await _run_content_store_sweep(args)
        if args.command == "retag-deployment":
            return await _run_retag_deployment(args)
        if args.command == "storage-sync":
            return await _run_storage_sync(args)
        if args.command == "fork":
            return await _run_fork(args)
        if args.command == "gcpbatch":
            return await _run_gcpbatch_reconcile(args)
        if args.command == "credentials":
            if args.credentials_command == "list":
                return await _run_credentials_list(args)
            if args.credentials_command == "gc":
                return await _run_credentials_gc(args)
            if args.credentials_command == "migrate-store":
                return await _run_credentials_migrate_store(args)
            return await _run_credentials_import(args)
        if args.command == "users":
            if args.users_command == "set-role":
                return await _run_users_set_role(args)
            if args.api_key_command == "issue":
                return await _run_users_api_key_issue(args)
            return await _run_users_api_key_revoke(args)
        return await _run_job(args)
    except IngestError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    finally:
        await _run_asked_passes()
        set_rebuild_starter(None)
        set_round_registry_starter(None)
        await dispose_engine()


def main(
    argv: list[str] | None = None,
    *,
    launch_admission: LaunchAdmission | None = None,
    fork_admission: ForkAdmission | None = None,
    compute_accounting: ComputeAccounting | None = None,
    transfer_accounting: TransferAccounting | None = None,
) -> int:
    """Run an operator command with its admission policies and accounting."""
    with (
        admission_scope(launch_admission),
        fork_admission_scope(fork_admission),
        compute_accounting_scope(compute_accounting),
        transfer_accounting_scope(transfer_accounting),
    ):
        return asyncio.run(_main(argv))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
