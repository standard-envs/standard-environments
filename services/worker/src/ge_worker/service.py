"""The durable job service (SPEC 8.7).

    submit -> queue -> run via JobRunner -> poll -> ingest -> ack

Read that as a division of labour, because it is the entire point of the
module. **Harbor owns what happens inside a run**: fan-out across datasets ×
agents × models, concurrency (`n_concurrent_trials`), repeat attempts
(`n_attempts`), retries (`max_retries`), pass@k, and aggregation. **We own
durability around it**: accepting the job, surviving our own restart, refusing
work that exceeds a budget, and getting the results into a database that
outlives the process that produced them.

If you find scheduling logic, a retry policy for individual trials, or anything
resembling a pass@k computation in this file, the seam has slipped (D11).

**Restart behaviour, concretely.** `LocalHarborRunner` starts `harbor run` in
its own session, so the child outlives us, and it writes `handle.json` before
returning. We persist `external_ref` and `output_dir` in the same breath. On
startup, `resume()` reads back every job still marked running and continues
polling it. A deploy therefore costs one poll interval -- not a duplicated run,
which is what re-queueing those jobs would produce.

**Metering is pre-flight.** `CostMeter.check_ceiling` runs before the runner is
touched. Harbor reports spend after the fact; refusing beforehand is ours, and
it is the only point at which we can still say no (SPEC 5.5, 8.7 item 4).
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import shutil
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import (
    CostAttribution,
    DraftQualityCheckRun,
    DraftRevisionRun,
    Job,
    JobCredential,
    JobGatewayRoute,
    JobProviderPhase,
    JobSandboxImage,
    JobSubmission,
    Task,
    Trial,
    TrialReward,
    User,
    UserCredential,
    ValidityGateRun,
)
from ge_api.services.credentials import (
    CredentialForbidden,
    CredentialNotFound,
    CredentialRolesConflict,
    CredentialUnusable,
    live_secrets,
    lock_secret_registry,
    refresh_expiring_subscription_credentials,
    resolve_gateway_api_key,
    resolve_job_credentials,
)
from ge_api.services.dataset_images import (
    ImageLiveness,
    image_liveness_from_settings,
)
from ge_api.services.gate import (
    GATE_KIND,
    prepare_gate_run,
    record_gate_result,
)
from ge_api.services.job_log_redaction import (
    JobLogRedactionUnavailable,
    JobLogRedactionUncertified,
    load_job_log_redaction_credential_ids,
    load_job_log_redaction_materials,
    purge_revoked_job_log_contexts,
    record_job_log_redaction_context,
)
from ge_api.services.job_logs import (
    LOCAL_SHIP_LANES,
    REMOTE_PHASE_LANES,
    lane_output_storage_for,
)
from ge_api.services.jobs import (
    WORKER_LOCAL_ENVIRONMENTS,
    bounded_tree_digest,
    prepare_grading_retry,
    prepare_task_job,
    shipped_regrade_root,
)
from ge_api.services.run_group_retries import schedule_automatic_run_group_retries
from ge_api.services.run_groups import fail_fast_queued_run_group_siblings
from ge_api.services.run_outputs import (
    LOCAL_SHIP_PHASE,
    local_run_folder,
    record_shipped,
    ship_run_folder,
)
from ge_api.services.run_visibility import HARBOR_RUN_KIND
from ge_api.services.sandbox import (
    demote_stale_images,
    local_image_references,
    registry_image_map,
)
from ge_api.services.studio_control import StudioLoadJob
from ge_api.services.task_runtime_backfill import backfill_task_runtime
from ge_api.services.temporal_control import TemporalDatasetWorkflowClient
from ge_api.services.trial_analysis import (
    TRIAL_ANALYZE_KIND,
    prepare_trial_analysis,
    record_trial_analysis,
)
from ge_api.settings import get_api_settings
from ge_core.adapters.cheaperinference_catalog import cheaperinference_price_is_fresh
from ge_core.adapters.factory import Services
from ge_core.adapters.litellm_proxy import (
    LiteLlmProxyContractError,
    LiteLlmProxyError,
    validated_runtime_base_url,
)
from ge_core.adapters.local_runner import EvidenceCleanupIncomplete
from ge_core.bundle import digest_from_bundle_path, materialise_bundle
from ge_core.config import GcpBatchSettings, RunnerEnvironment
from ge_core.gcp_batch.placement import (
    EligibleCandidate,
    as_eligible,
    binding_metric,
    group_eligible_candidates,
    quota_paced_payload,
    try_list,
)
from ge_core.harbor.attempt_outcome import (
    ATTEMPT_FAILURE_KEY,
    classify_agent_record,
)
from ge_core.harbor.evidence import EvidenceCleanupResult
from ge_core.harbor.local_image_staging import LocalImageUnavailable
from ge_core.layer_manifest import LayerManifestError
from ge_core.live.watcher import TrialWatcher
from ge_core.live_trajectory import LiveStreamState
from ge_core.models.credential import (
    CredentialMaterial,
    CredentialRole,
    provider_display_name,
)
from ge_core.models.market import CredentialSource
from ge_core.models.model_providers import litellm_byok_provider
from ge_core.models.trial import CostMeasurementSource
from ge_core.ports.gateway_route import (
    GatewayProtocol,
    GatewayRoute,
    GatewayRouteRequest,
    GatewayRuntime,
    GatewayUsage,
)
from ge_core.ports.meter import enforce_ceiling
from ge_core.ports.model_gateway import (
    GatewayKind,
    ModelPrice,
    ModelRoute,
    ModelRouteTarget,
    ObservedModelUsage,
    ProviderRuntimeRoute,
    ReconciliationResult,
    ReplayDisposition,
    UsageDisposition,
)
from ge_core.ports.runner import (
    JobRunner,
    JobSpec,
    PlacementObserver,
    RunHandle,
    RunStatus,
    RuntimeState,
)
from ge_core.ports.secrets import SecretNotFound
from ge_core.ports.storage import ObjectStorage
from ge_core.retry_policy import (
    agent_failure_is_retryable,
    grading_failure_is_retryable,
    retryable_per_policy,
)
from ge_core.scrubber import Scrubber, has_credential_shape
from ge_core.scrubber import scrub as shape_scrub
from ge_worker import store
from ge_worker.image_build import (
    IMAGE_BUILD_KIND,
    fail_exhausted_image_build,
    finish_image_build_progress,
    process_image_build,
    recover_terminal_image_build_progress,
)
from ge_worker.ingest import IngestSummary, ingest_job_result
from ge_worker.placement_observer import PlacementDecisionObserver
from ge_worker.run_group_concurrency import (
    RunGroupConcurrencyAdmission,
    run_group_concurrency_for_tick,
)
from ge_worker.runner_image_builds import (
    advance_runner_image_builds,
    reconcile_runner_images,
)
from ge_worker.schema_gate import (
    WorkerFailFast,
    WorkerRestartRequired,
    assert_database_schema_current,
    is_schema_programming_error,
)
from ge_worker.settings import WorkerSettings
from ge_worker.studio_admission import (
    StudioTickAdmission,
    reserve_lanes,
    studio_admission_for_tick,
)

#: Prefix of a `last_error` written by a failed status poll; cleared on recovery.
STATUS_CHECK_ERROR = "status check failed: "


class GatewayUnreachableFromLane(RuntimeError):
    """The lane's containers cannot dial the configured gateway address."""


logger = logging.getLogger(__name__)

#: 457: the upload runs inside a poll, so it may not hold the loop for long; the
#: backfill command uploads whatever a poll gave up on.
_SHIP_DEADLINE_SECONDS = 600.0
_OWNER_INACTIVE_ERROR = "owner inactive: the submitting account is suspended"

_RUNNER_UNAVAILABLE_WARNING_INTERVAL_SECONDS = 60.0
_CAPACITY_EXHAUSTED_WARNING_INTERVAL_SECONDS = 60.0
_DOCKER_DAEMON_FAILURE = (
    "Docker daemon is not running. Please start Docker and try again."
)


def _reject_untrusted_artifact(_value: str) -> str:
    raise ValueError("exact terminal scrubber is unavailable")


def _remove_grading_retry_wrapper(wrapper: Path) -> None:
    shutil.rmtree(wrapper)


def _retry_failure_stage(job: JobSubmission) -> str:
    return "grader" if job.retry_of_trial_id is not None else "agent"


def _checkpoint_runner_classification(job: JobSubmission, current: RunHandle) -> None:
    """Persist the runner's terminal classification with the terminal checkpoint.

    Without it a restart before `_record_terminal_failure` loses the reason."""
    # 182: retained regardless of outcome, so a restart never loses it.
    if current.retained_output_ref is not None:
        job.retained_output_ref = current.retained_output_ref
    if current.failure_reason is None:
        return
    if current.failure_stage in ("agent", "grader"):
        job.failure_stage = current.failure_stage
    job.failure_reason = current.failure_reason
    job.failure_retryable = current.failure_retryable


def _terminal_handle_from_row(job: JobSubmission, handle: RunHandle) -> RunHandle:
    """Rebuild a checkpointed terminal handle, classification included."""
    return handle.model_copy(
        update={
            "status": job.terminal_status,
            "error": job.terminal_error,
            "failure_stage": job.failure_stage,
            "failure_reason": job.failure_reason,
            "failure_retryable": job.failure_retryable,
            "retained_output_ref": job.retained_output_ref,
        }
    )


#: Attempt phases (166) in the job's failure-stage vocabulary.
_ATTEMPT_PHASE_STAGE = {"agent": "agent", "verifier": "grader"}


def _trial_agent_execution_failed(trial: Trial) -> bool:
    payload = trial.harbor_payload
    failure = payload.get(ATTEMPT_FAILURE_KEY)
    if isinstance(failure, dict):
        return failure.get("phase") == "agent"
    step_results = payload.get("step_results")
    if isinstance(step_results, list) and step_results:
        return not all(
            isinstance(step, dict) and step.get("agent_result") is not None
            for step in step_results
        )
    return payload.get("agent_result") is None


async def _job_grading_failure_is_retryable(
    session: AsyncSession, job_id: UUID, trials: Sequence[Trial]
) -> bool:
    reward_error = await session.scalar(
        sa.select(TrialReward.trial_id)
        .join(Trial, Trial.trial_id == TrialReward.trial_id)
        .where(
            Trial.job_id == job_id,
            TrialReward.status == "errored",
            TrialReward.kind.in_(("llm", "agent")),
        )
        .limit(1)
    )
    return reward_error is not None or any(
        grading_failure_is_retryable(
            trial.exception_type,
            reward_error=False,
        )
        for trial in trials
    )


def _byok_model_identity(route: JobGatewayRoute | None) -> tuple[str, str] | None:
    """A user-funded route's canonical (model name, provider) from its row (460),
    never the job's transient deployment alias."""
    if route is None or route.provider is None or route.upstream_model is None:
        return None
    row = litellm_byok_provider(route.provider)
    if row is None:
        return None
    model_id = route.upstream_model.removeprefix(f"{row.litellm_provider or 'openai'}/")
    return row.harbor_model_name(model_id), route.provider.value


def _persisted_model_route(job: JobSubmission) -> ModelRoute | None:
    row = job.model_route
    if row is None:
        return None
    if (
        row.api_key_env != "OPENROUTER_API_KEY"
        or row.base_url_env != "OPENROUTER_BASE_URL"
    ):
        raise ValueError("persisted model route has invalid runtime names")
    if any(
        target.currency != "USD"
        or target.token_unit != "token"
        or target.request_unit != "request"
        or target.image_unit != "image"
        for target in row.targets
    ):
        raise ValueError("persisted model route has invalid price units")
    return ModelRoute(
        route_id=row.route_id,
        gateway_kind=GatewayKind(row.gateway_kind),
        provider=row.provider,
        credential_id=row.credential_id,
        credential_source=row.credential_source,
        endpoint=row.endpoint,
        catalog_observed_at=row.catalog_observed_at,
        fresh_until=row.fresh_until,
        total_estimated_usd=row.total_estimated_usd,
        runtime=ProviderRuntimeRoute(
            api_key_env="OPENROUTER_API_KEY",
            base_url_env="OPENROUTER_BASE_URL",
            base_url=row.endpoint,
        ),
        targets=tuple(
            ModelRouteTarget(
                ordinal=target.ordinal,
                harness=target.harness_name,
                provider_model_id=target.provider_model_id,
                harbor_model_name=target.harbor_model_name,
                price=ModelPrice(
                    input_usd_per_token=target.input_usd_per_token,
                    output_usd_per_token=target.output_usd_per_token,
                    request_usd=target.request_usd,
                    image_usd=target.image_usd,
                    web_search_usd=target.web_search_usd,
                    internal_reasoning_usd=target.internal_reasoning_usd,
                    input_cache_read_usd_per_token=(
                        target.input_cache_read_usd_per_token
                    ),
                    input_cache_write_usd_per_token=(
                        target.input_cache_write_usd_per_token
                    ),
                    observed_at=target.price_observed_at,
                    currency="USD",
                    token_unit="token",
                    request_unit="request",
                    image_unit="image",
                ),
            )
            for target in row.targets
        ),
    )


def _route_target_for_trial(
    targets: dict[tuple[str, str], ModelRouteTarget],
    *,
    agent_name: str,
    model_name: str,
    model_provider: str | None,
) -> ModelRouteTarget | None:
    """Find the one route target this trial ran, or None.

    Harbor does not echo the model name it was given.  ``BaseAgent`` splits
    ``provider/model`` on the first separator and publishes the halves apart --
    ``model_info.name`` unprefixed, ``model_info.provider`` beside it -- so a
    route target keyed on the prefixed ``harbor_model_name`` matched nothing
    for any prefixed route.  Reassembling the provider-qualified name is what
    restores the join.

    Both lookups are exact route-target keys, never a substring or suffix.
    For a prefixed target that makes the provider load-bearing: a trial
    reporting a different one matches neither candidate and is refused.  For an
    unprefixed target the raw fallback matches whatever provider is reported,
    which is the pre-existing behaviour for routes Harbor never split.
    """
    candidates = []
    if model_provider:
        candidates.append(f"{model_provider}/{model_name}")
    # An unprefixed route (a bare model name Harbor never split) is still keyed
    # on exactly what it persisted.
    candidates.append(model_name)
    for name in candidates:
        target = targets.get((agent_name, name))
        if target is not None:
            return target
    return None


def apply_provider_metadata(job: JobSubmission, metadata: dict[str, Any]) -> None:
    """Persist a remote lane's per-phase report as `job_provider_phases` rows."""
    artifact_ref = metadata.get("artifact_ref")
    if isinstance(artifact_ref, str):
        job.artifact_ref = artifact_ref
    provider = str(metadata.get("provider") or job.environment)
    existing = {row.phase: row for row in job.provider_phases}
    for phase, record in (metadata.get("phases") or {}).items():
        if not isinstance(record, dict) or not record.get("job_name"):
            continue
        row = existing.get(phase)
        if row is None:
            row = JobProviderPhase(phase=phase, provider=provider)
            job.provider_phases.append(row)
        row.provider = provider
        row.external_job_name = str(record["job_name"])
        row.external_uid = record.get("uid")
        row.state = record.get("state")
        row.machine_type = metadata.get("machine_type")
        for name in (
            "created_at",
            "scheduled_at",
            "running_at",
            "capacity_acquired_at",
            "ended_at",
        ):
            raw = record.get(name)
            setattr(row, name, datetime.fromisoformat(raw) if raw else None)
        row.harbor_status = record.get("harbor_status")
        row.harbor_exit_code = record.get("harbor_exit_code")
        row.output_digest = record.get("output_digest")


class PlacementDecisionUnresolvable(RuntimeError):
    """A group's decided region is not among the configured placement candidates."""


class UnservedEnvironment(RuntimeError):
    """No runner on this worker serves the job's environment."""

    def __init__(self, environment: str) -> None:
        super().__init__(
            f"no runner for environment {environment!r} on this worker; "
            "configure GE_GCPBATCH__* or route the job elsewhere"
        )
        self.environment = environment


class ConflictingModelUsageReplay(ValueError):
    def __init__(self, result: ReconciliationResult) -> None:
        self.result = result
        super().__init__(f"conflicting model usage replay: {result.usage_id}")


@dataclass(slots=True)
class PollOutcome:
    """What one poll of one job concluded."""

    job_id: UUID
    status: RunStatus
    ingested: IngestSummary | None = None
    error: str | None = None


#: 432: a registry liveness verdict is reused for this long, so repeated jobs on
#: the same images cost one probe rather than one each.
_IMAGE_LIVENESS_CACHE_SECONDS = 60.0


class JobService:
    """Owns the lifecycle of every job this worker is responsible for."""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        services: Services,
        settings: WorkerSettings,
        *,
        trial_watcher: TrialWatcher | None = None,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._services = services
        self._settings = settings
        from ge_core.adapters.aws_batch_runner import AwsBatchRunner
        from ge_worker.aws_batch_journal import (
            PostgresAllocationJournal,
            RegistryRefreshLock,
        )

        for runner in services.runners.values():
            if isinstance(runner, AwsBatchRunner) and not isinstance(
                runner.allocation_journal, PostgresAllocationJournal
            ):
                runner.allocation_journal = PostgresAllocationJournal(
                    sessionmaker, runner.allocation_journal
                )
            if (
                isinstance(runner, AwsBatchRunner)
                and runner.registry_credentials is not None
            ):
                runner.registry_credentials.lock = RegistryRefreshLock(sessionmaker)
        self._trial_watcher = trial_watcher or TrialWatcher()
        self._last_reconcile_at: float | None = None
        #: 418 finding 1: per-route "not before" backoff, worker-local, never persisted.
        self._gateway_release_backoff: dict[UUID, float] = {}
        #: 422: built lazily, one client for every held job's poll.
        self._image_publish_client: TemporalDatasetWorkflowClient | None = None
        self._preview_tasks: dict[UUID, asyncio.Task[None]] = {}
        self._preview_outputs: dict[UUID, Path] = {}
        self._retiring_previews: set[UUID] = set()
        #: 233c-2 review finding 1: one background build at a time, tracked so
        #: `close()` can wait for it instead of leaving it orphaned.
        self._runner_image_build_task: asyncio.Task[None] | None = None
        self._last_runner_unavailable_warning_at: float | None = None
        self._last_aws_runner_unavailable_warning_at: float | None = None
        self._last_capacity_exhausted_warning_at: float | None = None
        #: 415: last logged Studio wait reason per job, so INFO logs once per
        #: state change rather than every tick.
        self._studio_wait_logged: dict[UUID, str] = {}
        #: 415 finding 1: last live Studio status refresh per endpoint
        #: (monotonic-ish UTC timestamp), throttling the probe across ticks.
        self._studio_lane_refresh_at: dict[UUID, float] = {}
        #: 432: one registry liveness verdict per reference for 60s, so a slow
        #: registry is probed once rather than on every tick.
        self._image_liveness_cache: dict[str, tuple[float, bool]] = {}
        #: 423: this process's Studio loads, one per endpoint; the API
        #: process keeps its own registry.
        self._studio_load_jobs: dict[UUID, StudioLoadJob] = {}

    # -- submit ----------------------------------------------------------

    async def submit(
        self,
        session: AsyncSession,
        harbor_job_config: dict[str, Any],
        *,
        submitted_by: str | None = None,
        estimated_usd: float = 0.0,
        environment: str | None = None,
        kind: str = store.DEFAULT_KIND,
    ) -> JobSubmission:
        """Accept a job, or refuse it before a cent is spent.

        The ceiling check happens here rather than in the worker loop because a
        refusal has to reach the person who submitted it. Refusing at dequeue
        time would mean telling them minutes later, after they had walked away.

        `SpendRefused` propagates rather than being caught and degraded into a
        smaller run: silently shrinking a lab's job is worse than refusing it.
        """
        await enforce_ceiling(
            self._services.meter, user_id=submitted_by, estimated_usd=estimated_usd
        )

        return await store.enqueue(
            session,
            harbor_job_config=harbor_job_config,
            submitted_by=submitted_by,
            environment=environment or self._settings.environment,
            kind=kind,
            estimated_usd=estimated_usd,
            max_attempts=self._settings.max_attempts,
        )

    @staticmethod
    def _gateway_route(row: JobGatewayRoute) -> GatewayRoute:
        return GatewayRoute(
            job_id=row.job_id,
            gateway_id=row.gateway_id,
            key_alias=row.key_alias,
            token_id=row.token_id,
            secret_ref=row.secret_ref,
            deployment_alias=row.deployment_alias,
        )

    async def _gateway_runtime(
        self, session: AsyncSession, job: JobSubmission
    ) -> GatewayRuntime | None:
        row = job.gateway_route
        if row is None:
            return None
        lifecycle = self._services.gateway_route_lifecycle
        if lifecycle is None:
            raise RuntimeError("job requires a platform gateway route")
        current_gateway = row.gateway_id == lifecycle.gateway_id
        if current_gateway and job.environment != RunnerEnvironment.DOCKER.value:
            unreachable = self._services.settings.meter.cloud_unreachable_host(
                job.environment
            )
            if unreachable is not None:
                raise GatewayUnreachableFromLane(
                    f"gateway address {unreachable} is not reachable from "
                    f"{job.environment}; set GE_METER__LITELLM_RUNTIME_BASE_URLS"
                )
        if row.gateway_id != lifecycle.gateway_id and row.token_id is None:
            raise RuntimeError("gateway route manager is unavailable")
        if row.token_id is None:
            expected_lease_token = job.lease_token
            locked_job = await session.scalar(
                sa.select(JobSubmission)
                .where(JobSubmission.job_id == job.job_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if (
                locked_job is None
                or expected_lease_token is None
                or locked_job.lease_token != expected_lease_token
            ):
                raise store.StaleLease(
                    f"lease lost before gateway activation: {job.job_id}"
                )
            current_route = await session.scalar(
                sa.select(JobGatewayRoute)
                .where(JobGatewayRoute.job_id == job.job_id)
                .execution_options(populate_existing=True)
            )
            if current_route is None:
                raise RuntimeError("gateway route disappeared before activation")
            row = current_route
        byok_row = (
            litellm_byok_provider(row.provider) if row.provider is not None else None
        )
        if row.credential_id is not None:
            name = provider_display_name(row.provider) if row.provider else "BYOK"
            if not self._services.settings.cheaperinference_byok_enabled:
                raise CredentialUnusable(f"{name} user-funded routing is not enabled")
            if row.catalog_observed_at is None or not cheaperinference_price_is_fresh(
                row.catalog_observed_at
            ):
                raise CredentialUnusable(f"{name} price expired before gateway launch")
        if row.token_id is None:
            if job.submitted_by is None:
                raise RuntimeError("gateway route requires a submitter")
            upstream_api_key = None
            if row.credential_id is not None:
                upstream_api_key = await resolve_gateway_api_key(
                    session,
                    self._services.secrets,
                    credential_id=row.credential_id,
                    user_id=job.submitted_by,
                )
            activated = await lifecycle.prepare(
                GatewayRouteRequest(
                    job_id=job.job_id,
                    user_id=job.submitted_by,
                    model=row.model,
                    max_budget_usd=row.max_budget_usd,
                    # 445: a regrade's judge-only route names its judge as both.
                    extra_models=(
                        (row.judge_model,)
                        if row.judge_model and row.judge_model != row.model
                        else ()
                    ),
                    deployment_alias=row.deployment_alias,
                    upstream_model=row.upstream_model,
                    upstream_api_base=(
                        byok_row.api_base
                        if row.credential_id is not None and byok_row is not None
                        else None
                    ),
                    upstream_api_key=upstream_api_key,
                    credential_id=row.credential_id,
                    input_cost_per_token=row.input_cost_per_token,
                    output_cost_per_token=row.output_cost_per_token,
                    cache_read_input_token_cost=row.cache_read_input_token_cost,
                    cache_creation_input_token_cost=(
                        row.cache_creation_input_token_cost
                    ),
                )
            )
            if (
                activated.gateway_id != row.gateway_id
                or activated.key_alias != row.key_alias
                or activated.token_id is None
                or activated.secret_ref != row.secret_ref
                or activated.deployment_alias != row.deployment_alias
            ):
                try:
                    await lifecycle.release(activated)
                except Exception as exc:  # noqa: BLE001 -- preserve integrity refusal
                    logger.error(
                        "gateway activation compensation failed for %s: %s",
                        job.job_id,
                        shape_scrub(f"{type(exc).__name__}: {exc}")[:1000],
                    )
                raise RuntimeError("gateway activation disagreed with durable intent")
            row.token_id = activated.token_id
        runtime = await lifecycle.runtime(self._gateway_route(row))
        meter = self._services.settings.meter
        if current_gateway:
            lane_url = meter.runtime_base_url_for(job.environment)
            if lane_url:
                runtime = replace(
                    runtime, base_url=validated_runtime_base_url(lane_url)
                )
        elif job.environment != RunnerEnvironment.DOCKER.value:
            unreachable = meter.unreachable_gateway_host(runtime.base_url)
            if unreachable is not None:
                raise GatewayUnreachableFromLane(
                    f"gateway address {unreachable} is not reachable from "
                    f"{job.environment}; configure the retired runtime base URL"
                )
        try:
            protocol = GatewayProtocol(row.protocol)
        except ValueError:
            raise RuntimeError("gateway route protocol is unsupported") from None
        return replace(runtime, protocol=protocol)

    async def _gateway_usage(self, job: JobSubmission) -> GatewayUsage | None:
        """What the gateway logged for this job's key; None never blocks ingest."""
        row = job.gateway_route
        lifecycle = self._services.gateway_route_lifecycle
        if row is None or row.token_id is None or lifecycle is None:
            return None
        try:
            return await lifecycle.usage(self._gateway_route(row))
        except Exception as exc:  # noqa: BLE001 -- usage is evidence, not a gate
            logger.warning(
                "gateway usage unavailable for %s: %s",
                job.job_id,
                shape_scrub(f"{type(exc).__name__}: {exc}")[:300],
            )
            return None

    async def _release_gateway_route(self, job: JobSubmission) -> bool:
        row = job.gateway_route
        if row is None or row.released_at is not None:
            return True
        lifecycle = self._services.gateway_route_lifecycle
        if lifecycle is None:
            logger.warning(
                "gateway route manager is unavailable for release of %s", job.job_id
            )
            return False
        try:
            await lifecycle.release(self._gateway_route(row))
        except Exception as exc:  # noqa: BLE001 -- retained for orphan sweep
            self._record_gateway_release_failure(
                job.job_id,
                row,
                shape_scrub(f"{type(exc).__name__}: {exc}")[:1000],
            )
            return False
        row.released_at = datetime.now(UTC)
        row.release_error = None
        self._gateway_release_backoff.pop(job.job_id, None)
        return True

    def _record_gateway_release_failure(
        self, job_id: UUID, row: JobGatewayRoute, diagnostic: str
    ) -> None:
        """Back off the next attempt (418 finding 1) and escalate at most once."""
        row.release_attempts += 1
        row.release_error = diagnostic
        backoff_seconds = min(2**row.release_attempts, 300)
        self._gateway_release_backoff[job_id] = time.monotonic() + backoff_seconds
        # The persisted counter carries the once-only contract across worker
        # restarts and processes (CodeRabbit, PR 414): ERROR on the crossing attempt.
        if row.release_attempts == self._settings.gateway_release_escalation_attempts:
            logger.error(
                "gateway release requires operator attention for %s: %s",
                job_id,
                diagnostic,
            )
        else:
            logger.warning(
                "gateway route release failed for %s: %s", job_id, diagnostic
            )

    async def _index_task_runtime(self, session: AsyncSession) -> int:
        """Index runtime facts for tasks imported before they were recorded (161)."""
        batch = self._settings.runtime_index_batch
        if batch == 0:
            return 0
        try:
            report = await backfill_task_runtime(
                session,
                self._services.storage,
                self._services.settings.bundle_root,
                limit=batch,
            )
        except Exception as exc:  # noqa: BLE001 -- the queue must keep moving
            logger.warning("runtime index sweep failed: %s", type(exc).__name__)
            return 0
        if report.updated or report.failures:
            logger.info(
                "runtime index sweep: indexed=%s failed=%s",
                report.updated,
                len(report.failures),
            )
        return report.updated

    async def _refresh_expiring_credentials(self, session: AsyncSession) -> int:
        """Rotate subscription tokens before they expire; failures log, never raise.
        Once per reconcile interval; a refused credential rests for six hours."""
        now = time.monotonic()
        if now < getattr(self, "_next_credential_sweep_at", 0.0):
            return 0
        interval = float(self._settings.reconcile_interval_seconds)
        self._next_credential_sweep_at = now + interval
        backoff: dict[UUID, float] = getattr(self, "_credential_backoff", {})
        self._credential_backoff = {k: v for k, v in backoff.items() if v > now}
        try:
            sweep = await refresh_expiring_subscription_credentials(
                session,
                self._services.secrets,
                within=timedelta(
                    seconds=self._settings.credential_refresh_lead_seconds
                ),
                exclude=tuple(self._credential_backoff),
            )
        except Exception as exc:  # noqa: BLE001 -- the queue must keep moving
            logger.warning("credential refresh sweep failed: %s", type(exc).__name__)
            return 0
        for credential_id in (*sweep.refused_ids, *sweep.unavailable_ids):
            self._credential_backoff[credential_id] = now + max(interval, 6 * 3600.0)
        if sweep.considered:
            logger.info(
                "credential refresh sweep: refreshed=%s refused=%s unavailable=%s",
                sweep.refreshed,
                sweep.refused,
                sweep.unavailable,
            )
        return sweep.refreshed

    async def _sweep_terminal_gateway_routes(self, session: AsyncSession) -> int:
        # Backed-off routes leave the query, not the page, so they never hold
        # a slot a due route needs (Codex/CodeRabbit, PR 414).
        now = time.monotonic()
        for job_id, not_before in list(self._gateway_release_backoff.items()):
            if now >= not_before:
                del self._gateway_release_backoff[job_id]
        query = (
            sa.select(JobSubmission)
            .join(JobGatewayRoute)
            .where(
                JobGatewayRoute.released_at.is_(None),
                JobSubmission.status.in_(
                    (RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED)
                ),
            )
        )
        if self._gateway_release_backoff:
            query = query.where(
                JobGatewayRoute.job_id.notin_(list(self._gateway_release_backoff))
            )
        jobs = list(
            await session.scalars(
                query.order_by(
                    JobGatewayRoute.release_attempts.asc(),
                    JobGatewayRoute.created_at.asc(),
                )
                .limit(self._settings.max_gateway_releases_per_tick)
                .with_for_update(of=JobGatewayRoute, skip_locked=True)
            )
        )
        await asyncio.gather(*(self._release_gateway_route(job) for job in jobs))
        return len(jobs)

    # -- run -------------------------------------------------------------

    def _served_environments(self) -> list[str]:
        """Lanes this worker claims: its default plus every registered runner."""
        served = [self._local_environment()]
        served.extend(
            name for name in self._remote_environments() if name not in served
        )
        return served

    def _local_environment(self) -> str:
        return self._services.settings.runner.environment.value

    def _remote_environments(self) -> list[str]:
        local = self._local_environment()
        return [name for name in self._services.runners if name != local]

    async def _maybe_reconcile_remote_lanes(self, session: AsyncSession) -> None:
        """Sweep every registered remote lane on its interval (121)."""
        interval = self._settings.reconcile_interval_seconds
        if interval <= 0 or not self._services.runners:
            return
        now = time.monotonic()
        if (
            self._last_reconcile_at is not None
            and now - self._last_reconcile_at < interval
        ):
            return
        self._last_reconcile_at = now
        for environment, runner in self._services.runners.items():
            reconcile = getattr(runner, "reconcile", None)
            if reconcile is None:
                continue
            active = list(
                await session.scalars(
                    sa.select(JobSubmission.job_id).where(
                        JobSubmission.environment == environment,
                        JobSubmission.status.in_(
                            (RunStatus.PENDING, RunStatus.RUNNING)
                        ),
                    )
                )
            )
            known = list(
                await session.scalars(
                    sa.select(JobSubmission.job_id).where(
                        JobSubmission.environment == environment
                    )
                )
            )
            try:
                report = await reconcile(active, known)
            except Exception:  # noqa: BLE001 -- a sweep must never stop the tick
                logger.exception("reconcile failed for lane %s", environment)
                continue
            released = getattr(report, "released_instances", [])
            failed = getattr(report, "failed", [])
            if report.deleted_jobs or report.deleted_secrets or released or failed:
                logger.info(
                    "reconciled lane %s: jobs=%s secrets=%s released=%s failed=%s",
                    environment,
                    report.deleted_jobs,
                    report.deleted_secrets,
                    released,
                    failed,
                )

    def _record_provider_metadata(self, job: JobSubmission) -> None:
        """Persist what a remote lane knows about the run that the tree does not."""
        describe = self._runner_attr(job, "provider_metadata")
        if describe is None:
            return
        try:
            metadata = describe(job.job_id)
        except Exception:  # noqa: BLE001 -- metadata must not fail a finished job
            logger.warning("provider metadata unavailable for %s", job.job_id)
            return
        if isinstance(metadata, dict):
            apply_provider_metadata(job, metadata)

    def _runner_attr(self, job: JobSubmission, name: str) -> Any:
        """An optional runner method for this job, or None when unserved."""
        try:
            return getattr(self._runner_for(job), name, None)
        except UnservedEnvironment:
            return None

    def _placement_observer(
        self, job: JobSubmission, runner: JobRunner
    ) -> PlacementObserver | None:
        """KTD6: only runners declaring `accepts_placement_observer` get one."""
        if not getattr(runner, "accepts_placement_observer", False):
            return None
        return PlacementDecisionObserver(
            self._sessionmaker,
            job_id=job.job_id,
            placements=self._services.settings.gcpbatch.placements,
            group_eligible_from=self._group_eligible_from(job, runner),
        )

    def _group_eligible_from(
        self, job: JobSubmission, runner: JobRunner
    ) -> Callable[
        [int, int, int | None],
        Awaitable[tuple[EligibleCandidate | None, str | None, float, float]],
    ]:
        """Capacity-ranked pick at or after `start`, keeping a still-viable
        `prefer_index` on routine re-checks; on a miss, `binding_metric`'s verdict."""
        settings = self._services.settings.gcpbatch
        kwargs = job.environment_kwargs or {}
        requested = _requested_machine_type(kwargs)
        provisioning = _provisioning_model(kwargs, settings)

        async def pick(
            start: int, vm_count: int, prefer_index: int | None = None
        ) -> tuple[EligibleCandidate | None, str | None, float, float]:
            capacity_client = getattr(runner, "capacity_client", None)
            capacity = await capacity_client() if capacity_client is not None else None
            if capacity is None:
                if not 0 <= start < len(settings.placements):
                    return None, None, 0.0, 0.0
                candidate = settings.placements[start]
                return (
                    as_eligible(
                        start, candidate, try_list(candidate, requested)[0], vm_count
                    ),
                    None,
                    0.0,
                    0.0,
                )
            eligible = await group_eligible_candidates(
                settings,
                capacity,
                requested_machine_type=requested,
                vm_count=vm_count,
                provisioning_model=provisioning,
                boot_disk_gb=_requested_boot_disk(kwargs),
            )
            if prefer_index is not None:
                current = next((e for e in eligible if e.index == prefer_index), None)
                if current is not None:
                    return current, None, 0.0, 0.0
            found = next((e for e in eligible if e.index >= start), None)
            if found is not None:
                return found, None, 0.0, 0.0
            binding = await binding_metric(
                settings,
                capacity,
                requested_machine_type=requested,
                provisioning_model=provisioning,
                boot_disk_gb=_requested_boot_disk(kwargs),
            )
            return None, binding.metric, binding.headroom, binding.limit

        return pick

    async def _with_observer(
        self,
        job: JobSubmission,
        runner: JobRunner,
        call: Callable[..., Awaitable[RunHandle]],
        *args: Any,
    ) -> RunHandle:
        """Runner calls take `observer=` only when the runner declared it (KTD6)."""
        observer = self._placement_observer(job, runner)
        if observer is None:
            return await call(*args)
        return await call(*args, observer=observer)

    async def _runner_status(self, job: JobSubmission, handle: RunHandle) -> RunHandle:
        runner = self._runner_for(job)
        return await self._with_observer(job, runner, runner.status, handle)

    async def _runner_cancel(self, job: JobSubmission, handle: RunHandle) -> RunHandle:
        runner = self._runner_for(job)
        return await self._with_observer(job, runner, runner.cancel, handle)

    async def _with_placement_candidate(
        self,
        session: AsyncSession,
        job: JobSubmission,
        runner: JobRunner,
        spec: JobSpec,
    ) -> JobSpec:
        """KTD3: a group child starts at the shared decision; a solo job at 0."""
        index = 0
        decided_machine_type: str | None = None
        membership = await store.run_group_membership(session, job.job_id)
        if membership is not None:
            group_id, vm_count = membership
            decision = await store.placement_decision(session, group_id)
            decided = (
                None
                if decision is None
                else await self._resolve_decided_candidate(session, group_id, decision)
            )
            if decision is not None:
                decided_machine_type = decision.machine_type
            if decided is None:  # only the first sibling pays for the sweep
                gcp = self._services.settings.gcpbatch
                first = await self._first_eligible_placement(
                    runner,
                    requested_machine_type=_requested_machine_type(
                        spec.environment_kwargs
                    ),
                    vm_count=vm_count,
                    provisioning_model=_provisioning_model(
                        spec.environment_kwargs, gcp
                    ),
                    boot_disk_gb=_requested_boot_disk(spec.environment_kwargs),
                )
                seeded = await store.seed_placement_decision(
                    session,
                    group_id=group_id,
                    candidate_index=first.index,
                    region=first.region,
                    zone=first.zones[0] if first.zones else None,
                    machine_type=first.machine_type,
                    quota_paced=quota_paced_payload(first, vm_count),
                )
                # A concurrent first sibling may have won the seed: its row rules.
                decided, decided_machine_type = (
                    seeded.candidate_index,
                    seeded.machine_type,
                )
            index = decided
            await session.commit()
        # The lock is gone once committed. A sibling that advances the group before
        # this submit is caught by the observer at the runner's create boundary:
        # `attempt_started` answers the settled candidate and the runner follows.
        kwargs = {**spec.environment_kwargs, "placement_candidate_index": index}
        if decided_machine_type and not kwargs.get("machine_type"):
            # Every sibling submits the shape the group's headroom was sized on.
            kwargs["machine_type"] = decided_machine_type
        return spec.model_copy(update={"environment_kwargs": kwargs})

    async def _resolve_decided_candidate(
        self, session: AsyncSession, group_id: UUID, decision: store.PlacementDecision
    ) -> int:
        """The stored region names the candidate; the index is a hint (Devin r11)."""
        index, region = decision.candidate_index, decision.region
        placements = self._services.settings.gcpbatch.placements
        if 0 <= index < len(placements) and placements[index].region == region:
            return index
        current = next(
            (i for i, c in enumerate(placements) if c.region == region), None
        )
        if current is None:
            raise PlacementDecisionUnresolvable(
                f"run group {group_id} decided on region {region}, which is no longer "
                "a configured gcpbatch placement candidate"
            )
        logger.warning(
            "run group %s: placement candidates were reordered; %s moved %s -> %s",
            group_id,
            region,
            index,
            current,
        )
        await store.realign_placement_decision(
            session, group_id=group_id, candidate_index=current
        )
        return current

    async def _first_eligible_placement(
        self,
        runner: JobRunner,
        *,
        requested_machine_type: str | None,
        vm_count: int,
        provisioning_model: str = "STANDARD",
        boot_disk_gb: int | None = None,
    ) -> EligibleCandidate:
        """Headroom must cover every sibling (KTD3) on the machine type the runner
        will try at each candidate (Devin r10); no client means declared order."""
        settings = self._services.settings.gcpbatch
        capacity_client = getattr(runner, "capacity_client", None)
        capacity = await capacity_client() if capacity_client is not None else None
        eligible = (
            []
            if capacity is None
            else await group_eligible_candidates(
                settings,
                capacity,
                requested_machine_type=requested_machine_type,
                vm_count=vm_count,
                provisioning_model=provisioning_model,
                boot_disk_gb=boot_disk_gb,
            )
        )
        if eligible:
            return eligible[0]
        first = settings.placements[0]
        return as_eligible(
            0, first, try_list(first, requested_machine_type)[0], vm_count
        )

    def _runner_for(self, job: JobSubmission) -> JobRunner:
        """The runner registered for this job's environment.

        A job whose environment no runner on this worker serves is a
        configuration fault, never something to run locally by accident.
        """
        runner = self._services.runner_for(job.environment)
        if runner is None:
            raise UnservedEnvironment(job.environment)
        return runner

    async def _runner_ready(self) -> bool:
        """Probe runtime readiness without claiming or consuming an attempt."""
        ensure_ready = getattr(self._services.runner, "ensure_ready", None)
        if ensure_ready is None:
            return True
        try:
            await ensure_ready()
        except OSError as exc:
            now = time.monotonic()
            last_warning = self._last_runner_unavailable_warning_at
            if (
                last_warning is None
                or now - last_warning >= _RUNNER_UNAVAILABLE_WARNING_INTERVAL_SECONDS
            ):
                logger.warning("runner unavailable; leaving queue untouched: %s", exc)
                self._last_runner_unavailable_warning_at = now
            return False
        self._last_runner_unavailable_warning_at = None
        return True

    async def _aws_runner_ready(self) -> bool:
        """Probe AWS readiness before an AWS job is claimed RUNNING.

        PR 248r7 PRRT_...tEOI: a bad profile must fail here, not after claims commit.
        """
        runner = self._services.runner_for(RunnerEnvironment.AWSBATCH.value)
        ensure_ready = getattr(runner, "ensure_ready", None)
        if ensure_ready is None:
            return True
        try:
            await ensure_ready()
        except Exception as exc:  # noqa: BLE001 - any failure means "not ready this tick"
            now = time.monotonic()
            last_warning = self._last_aws_runner_unavailable_warning_at
            if (
                last_warning is None
                or now - last_warning >= _RUNNER_UNAVAILABLE_WARNING_INTERVAL_SECONDS
            ):
                logger.error(
                    "AWS runner unavailable; leaving AWS queue untouched: %s", exc
                )
                self._last_aws_runner_unavailable_warning_at = now
            return False
        self._last_aws_runner_unavailable_warning_at = None
        return True

    async def _warn_if_capacity_exhausted(
        self,
        session: AsyncSession,
        *,
        running_count: int,
        capacity: int,
        environments: Sequence[str] | None = None,
    ) -> None:
        """Make a fail-closed queue stall visible without logging every poll."""
        if capacity > 0:
            self._last_capacity_exhausted_warning_at = None
            return
        pending_count = await store.pending_count(
            session, kinds=self._settings.kinds, environments=environments
        )
        if pending_count == 0:
            self._last_capacity_exhausted_warning_at = None
            return
        now = time.monotonic()
        last_warning = self._last_capacity_exhausted_warning_at
        if (
            last_warning is not None
            and now - last_warning < _CAPACITY_EXHAUSTED_WARNING_INTERVAL_SECONDS
        ):
            return
        logger.warning(
            "worker capacity exhausted: running=%d cap=%d pending=%d; "
            "operator action required: inspect RUNNING jobs and restore runner "
            "shutdown proof before recovery",
            running_count,
            self._settings.max_running_jobs,
            pending_count,
        )
        self._last_capacity_exhausted_warning_at = now

    async def _heartbeat_reservation(
        self, job_id: UUID, lease_token: UUID, stop: asyncio.Event
    ) -> None:
        """Keep a committed capacity reservation live through slow launch IO."""
        interval = max(0.1, self._settings.lease_seconds / 3)
        while True:
            try:
                await asyncio.wait_for(stop.wait(), timeout=interval)
                return
            except TimeoutError:
                pass
            try:
                async with self._sessionmaker() as heartbeat_session:
                    job = await heartbeat_session.get(JobSubmission, job_id)
                    if (
                        job is None
                        or job.status is not RunStatus.RUNNING
                        or job.lease_token != lease_token
                    ):
                        return
                    await store.heartbeat(
                        heartbeat_session,
                        job,
                        lease_seconds=self._settings.lease_seconds,
                    )
                    await heartbeat_session.commit()
            except Exception:  # noqa: BLE001 -- next interval can recover
                logger.exception("could not heartbeat launch reservation %s", job_id)

    async def claim_and_launch(
        self,
        session: AsyncSession,
        *,
        claimed_job: JobSubmission | None = None,
        check_ready: bool = True,
        cancellation_attempts: set[UUID] | None = None,
    ) -> JobSubmission | None:
        """Take one job off the queue and hand it to Harbor.

        The handle is persisted immediately after launch and before anything
        else can fail. That ordering is the durability guarantee: a crash one
        instruction later leaves a job we can still find. When supplied,
        ``cancellation_attempts`` receives jobs handled through cancellation so
        the caller cannot adopt and retry them again in the same tick.
        """
        if check_ready and not await self._runner_ready():
            return None

        job = claimed_job
        if job is None:
            job = await store.claim(
                session,
                kinds=self._settings.kinds,
                environments=self._served_environments(),
                lease_seconds=self._settings.lease_seconds,
            )
        if job is None:
            return None

        # The capacity reservation is committed before slow materialisation.
        # Re-read immediately before launch work so cancellation committed in
        # the reservation window wins. Do not retain a row lock across bundle
        # IO or runner.submit: the API must be able to record durable intent
        # promptly while a large bundle is starting.
        job = await session.scalar(
            sa.select(JobSubmission)
            .where(JobSubmission.job_id == job.job_id)
            .execution_options(populate_existing=True)
        )
        if job is None:
            return None
        if job.cancel_requested_at is not None:
            if cancellation_attempts is not None:
                cancellation_attempts.add(job.job_id)
            await self._finish_cancellation(session, job)
            return job
        # Suspension stops queued execution and spend; terminal on the first
        # claim, without charging a launch attempt (Codex + Devin, PR 239).
        if await self._owner_suspended(session, job):
            await store.fail_unstarted_launch(
                session,
                job,
                error=_OWNER_INACTIVE_ERROR,
                failure_reason="owner_inactive",
                failure_retryable=False,
                failure_stage=_retry_failure_stage(job),
            )
            return job

        # A job held on the registry liveness probe submit deferred (427):
        # resolve it before touching bundles or credentials, never launch
        # while it waits. Checked ahead of the 422 publish hold because a
        # preflight-pending job never has a publish workflow yet.
        if job.sandbox_preflight_pending_at is not None and (
            await self._resolve_sandbox_preflight(session, job)
        ):
            return job

        # A job held on the image publish it started (422): recheck it before
        # touching bundles or credentials, and never launch while it waits.
        if job.pending_image_publish_workflow_id is not None and (
            await self._recheck_image_publish(session, job)
        ):
            return job

        # Image composition shares the durable queue and lease protocol, but it
        # is platform build work, not a Harbor run. It therefore dispatches
        # before bundle materialisation, credentials, and runner submission.
        if job.kind == IMAGE_BUILD_KIND:

            async def image_cancel_requested() -> bool:
                # A suspended submitter cancels the build too (Macroscope, PR 239).
                async with self._sessionmaker() as cancellation_session:
                    requested = await cancellation_session.scalar(
                        sa.select(JobSubmission.cancel_requested_at).where(
                            JobSubmission.job_id == job.job_id
                        )
                    )
                    suspended = await self._owner_suspended(cancellation_session, job)
                return requested is not None or suspended

            terminal_stream_state: LiveStreamState | None = None
            try:
                terminal_stream_state = await process_image_build(
                    session,
                    job,
                    catalog_root=self._settings.mcp_catalog_root,
                    output_root=(
                        self._services.settings.runner_work_dir / "image-builds"
                    ),
                    watcher=self._trial_watcher,
                    cancel_requested=image_cancel_requested,
                )
            except store.StaleLease:
                raise
            except Exception as exc:  # noqa: BLE001 -- durable retry boundary
                logger.exception("failed to compose image for job %s", job.job_id)
                await store.nack(
                    session,
                    job,
                    error=f"image build failed: {type(exc).__name__}: {exc}",
                    retry_in_seconds=self._settings.retry_backoff_seconds,
                )
                if job.status is RunStatus.FAILED:
                    terminal_stream_state = LiveStreamState.FAILED
            await session.commit()
            if terminal_stream_state is not None and finish_image_build_progress(
                job,
                watcher=self._trial_watcher,
                state=terminal_stream_state,
            ):
                job.image_build_progress_terminalized_at = datetime.now(UTC)
            return job

        # Either kind of job names a bundle directory that only exists once the
        # bytes are pulled out of the store. Done here rather than at enqueue
        # because the process that runs Harbor is the one that has to have
        # Harbor's inputs on a filesystem it can see (D12).
        try:
            if job.attempts == 1:
                # Seal the prelaunch baseline before preparation can fail and retry.
                await self._capture_log_redaction_context(
                    session, job, JobSpec(job_id=job.job_id, harbor_job_config={})
                )
                await session.commit()
            if job.kind == GATE_KIND:
                # The gate has a `validity_gate_runs` row naming the task, and
                # checking it here is what stops a gate result being written
                # against bytes it did not grade -- so it keeps its own path.
                await prepare_gate_run(session, job, storage=self._services.storage)
            elif job.kind == TRIAL_ANALYZE_KIND:
                api_settings = get_api_settings()

                async def commit_analysis_claim() -> None:
                    try:
                        await session.commit()
                    except Exception:
                        await session.rollback()
                        await session.refresh(job)
                        raise

                await prepare_trial_analysis(
                    session,
                    job,
                    storage=self._services.storage,
                    artifact_cache_root=(
                        self._services.settings.bundle_root / "trial-artifacts"
                    ),
                    lane_output_storage=self._lane_output_storage,
                    max_snapshot_bytes=api_settings.trial_artifact_snapshot_max_bytes,
                    max_cache_bytes=api_settings.trial_artifact_cache_max_bytes,
                    max_snapshot_files=api_settings.trial_artifact_snapshot_max_files,
                    max_cache_files=api_settings.trial_artifact_cache_max_files,
                    before_recovery=commit_analysis_claim,
                )
            else:
                if job.environment not in {
                    RunnerEnvironment.GCPBATCH.value,
                    RunnerEnvironment.AWSBATCH.value,
                }:
                    await prepare_task_job(
                        job,
                        storage=self._services.storage,
                        bundle_root=self._services.settings.bundle_root,
                    )
                await prepare_grading_retry(
                    session,
                    job,
                    bundle_root=self._services.settings.bundle_root,
                    storage=self._services.storage,
                )
        except Exception as exc:  # noqa: BLE001 -- unmaterialisable is a nack
            logger.exception("failed to materialise bundle for %s", job.job_id)
            failure_stage = _retry_failure_stage(job)
            await self._nack(
                session,
                job,
                error=f"bundle unavailable: {type(exc).__name__}: {exc}",
                failure_reason=(
                    "source_evidence_invalid"
                    if failure_stage == "grader"
                    else "bundle_unavailable"
                ),
                failure_retryable=failure_stage == "agent",
            )
            return job

        # Cancellation may have arrived during bundle materialisation. This
        # second read prevents a launch whenever intent is already durable.
        await session.refresh(job, attribute_names=["cancel_requested_at"])
        if job.cancel_requested_at is not None:
            if cancellation_attempts is not None:
                cancellation_attempts.add(job.job_id)
            await self._finish_cancellation(session, job)
            return job

        # The credential is resolved *here*, one step before the subprocess --
        # not at enqueue, where the plaintext would sit in a queue row for as
        # long as the job waited. The vault is the only path to it: reading
        # `~/.codex/auth.json` from the runner would ignore whose job this is
        # and record provenance that is a guess (SPEC 5.3c, ticket 101).
        bindings = {b.role: b.credential_id for b in job.credentials}
        if bindings and job.submitted_by is None:
            # Every other credential failure in this block nacks with a reason;
            # this one used to fall through an `and` and launch the job
            # uncredentialed, which is an invisible downgrade to a
            # platform-metered run for a job that asked for BYO. A credential is
            # scoped to a user, so a job naming one without naming a submitter
            # is unresolvable rather than unprivileged -- refuse it.
            await self._nack(
                session,
                job,
                error=(
                    "credential unusable: job names a credential but has no "
                    "submitted_by to scope it to"
                ),
                failure_reason="credential_configuration",
                failure_retryable=False,
            )
            return job

        credentials: dict[CredentialRole, CredentialMaterial] = {}
        if bindings and job.submitted_by is not None:
            try:
                # Resolve each role separately: the agent drives the harness
                # and the verifier's judge authenticates independently (R24).
                # Resolved *here*, one step before the subprocess -- not at
                # enqueue, where plaintext would sit in a row while queued.
                credentials = await resolve_job_credentials(
                    session,
                    self._services.secrets,
                    bindings=bindings,
                    user_id=job.submitted_by,
                )
            except (
                CredentialUnusable,
                CredentialForbidden,
                CredentialNotFound,
                CredentialRolesConflict,
            ) as exc:
                # A nack rather than a crash, and the message is the reason:
                # "expired", "revoked", and "no verified mapping" are
                # different things a contributor fixes in different ways.
                logger.warning("credential unusable for job %s: %s", job.job_id, exc)
                await self._nack(
                    session,
                    job,
                    error=f"credential unusable: {exc}",
                    failure_reason="credential_unusable",
                    failure_retryable=False,
                )
                return job

        model_route = _persisted_model_route(job)
        if model_route is not None and (
            bindings.get(CredentialRole.AGENT) != model_route.credential_id
            or credentials.get(CredentialRole.AGENT) is None
        ):
            await self._nack(
                session,
                job,
                error=(
                    "model route credential binding does not match the "
                    "runnable credential"
                ),
                failure_reason="credential_configuration",
                failure_retryable=False,
            )
            return job

        try:
            runner = self._runner_for(job)
            if job.runner_contract_digest is not None:
                from ge_api.services.run_group_lanes import _reset_if_rebuilt
                from ge_core.adapters.aws_batch_runner import AwsBatchRunner
                from ge_core.adapters.gcp_batch_runner import GcpBatchRunner

                if isinstance(runner, (GcpBatchRunner, AwsBatchRunner)):
                    await _reset_if_rebuilt(
                        runner, session, self._services, job.environment
                    )

        except UnservedEnvironment as exc:
            await self._nack(
                session,
                job,
                error=str(exc),
                failure_reason="environment_configuration",
                failure_retryable=False,
            )
            return job

        environment_kwargs = dict(job.environment_kwargs)
        if environment_kwargs:
            environment_kwargs["dataset"] = await store.task_org(session, job)
        try:
            gateway_runtime = await self._gateway_runtime(session, job)
            if job.gateway_launch_retries:
                job.gateway_launch_retries = 0
        except store.StaleLease:
            raise
        except Exception as exc:  # noqa: BLE001 -- missing route material refuses launch
            transient = isinstance(exc, LiteLlmProxyError) and not isinstance(
                exc, LiteLlmProxyContractError
            )
            error = f"gateway route unusable: {type(exc).__name__}: {exc}"
            if transient:
                assert isinstance(exc, LiteLlmProxyError)
                status_code = exc.status_code
                if status_code is not None and status_code < 500:
                    # Only a status-less or 5xx failure is an outage; a rate
                    # limit keeps its own reason, any other 3xx/4xx keeps the
                    # plain nack (Codex, PR 422 r2/r3).
                    await self._nack(
                        session,
                        job,
                        error=error,
                        failure_reason=(
                            "rate_limit" if status_code == 429 else "gateway_transport"
                        ),
                        failure_retryable=True,
                    )
                else:
                    await self._retry_gateway_transport_launch(
                        session, job, error=error
                    )
            else:
                await store.fail_unstarted_launch(
                    session,
                    job,
                    error=error,
                    failure_reason=(
                        "environment_configuration"
                        if isinstance(exc, GatewayUnreachableFromLane)
                        else "credential_unusable"
                    ),
                    failure_retryable=False,
                )
            return job
        spec = JobSpec(
            job_id=job.job_id,
            harbor_job_config=job.harbor_job_config,
            environment=job.environment,
            environment_kwargs=environment_kwargs,
            submitted_by=job.submitted_by,
            litellm_key=job.litellm_key,
            gateway_runtime=gateway_runtime,
            gateway_credential_source=(
                CredentialSource.BYO_API_KEY
                if job.gateway_route is not None
                and job.gateway_route.funding_route == "byo_api_key"
                else None
            ),
            # Non-secret selectors like `REWARDKIT_JUDGE`. Submission validates
            # exact registered pairs, and the runner repeats the check at the
            # process boundary so even a raw insert cannot smuggle a credential.
            extra_env={row.name: row.value for row in job.env},
            credential=credentials.get(CredentialRole.AGENT),
            judge_credential=credentials.get(CredentialRole.JUDGE),
            model_route=model_route,
        )
        # Persist the exact tier selected for this process before external IO;
        # terminal ingest must not re-derive provenance from mutable metadata.
        job.credential_source = spec.credential_source
        await session.commit()
        try:
            if self._placement_observer(job, runner) is not None:
                spec = await self._with_placement_candidate(session, job, runner, spec)
            # Materialisation, credentials and placement take long enough for a
            # suspension to land; recheck right before the side effect (CodeRabbit).
            if await self._owner_suspended(session, job):
                # A prepared gateway route is released by the terminal sweep; the
                # regrade wrapper has no sweep, so discard it here.
                await self._discard_grading_retry_wrapper(job)
                await store.fail_unstarted_launch(
                    session,
                    job,
                    error=_OWNER_INACTIVE_ERROR,
                    failure_reason="owner_inactive",
                    failure_retryable=False,
                    failure_stage=_retry_failure_stage(job),
                )
                await session.commit()
                return job
            await self._capture_log_redaction_context(session, job, spec)
            await session.commit()
            await session.refresh(job, attribute_names=["cancel_requested_at"])
            if job.cancel_requested_at is not None:
                if cancellation_attempts is not None:
                    cancellation_attempts.add(job.job_id)
                await self._finish_cancellation(session, job)
                return job
            handle = await self._with_observer(job, runner, runner.submit, spec)
        except PlacementDecisionUnresolvable as exc:
            await self._nack(
                session,
                job,
                error=str(exc),
                failure_reason="environment_configuration",
                failure_retryable=False,
            )
            return job
        except LocalImageUnavailable as exc:
            await self._discard_grading_retry_wrapper(job)
            await store.fail_unstarted_launch(
                session,
                job,
                error=str(exc),
                failure_reason="environment_image_unavailable",
                failure_retryable=False,
                failure_stage=_retry_failure_stage(job),
            )
            return job
        except EvidenceCleanupIncomplete as exc:
            cleanup = exc.cleanup
            if cleanup.progressed:
                job.terminalization_attempts = 0
                cleanup_error = "prior evidence cleanup incomplete"
            else:
                job.terminalization_attempts += 1
                cleanup_error = (
                    "prior evidence cleanup blocked by provider liveness"
                    if cleanup.provider_blocked
                    else "prior evidence cleanup made no progress"
                )
            if job.terminalization_attempts >= job.max_attempts:
                logger.warning(
                    "prelaunch cleanup exhausted automatic retries for %s; "
                    "retained state requires janitor or manual remediation",
                    job.job_id,
                )
                await store.fail_unstarted_launch(
                    session,
                    job,
                    error=cleanup_error,
                    failure_stage=_retry_failure_stage(job),
                )
                return job
            logger.warning(
                "deferred launch while prior evidence cleanup resumes for %s",
                job.job_id,
            )
            await store.defer_unstarted_launch(
                session,
                job,
                error=cleanup_error,
                retry_in_seconds=self._settings.retry_backoff_seconds,
            )
            return job
        except Exception as exc:  # noqa: BLE001 -- a launch failure is a nack
            job.terminalization_attempts = 0
            logger.exception("failed to launch job %s", job.job_id)
            await self._nack(session, job, error=f"{type(exc).__name__}: {exc}")
            return job

        job.terminalization_attempts = 0
        await store.record_handle(
            session,
            job,
            external_ref=handle.external_ref,
            output_dir=str(handle.output_dir) if handle.output_dir else None,
        )
        # A request can commit while runner.submit is in flight. Persist the
        # handle first, then observe that intent and let this owning worker
        # cancel the just-launched runtime without waiting for another tick.
        await session.refresh(job, attribute_names=["cancel_requested_at"])
        if job.cancel_requested_at is None and await self._owner_suspended(
            session, job
        ):
            # A suspension committed during runner.submit is a platform cancel
            # of the just-launched runtime (Macroscope, PR 239).
            job.cancel_requested_at = datetime.now(UTC)
            job.last_error = _OWNER_INACTIVE_ERROR
            await session.flush()
        if job.cancel_requested_at is not None:
            if cancellation_attempts is not None:
                cancellation_attempts.add(job.job_id)
            await self._finish_cancellation(session, job)
        logger.info(
            "launched job %s ref=%s output=%s",
            job.job_id,
            handle.external_ref,
            handle.output_dir,
        )
        return job

    def _cached_liveness(
        self, references: set[str]
    ) -> tuple[dict[str, bool], set[str]]:
        """Verdicts still inside their TTL, and the references needing a probe."""
        now = time.monotonic()
        cached = {
            reference: dead
            for reference, (expires, dead) in self._image_liveness_cache.items()
            if reference in references and expires > now
        }
        return cached, references - set(cached)

    def _liveness_with_cache(
        self, liveness: ImageLiveness | None, cached: dict[str, bool]
    ) -> ImageLiveness | None:
        """One probe for the references no cached verdict covers (432)."""
        if liveness is None:
            return None

        async def probe(references: set[str]) -> set[str]:
            unknown = references - set(cached)
            verdicts = dict(cached)
            if unknown:
                dead = await liveness(unknown)
                expires = time.monotonic() + _IMAGE_LIVENESS_CACHE_SECONDS
                for reference in unknown:
                    verdicts[reference] = reference in dead
                    self._image_liveness_cache[reference] = (
                        expires,
                        verdicts[reference],
                    )
            return {
                reference for reference in references if verdicts.get(reference, False)
            }

        return probe

    async def _resolve_sandbox_preflight(
        self, session: AsyncSession, job: JobSubmission
    ) -> bool:
        """427: probe the images frozen at submit (never re-resolve a mapping);
        the probe fails open within 30 s. True when this claim is spent: a dead
        image failed the job, or the tick's one probe is already spent (432)."""
        started = time.monotonic()
        frozen = {row.reference: row.registry_reference for row in job.sandbox_images}
        liveness = image_liveness_from_settings(
            get_api_settings(), self._services.settings
        )
        cached, _unknown = self._cached_liveness(set(frozen.values()))
        _live, stale = await demote_stale_images(
            frozen, self._liveness_with_cache(liveness, cached)
        )
        logger.info(
            "run-group preflight stage=liveness_probe context=%s elapsed_ms=%d",
            job.job_id,
            round((time.monotonic() - started) * 1000),
        )
        if stale:
            task = await session.get(Task, job.task_id) if job.task_id else None
            dataset = task.org if task is not None else "<dataset>"
            await store.fail_unstarted_launch(
                session,
                job,
                error=(
                    f"sandbox image(s) {', '.join(stale)} are no longer live in "
                    f"the registry; run `ge-ingest dataset-images publish {dataset}` "
                    "to republish them, then resubmit"
                ),
                failure_reason="sandbox_preflight_failed",
                failure_retryable=False,
            )
            return True
        job.sandbox_preflight_pending_at = None
        job.last_error = None
        await session.flush()
        return False

    async def _recheck_image_publish(
        self, session: AsyncSession, job: JobSubmission
    ) -> bool:
        """One tick of 422's held-job wait: True when this claim is spent (deferred or
        failed), False once images are mapped and the same claim goes on to launch."""
        workflow_id = job.pending_image_publish_workflow_id
        assert workflow_id is not None
        dataset = job.pending_image_publish_dataset or "the dataset"
        if self._image_publish_client is None:
            self._image_publish_client = TemporalDatasetWorkflowClient(
                self._services.settings.temporal
            )
        try:
            publish_status = await self._image_publish_client.poll_images(
                workflow_id, run_id=job.pending_image_publish_run_id
            )
        except Exception as exc:  # noqa: BLE001 -- a Temporal outage must not strand the claim
            # CodeRabbit r1: the poll escaping here left the job RUNNING with a
            # spent attempt until the lease expired.
            await store.defer_unstarted_launch(
                session,
                job,
                error=(
                    f"image publish {workflow_id} poll failed: "
                    f"{type(exc).__name__}: {exc}"
                ),
                retry_in_seconds=self._settings.retry_backoff_seconds,
            )
            return True
        # 472: the ceiling bounds a publish still in flight (or one being restarted),
        # never a completed one; a job queued behind quota past it still launches.
        past_deadline = (
            job.pending_image_publish_deadline_at is not None
            and datetime.now(UTC) >= job.pending_image_publish_deadline_at
        )
        # A held run that failed for an outage may already be superseded by another
        # job's successful restart of the same workflow id (PR 453 review).
        superseded = (
            publish_status.done
            and publish_status.failed
            and publish_status.retryable
            and await self._newer_publish_succeeded(workflow_id)
        )
        if past_deadline and (
            not publish_status.done
            or (publish_status.failed and publish_status.retryable and not superseded)
        ):
            await store.fail_unstarted_launch(
                session,
                job,
                error=(
                    f"publishing {dataset!r} images did not finish in time; "
                    f"run `ge-ingest dataset-images publish {dataset}`"
                ),
                failure_reason="image_publish_timeout",
                failure_retryable=False,
            )
            return True
        if not publish_status.done:
            await store.defer_unstarted_launch(
                session,
                job,
                error=f"waiting for image publish {workflow_id}",
                retry_in_seconds=self._settings.retry_backoff_seconds,
            )
            return True
        cause = shape_scrub(publish_status.error or "")[:1000]
        if publish_status.failed and publish_status.retryable:
            if not superseded:
                return await self._restart_image_publish(
                    session, job, workflow_id, cause
                )
        elif publish_status.failed:
            # Not retryable as a job: a bare clone would launch unresolved tags.
            await store.fail_unstarted_launch(
                session,
                job,
                error=f"image publish {workflow_id} failed: {cause}",
                failure_reason="image_publish_failed",
                failure_retryable=False,
            )
            return True
        digest: str | None = None
        for entry in job.harbor_job_config.get("tasks") or []:
            raw = entry.get("path") if isinstance(entry, dict) else None
            digest = digest_from_bundle_path(raw) if raw else None
            if digest:
                break
        local_refs = (
            local_image_references(
                await materialise_bundle(
                    self._services.storage,
                    digest,
                    self._services.settings.bundle_root,
                )
            )
            if digest
            else []
        )
        mapping, unmapped = (
            await registry_image_map(session, local_refs) if local_refs else ({}, [])
        )
        if digest is None or unmapped:
            await store.fail_unstarted_launch(
                session,
                job,
                error=(
                    f"image publish {workflow_id} completed but "
                    f"{', '.join(unmapped) or 'the task bundle'} is still "
                    f"unresolved; run `ge-ingest dataset-images publish {dataset}`"
                ),
                failure_reason="image_publish_incomplete",
                failure_retryable=False,
            )
            return True
        for reference, registry in mapping.items():
            session.add(
                JobSandboxImage(
                    job_id=job.job_id,
                    reference=reference,
                    registry_reference=registry,
                )
            )
        job.pending_image_publish_workflow_id = None
        job.pending_image_publish_run_id = None
        job.pending_image_publish_dataset = None
        job.pending_image_publish_deadline_at = None
        job.last_error = None
        await session.flush()
        await session.refresh(job, attribute_names=["sandbox_images"])
        return False

    async def _newer_publish_succeeded(self, workflow_id: str) -> bool:
        """Many held jobs share one failed run id; once one of them restarted the
        publish and it finished, the rest launch from it and start nothing."""
        assert self._image_publish_client is not None
        try:
            latest = await self._image_publish_client.poll_images(workflow_id)
        except Exception:  # noqa: BLE001 -- unknown is not success; the restart decides
            return False
        return latest.done and not latest.failed

    async def _restart_image_publish(
        self,
        session: AsyncSession,
        job: JobSubmission,
        workflow_id: str,
        cause: str | None,
    ) -> bool:
        """Start the publish again and hold the job on the new run. A replacement
        inherits its source's failed run (`pending_publish_hold`) and recovers here."""
        assert self._image_publish_client is not None
        dataset = job.pending_image_publish_dataset
        error = f"image publish {workflow_id} failed ({cause}); "
        try:
            if dataset is None:
                raise ValueError("the held job names no dataset")
            started = await self._image_publish_client.start_images(
                dataset, force=workflow_id.split("/")[1:2] == ["force"]
            )
        except Exception as exc:  # noqa: BLE001 -- a Temporal outage must not strand the claim
            error += f"restart failed: {type(exc).__name__}: {exc}"
        else:
            job.pending_image_publish_run_id = started.run_id
            error += "started again"
        await store.defer_unstarted_launch(
            session,
            job,
            error=error,
            retry_in_seconds=self._settings.retry_backoff_seconds,
        )
        return True

    @staticmethod
    async def _owner_suspended(session: AsyncSession, job: JobSubmission) -> bool:
        """Fresh read of the durable owner row; a missing row is not a suspension."""
        if job.submitted_by is None:
            return False
        owner = await session.get(User, job.submitted_by, populate_existing=True)
        return owner is not None and not owner.is_active

    _GATEWAY_LAUNCH_RETRY_LIMIT = 5

    async def _retry_gateway_transport_launch(
        self, session: AsyncSession, job: JobSubmission, *, error: str
    ) -> None:
        """418 finding 3: bounded, backed-off launch retries for a transient
        gateway outage, so the trial (never started) waits instead of failing."""
        attempt = job.gateway_launch_retries + 1
        if attempt >= self._GATEWAY_LAUNCH_RETRY_LIMIT:
            logger.error(
                "gateway transport retry budget exhausted for %s after %d attempts: %s",
                job.job_id,
                attempt,
                error,
            )
            # A regrade that dies here is a grader-stage failure and must not
            # leave its regrade wrapper behind (Codex, PR 422).
            await self._discard_grading_retry_wrapper(job)
            await store.fail_unstarted_launch(
                session,
                job,
                error=error,
                failure_reason="gateway_transport",
                failure_retryable=True,
                failure_stage=_retry_failure_stage(job),
            )
            return
        # Written under the claim's lease and flushed with the deferral, so
        # whichever worker claims next continues the same budget.
        job.gateway_launch_retries = attempt
        backoff_seconds = min(60 * 2 ** (attempt - 1), 300)
        next_attempt_at = datetime.now(UTC) + timedelta(seconds=backoff_seconds)
        logger.warning(
            "gateway transport retry %d/%d for %s, next attempt at %s: %s",
            attempt,
            self._GATEWAY_LAUNCH_RETRY_LIMIT - 1,
            job.job_id,
            next_attempt_at.isoformat(),
            error,
        )
        await store.defer_unstarted_launch(
            session,
            job,
            error=f"{error}; retrying at {next_attempt_at.isoformat()}",
            retry_in_seconds=backoff_seconds,
        )

    async def _nack(
        self,
        session: AsyncSession,
        job: JobSubmission,
        *,
        error: str,
        failure_reason: str = "runner_transport",
        failure_retryable: bool = True,
    ) -> None:
        """Return work to the queue, destroying its material if this is the end.

        `store.nack` fails the job outright once attempts are exhausted, and
        that transition is terminal -- nothing looks at the row again. But the
        credential file was written just before `Popen`, so a launch that keeps
        failing left a live OAuth bundle on disk permanently: `poll` never sees
        a job that never reached RUNNING, and the lease sweep never sees one
        whose lease was already released.

        `store.claim` already charged the current launch attempt. Cleanup owns
        only a failure whose current attempt reached the launch bound.
        """
        failure_stage = _retry_failure_stage(job)
        if failure_stage == "grader" and failure_reason == "runner_transport":
            failure_reason = "grader_transport"
        if job.attempts < job.max_attempts:
            await self._discard_grading_retry_wrapper(job)
            await store.nack(
                session,
                job,
                error=error,
                retry_in_seconds=self._settings.retry_backoff_seconds,
                failure_reason=failure_reason,
                failure_retryable=failure_retryable,
                failure_stage=failure_stage,
            )
            return
        if await self._runtime_may_be_live(job):
            job.last_error = (
                f"{error}; runtime cleanup deferred: shutdown is not proven"
            )
            await store.heartbeat(
                session, job, lease_seconds=self._settings.lease_seconds
            )
            return
        await self._finish_exhausted_launch_cleanup(
            session,
            job,
            error=error,
            failure_reason=failure_reason,
            failure_retryable=failure_retryable,
            failure_stage=failure_stage,
            cleanup=await self._discard_run_secrets(job),
        )

    async def _finish_exhausted_launch_cleanup(
        self,
        session: AsyncSession,
        job: JobSubmission,
        *,
        error: str,
        failure_reason: str,
        failure_retryable: bool,
        failure_stage: str,
        cleanup: EvidenceCleanupResult,
    ) -> None:
        """Bound retained-state cleanup after the final launch failure."""

        launch_error = error.partition("; runtime cleanup ")[0]
        if cleanup.complete:
            await self._discard_grading_retry_wrapper(job)
            await store.nack(
                session,
                job,
                error=launch_error,
                failure_reason=failure_reason,
                failure_retryable=failure_retryable,
                failure_stage=failure_stage,
            )
            return
        if cleanup.progressed:
            job.terminalization_attempts = 0
            job.last_error = (
                f"{launch_error}; runtime cleanup incomplete; "
                "launch failure finalization will resume"
            )
            await store.heartbeat(
                session, job, lease_seconds=self._settings.lease_seconds
            )
            return

        job.terminalization_attempts += 1
        reason = (
            "runtime cleanup blocked by provider liveness"
            if cleanup.provider_blocked
            else "runtime cleanup made no progress"
        )
        job.last_error = f"{launch_error}; {reason}"
        if job.terminalization_attempts >= job.max_attempts:
            logger.warning(
                "launch cleanup exhausted automatic retries for %s; "
                "retained state requires janitor or manual remediation",
                job.job_id,
            )
            await self._discard_grading_retry_wrapper(job)
            await store.nack(
                session,
                job,
                error=launch_error,
                failure_reason=failure_reason,
                failure_retryable=failure_retryable,
                failure_stage=failure_stage,
            )
            return
        await store.heartbeat(session, job, lease_seconds=self._settings.lease_seconds)

    async def _lane_output_storage(
        self, job: JobSubmission, phase: str
    ) -> ObjectStorage | None:
        """445: read side of a batch phase's output bucket (the API's own opener)."""
        return await lane_output_storage_for(
            self._services.settings, self._services.secrets, self._services.storage
        )(job, phase)

    async def _discard_run_secrets(self, job: JobSubmission) -> EvidenceCleanupResult:
        """Destroy local material off-loop without widening the runner protocol.

        LocalHarborRunner returns a typed bounded-pass result. Legacy and fake
        runners still return ``None`` and therefore retain their prior complete
        cleanup semantics.
        """
        discard = self._runner_attr(job, "discard_secrets")
        if discard is None:
            return EvidenceCleanupResult(complete=True, progressed=False)
        try:
            cleanup = await asyncio.to_thread(discard, job.job_id)
        except Exception:  # noqa: BLE001 -- cleanup must not fail a finished job
            logger.warning("could not discard run secrets for %s", job.job_id)
            return EvidenceCleanupResult(complete=False, progressed=False)
        if isinstance(cleanup, EvidenceCleanupResult):
            return cleanup
        return EvidenceCleanupResult(
            complete=cleanup is not False,
            progressed=False,
        )

    async def _discard_grading_retry_wrapper(self, job: JobSubmission) -> None:
        if job.retry_of_trial_id is None:
            return
        wrapper = (
            self._services.settings.bundle_root.parent
            / "regrade-sources"
            / str(job.job_id)
        )
        # 457: the trial `_shipped_trial_dir` rebuilt from the bucket sits beside it.
        rebuilt = shipped_regrade_root(self._services.settings.bundle_root, job.job_id)
        for tree in (wrapper, rebuilt):
            try:
                await asyncio.to_thread(_remove_grading_retry_wrapper, tree)
            except FileNotFoundError:
                continue
            except OSError:
                logger.warning("could not discard grading retry wrapper for %s", tree)

    async def _ack_terminal(
        self,
        session: AsyncSession,
        job: JobSubmission,
        *,
        status: RunStatus,
    ) -> None:
        await store.ack(session, job, status=status)
        await self._release_gateway_route(job)
        await self._discard_grading_retry_wrapper(job)

    async def _runtime_may_be_live(self, job: JobSubmission) -> bool:
        """Fail closed when a durable local runtime is active or unprovable."""
        state = await self._runtime_state(job)
        if state is None:
            return False
        return state is not RuntimeState.INACTIVE

    async def _runtime_state(self, job: JobSubmission) -> RuntimeState | None:
        """Return durable runtime proof, treating probe failure as unknown."""
        probe = self._runner_attr(job, "runtime_state")
        if probe is None:
            return None
        try:
            if "external_ref" in inspect.signature(probe).parameters:
                # The durable column outlives a lost local handle (KTD13).
                raw_state = await probe(job.job_id, external_ref=job.external_ref)
            else:
                raw_state = await probe(job.job_id)
        except Exception:  # noqa: BLE001 -- inability to prove stopped is live
            logger.warning("could not prove runtime shutdown for %s", job.job_id)
            return RuntimeState.UNKNOWN
        try:
            return RuntimeState(raw_state)
        except (TypeError, ValueError):
            logger.warning("runner returned unknown runtime state for %s", job.job_id)
            return RuntimeState.UNKNOWN

    async def _recover_uncommitted_local_handle(
        self, session: AsyncSession, job: JobSubmission
    ) -> bool:
        """Recover a runner handle written before the database commit.

        LocalRunner durably writes ``handle.json`` before returning from
        ``submit``. A worker crash can therefore lose the subsequent database
        update while Harbor keeps running or completes. Only expired leases
        call this method, so a second worker never interferes with a live
        pre-launch reservation.

        ``True`` means the row was handled and must not enter ordinary reclaim.
        A malformed or identity-mismatched durable handle is handled by
        heartbeat too: uncertainty is never permission to launch again.
        """
        if job.external_ref is not None:
            return False
        durable, invalid = self._read_valid_durable_handle(job)
        if durable is None and not invalid:
            return False
        if invalid:
            await store.heartbeat(
                session, job, lease_seconds=self._settings.lease_seconds
            )
            return True
        assert durable is not None

        await store.record_handle(
            session,
            job,
            external_ref=durable.external_ref,
            output_dir=str(durable.output_dir) if durable.output_dir else None,
        )
        await self.poll(session, job)
        return True

    def _read_valid_durable_handle(
        self, job: JobSubmission
    ) -> tuple[RunHandle | None, bool]:
        """Return a strictly job-bound persisted handle and invalidity flag."""
        read_handle = self._runner_attr(job, "read_handle")
        if read_handle is None:
            return None, False
        try:
            durable = read_handle(job.job_id)
        except Exception:  # noqa: BLE001 -- malformed state fails closed
            logger.exception("could not rehydrate runner handle for %s", job.job_id)
            return None, True
        if durable is None:
            return None, False
        if not isinstance(durable, RunHandle) or durable.job_id != job.job_id:
            logger.warning("runner returned invalid durable handle for %s", job.job_id)
            return None, True
        external_ref = durable.external_ref
        if not isinstance(external_ref, str) or not external_ref.strip():
            logger.warning("runner returned invalid durable handle for %s", job.job_id)
            return None, True
        return durable.model_copy(update={"external_ref": external_ref.strip()}), False

    async def _finish_cancellation(
        self, session: AsyncSession, job: JobSubmission
    ) -> PollOutcome:
        """Prove shutdown, destroy credentials, and terminalize a request."""
        handle = RunHandle(
            job_id=job.job_id,
            status=RunStatus.RUNNING,
            external_ref=job.external_ref,
            output_dir=Path(job.output_dir) if job.output_dir else None,
            started_at=job.started_at,
        )
        if job.terminal_status is not None:
            return await self._claim_and_finish_observed_terminal(
                session, job, handle, _terminal_handle_from_row(job, handle)
            )
        runtime_state = await self._runtime_state(job)
        if runtime_state is RuntimeState.UNKNOWN:
            await store.heartbeat(
                session, job, lease_seconds=self._settings.lease_seconds
            )
            return PollOutcome(
                job_id=job.job_id,
                status=RunStatus.RUNNING,
                error="cancellation deferred; runtime identity is unproven",
            )

        rehydrated: RunHandle | None = None
        invalid_handle = False
        if runtime_state is RuntimeState.INACTIVE:
            rehydrated, invalid_handle = self._read_valid_durable_handle(job)
            if invalid_handle:
                await store.heartbeat(
                    session, job, lease_seconds=self._settings.lease_seconds
                )
                return PollOutcome(
                    job_id=job.job_id,
                    status=RunStatus.RUNNING,
                    error="terminal status unproven: invalid durable handle",
                )
            if rehydrated is not None:
                await store.record_handle(
                    session,
                    job,
                    external_ref=rehydrated.external_ref,
                    output_dir=(
                        str(rehydrated.output_dir) if rehydrated.output_dir else None
                    ),
                )

        if runtime_state is RuntimeState.INACTIVE and (
            job.external_ref is not None or rehydrated is not None
        ):
            # The runtime may have completed between the user's request and
            # this poll. Cancellation intent cannot erase trials that are
            # already paid for: inspect the durable handle and route a real
            # terminal result through the ordinary ingest path.
            try:
                current = await self._runner_status(job, rehydrated or handle)
            except Exception as exc:  # noqa: BLE001 -- retry under the lease
                logger.exception(
                    "terminal status check failed during cancellation for %s",
                    job.job_id,
                )
                await store.heartbeat(
                    session, job, lease_seconds=self._settings.lease_seconds
                )
                return PollOutcome(
                    job_id=job.job_id,
                    status=RunStatus.RUNNING,
                    error=f"terminal status unproven: {type(exc).__name__}: {exc}",
                )
            if current.status in (RunStatus.PENDING, RunStatus.RUNNING):
                await store.heartbeat(
                    session, job, lease_seconds=self._settings.lease_seconds
                )
                return PollOutcome(
                    job_id=job.job_id,
                    status=RunStatus.RUNNING,
                    error=(
                        "cancellation deferred; inactive runtime has no terminal result"
                    ),
                )
            return await self._claim_and_finish_observed_terminal(
                session, job, rehydrated or handle, current
            )

        # An external handle, or a probe that found a residual runtime before
        # the handle was persisted, must be explicitly cancelled. No handle
        # plus an inactive (or unavailable) probe is the never-launched case.
        if runtime_state is RuntimeState.ACTIVE or (
            runtime_state is None and job.external_ref is not None
        ):
            try:
                cancelled = await self._runner_cancel(job, handle)
            except Exception as exc:  # noqa: BLE001 -- retry under the lease
                logger.exception("cancellation failed for job %s", job.job_id)
                await store.heartbeat(
                    session, job, lease_seconds=self._settings.lease_seconds
                )
                return PollOutcome(
                    job_id=job.job_id,
                    status=RunStatus.RUNNING,
                    error=f"cancellation failed: {type(exc).__name__}: {exc}",
                )
            if cancelled.status in (
                RunStatus.SUCCEEDED,
                RunStatus.FAILED,
                RunStatus.CANCELLED,
            ):
                return await self._claim_and_finish_observed_terminal(
                    session, job, handle, cancelled
                )
            if cancelled.status is not RunStatus.CANCELLED:
                await store.heartbeat(
                    session, job, lease_seconds=self._settings.lease_seconds
                )
                return PollOutcome(
                    job_id=job.job_id,
                    status=RunStatus.RUNNING,
                    error="cancellation deferred; runner did not confirm shutdown",
                )

        cleanup = await self._discard_run_secrets(job)
        if not cleanup.complete:
            if cleanup.progressed:
                job.terminalization_attempts = 0
                await store.heartbeat(
                    session, job, lease_seconds=self._settings.lease_seconds
                )
                return PollOutcome(
                    job_id=job.job_id,
                    status=RunStatus.RUNNING,
                    error="runtime cleanup incomplete; cancellation will resume",
                )
            return await self._retry_cancellation_cleanup(session, job, cleanup)
        await self._ack_terminal(session, job, status=RunStatus.CANCELLED)
        await self._discard_run_output(session, job)
        return PollOutcome(job_id=job.job_id, status=RunStatus.CANCELLED)

    async def _retry_cancellation_cleanup(
        self,
        session: AsyncSession,
        job: JobSubmission,
        cleanup: EvidenceCleanupResult,
    ) -> PollOutcome:
        """Bound zero-progress cancellation cleanup without reopening spend."""

        error = (
            "runtime cleanup blocked by provider liveness"
            if cleanup.provider_blocked
            else "runtime cleanup made no progress"
        )
        job.terminalization_attempts += 1
        job.last_error = error
        if job.terminalization_attempts >= job.max_attempts:
            logger.warning(
                "cancellation cleanup exhausted automatic retries for %s; "
                "retained state requires janitor or manual remediation",
                job.job_id,
            )
            await self._ack_terminal(session, job, status=RunStatus.CANCELLED)
            await self._discard_run_output(session, job)
            return PollOutcome(
                job_id=job.job_id,
                status=RunStatus.CANCELLED,
                error=error,
            )
        await store.heartbeat(session, job, lease_seconds=self._settings.lease_seconds)
        await session.commit()
        return PollOutcome(job_id=job.job_id, status=RunStatus.RUNNING, error=error)

    async def _credential_provenance(
        self, session: AsyncSession, job: JobSubmission
    ) -> tuple[CredentialSource, Callable[[str], str], UUID | None]:
        """The tier this job ran under, and a scrubber for its artifacts.

        Two things from one lookup because they need the same row and the same
        secrets, and doing them separately would read the vault twice per job.

        The tier is the immutable pre-launch snapshot of what was injected.

        **A scrubber is always returned, never None.** The exact-value half
        needs the submitter's secrets; the *shape* half needs nothing and is
        the only thing standing between an artifact and a credential the vault
        has never seen -- which is exactly the platform-metered case, where the
        token being echoed came from the host rather than from us. Returning
        None there turned the shape pass off on precisely the path that has no
        other defence.

        **Revoked credentials are included, deliberately.** Revoking is what a
        contributor does when they think a token leaked; doing it while a job
        is running would otherwise build the ingest scrubber without that
        secret and land it in `harbor_payload` -- the one moment the scrubber
        exists for. The material is destroyed on revocation, so a revoked
        credential is skipped by `live_secrets` and the run's own resolved
        secret is what covers it; see the ticket Review for the residual race.
        """
        # **Any role, not just the agent.** The gate's oracle rung binds only a
        # judge -- all of its spend *is* the judge's -- and keying on AGENT
        # meant that job recorded PLATFORM or UNKNOWN, built no scrubber for
        # the submitter's secrets, and passed no credential to ingest. A
        # judge-only BYO run reading back as platform-metered is the D14
        # inversion in its most likely form, because the gate is the path most
        # runs take.
        agent_credential_id = job.credential_for(CredentialRole.AGENT)
        secret_owner_id = agent_credential_id or job.credential_for(
            CredentialRole.JUDGE
        )
        route_credential_id = (
            job.gateway_route.credential_id if job.gateway_route is not None else None
        )
        provenance_id = route_credential_id or (
            None if job.gateway_route is not None else secret_owner_id
        )
        secret_owner_id = secret_owner_id or route_credential_id
        if secret_owner_id is None or job.submitted_by is None:
            source = job.credential_source or CredentialSource.UNKNOWN
            return source, shape_scrub, None

        source = job.credential_source or CredentialSource.UNKNOWN
        secrets = await live_secrets(
            session,
            self._services.secrets,
            user_id=job.submitted_by,
            include_revoked=True,
        )
        if job.gateway_route is not None:
            with contextlib.suppress(SecretNotFound):
                secrets.append(
                    await self._services.secrets.get(job.gateway_route.secret_ref)
                )
        # An unreadable capture raises into the terminal retry, not a partial scrub.
        secrets.extend(await self._captured_redaction_materials(session, job) or [])
        return source, (Scrubber(secrets) if secrets else shape_scrub), provenance_id

    async def _reconcile_model_usage(
        self,
        session: AsyncSession,
        job: JobSubmission,
        status: RunStatus,
        *,
        prior_reconciled_trial_ids: frozenset[UUID] = frozenset(),
    ) -> tuple[ReconciliationResult, ...]:
        route = _persisted_model_route(job)
        if route is None:
            return ()
        targets = {
            (target.harness, target.harbor_model_name): target
            for target in route.targets
        }
        disposition = {
            RunStatus.SUCCEEDED: UsageDisposition.COMPLETED,
            RunStatus.FAILED: UsageDisposition.FAILED,
            RunStatus.CANCELLED: UsageDisposition.CANCELLED,
        }[status]
        trials = list(
            await session.scalars(
                sa.select(Trial)
                .where(Trial.job_id == job.job_id)
                .order_by(Trial.trial_id)
            )
        )
        reconciled: list[ReconciliationResult] = []
        for trial in trials:
            if trial.model_name is None:
                raise ValueError(
                    "terminal Harbor trial has no model for its immutable route"
                )
            target = _route_target_for_trial(
                targets,
                agent_name=trial.agent_name,
                model_name=trial.model_name,
                model_provider=trial.model_provider,
            )
            if target is None:
                raise ValueError(
                    "terminal Harbor trial does not match the immutable model route"
                )
            usage = ObservedModelUsage(
                route_id=route.route_id,
                usage_id=f"trial:{trial.trial_id}",
                disposition=disposition,
                target_ordinal=target.ordinal,
                trial_id=trial.trial_id,
                n_input_tokens=trial.n_input_tokens or 0,
                n_cache_tokens=trial.n_cache_tokens or 0,
                n_output_tokens=trial.n_output_tokens or 0,
                harbor_reported_cost_usd=(
                    Decimal(str(trial.cost_usd)) if trial.cost_usd is not None else None
                ),
            )
            result = await self._services.model_gateway.finish_run(route, usage)
            attribution = await session.get(CostAttribution, trial.trial_id)
            if trial.trial_id in prior_reconciled_trial_ids:
                identical = (
                    attribution is not None
                    and attribution.job_id == job.job_id
                    and attribution.user_id == job.submitted_by
                    and attribution.model_name == trial.model_name
                    and attribution.n_input_tokens == trial.n_input_tokens
                    and attribution.n_cache_tokens == trial.n_cache_tokens
                    and attribution.n_output_tokens == trial.n_output_tokens
                    and attribution.credential_id == route.credential_id
                    and attribution.credential_source == route.credential_source
                    and attribution.cost_usd is not None
                    and attribution.cost_usd == float(result.snapshot_rated_cost_usd)
                    and attribution.cost_measurement_source
                    is CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT
                )
                replay = replace(
                    result,
                    replay=(
                        ReplayDisposition.ALREADY_RECONCILED
                        if identical
                        else ReplayDisposition.CONFLICTING_REPLAY
                    ),
                )
                if not identical:
                    raise ConflictingModelUsageReplay(replay)
                reconciled.append(replay)
                continue
            if attribution is None:
                attribution = CostAttribution(
                    trial_id=trial.trial_id,
                    job_id=job.job_id,
                    user_id=job.submitted_by,
                    model_name=trial.model_name,
                    n_input_tokens=trial.n_input_tokens,
                    n_cache_tokens=trial.n_cache_tokens,
                    n_output_tokens=trial.n_output_tokens,
                    credential_id=route.credential_id,
                    credential_source=route.credential_source,
                )
                session.add(attribution)
            attribution.cost_usd = float(result.snapshot_rated_cost_usd)
            attribution.cost_measurement_source = (
                CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT
            )
            reconciled.append(result)
        return tuple(reconciled)

    async def _finish_terminal(
        self,
        session: AsyncSession,
        job: JobSubmission,
        handle: RunHandle,
        current: RunHandle,
    ) -> PollOutcome:
        """Clean up and persist a terminal Harbor result, cancellation or not."""
        if job.terminalization_attempts >= job.max_attempts:
            return await self._finalize_terminalization_failure(session, job)

        # The Job row and all trial/reward/cost rows committed atomically before
        # cleanup began. A restart or bounded cleanup retry must not re-read
        # private state that cleanup may already have partially destroyed.
        if await session.get(Job, job.job_id, populate_existing=True) is not None:
            return await self._cleanup_and_ack_terminal(
                session, job, current, ingested=None
            )

        # Capture persistence identities before ingest upserts Harbor's current
        # observations. Existing rows are the durable replay arbiter; rows first
        # created below are new reconciliations, not conflicting prior payloads.
        prior_reconciled_trial_ids = frozenset(
            await session.scalars(
                sa.select(CostAttribution.trial_id)
                .join(Trial, Trial.trial_id == CostAttribution.trial_id)
                .where(Trial.job_id == job.job_id)
            )
        )

        # Succeeded, failed, or cancelled: Harbor may have written results, and
        # completed trials are still worth having (and may already be paid for).
        # Ingest first, decide the job's fate second. A cancelled run with no
        # aggregate remains a normal cancellation through the FileNotFound path.
        ingested: IngestSummary | None = None
        try:
            credential_source, scrub, provenance_id = await self._credential_provenance(
                session, job
            )
            terminal_scrub = await self._live_preview_scrubber(session, job)
        except Exception as exc:  # noqa: BLE001 -- never publish without exact scrub
            if not is_schema_programming_error(exc):
                logger.exception(
                    "credential scrubber resolution failed for %s", job.job_id
                )
            return await self._retry_after_terminal_error(
                session,
                job,
                f"credential scrubber resolution failed: {type(exc).__name__}: {exc}",
                cause=exc,
            )

        try:
            result = await self._runner_for(job).collect(handle)
            resolve_task_by_digest = True
            if job.kind == GATE_KIND:
                gate_run = await session.get(ValidityGateRun, job.job_id)
                quality_run = await session.get(DraftQualityCheckRun, job.job_id)
                resolve_task_by_digest = not (
                    quality_run is not None
                    or (gate_run is not None and gate_run.draft_revision_id is not None)
                )
            elif job.kind == TRIAL_ANALYZE_KIND:
                resolve_task_by_digest = False
            elif job.kind == HARBOR_RUN_KIND:
                resolve_task_by_digest = (
                    await session.get(DraftRevisionRun, job.job_id) is None
                )
            byok_identity = _byok_model_identity(job.gateway_route)
            ingested = await ingest_job_result(
                session,
                job.job_id,
                result,
                submitted_by=job.submitted_by,
                litellm_key=job.litellm_key,
                credential_id=provenance_id,
                credential_source=credential_source,
                scrub=scrub,
                output_dir=job.output_dir,
                resolve_task_by_digest=resolve_task_by_digest,
                gateway_usage=await self._gateway_usage(job),
                canonical_model_name=byok_identity[0] if byok_identity else None,
                canonical_model_provider=(byok_identity[1] if byok_identity else None),
                transient_model_alias=(
                    job.gateway_route.deployment_alias
                    if byok_identity and job.gateway_route is not None
                    else None
                ),
            )
        except FileNotFoundError as exc:
            if current.status is RunStatus.SUCCEEDED:
                error = f"harbor reported success but wrote no result: {exc}"
                return await self._retry_after_terminal_error(session, job, error)
        except Exception as exc:  # noqa: BLE001
            if not is_schema_programming_error(exc):
                logger.exception("ingest failed for job %s", job.job_id)
            error = f"ingest failed: {type(exc).__name__}: {exc}"
            return await self._retry_after_terminal_error(
                session, job, error, cause=exc
            )

        if job.kind == GATE_KIND and current.status is not RunStatus.CANCELLED:
            try:
                await record_gate_result(
                    session,
                    job.job_id,
                    run_status=current.status,
                    run_error=current.error,
                    meter=self._services.meter,
                )
            except Exception as exc:  # noqa: BLE001 -- retry terminal bookkeeping
                if not is_schema_programming_error(exc):
                    logger.exception("gate bookkeeping failed for job %s", job.job_id)
                return await self._retry_after_terminal_error(
                    session,
                    job,
                    f"gate bookkeeping failed: {type(exc).__name__}: {exc}",
                    cause=exc,
                )

        if job.kind == TRIAL_ANALYZE_KIND and current.status is not RunStatus.CANCELLED:
            try:
                await record_trial_analysis(
                    session,
                    job.job_id,
                    run_status=current.status,
                    run_error=current.error,
                )
            except Exception as exc:  # noqa: BLE001 -- retry terminal bookkeeping
                if not is_schema_programming_error(exc):
                    logger.exception(
                        "trial analysis bookkeeping failed for %s", job.job_id
                    )
                return await self._retry_after_terminal_error(
                    session,
                    job,
                    f"trial analysis bookkeeping failed: {type(exc).__name__}: {exc}",
                    cause=exc,
                )

        try:
            await self._reconcile_model_usage(
                session,
                job,
                current.status,
                prior_reconciled_trial_ids=prior_reconciled_trial_ids,
            )
        except Exception as exc:  # noqa: BLE001 -- retry terminal reconciliation
            if not is_schema_programming_error(exc):
                logger.exception("model usage reconciliation failed for %s", job.job_id)
            return await self._retry_after_terminal_error(
                session,
                job,
                f"model usage reconciliation failed: {type(exc).__name__}: {exc}",
                cause=exc,
            )

        before_demotion = current
        current = await self._demote_failed_attempts(session, job, current)
        demoted = current is not before_demotion
        await self._reconcile_terminal_previews(
            session,
            job,
            state={
                RunStatus.SUCCEEDED: LiveStreamState.COMPLETE,
                RunStatus.FAILED: LiveStreamState.FAILED,
                RunStatus.CANCELLED: LiveStreamState.CANCELLED,
            }[current.status],
            scrub=terminal_scrub or _reject_untrusted_artifact,
        )

        self._record_provider_metadata(job)
        await self._record_retained_evidence_digests(session, job)
        await self._record_terminal_failure(session, job, current, demoted=demoted)

        # A demotion (166) flips `current` after terminal_status was committed
        # in `_claim_and_finish_observed_terminal`; keep the row in agreement.
        job.terminal_status = current.status
        job.terminal_error = current.error

        # Receipt publication and relational replacement must be durable before
        # irreversible cleanup begins. A crash after this boundary re-enters
        # terminalization and converges idempotently; it never reopens launch.
        await session.commit()

        return await self._cleanup_and_ack_terminal(session, job, current, ingested)

    async def _record_retained_evidence_digests(
        self, session: AsyncSession, job: JobSubmission
    ) -> None:
        # Every worker-local lane retains its tree here (Codex PR 397 r6: gke
        # regrades read this digest when the API cannot see the worker's path).
        if (
            job.kind != HARBOR_RUN_KIND
            or job.environment not in WORKER_LOCAL_ENVIRONMENTS
            or not job.output_dir
        ):
            return
        root = Path(job.output_dir).resolve()
        trials = await session.scalars(
            sa.select(Trial).where(Trial.job_id == job.job_id)
        )
        for trial in trials:
            trial_dir = (root / trial.trial_name).resolve()
            if trial_dir.parent != root:
                continue
            required = (
                trial_dir / "config.json",
                trial_dir / "result.json",
                trial_dir / "artifacts" / "manifest.json",
            )
            if not (trial_dir / "agent").is_dir() or not all(
                path.is_file() for path in required
            ):
                continue
            try:
                # The API's admission bounds apply here too (Codex PR 397 r7).
                trial.artifacts_digest = await asyncio.to_thread(
                    bounded_tree_digest, trial_dir
                )
            except (OSError, LayerManifestError):
                logger.warning(
                    "could not retain evidence digest for trial %s", trial.trial_id
                )

    async def _demote_failed_attempts(
        self, session: AsyncSession, job: JobSubmission, current: RunHandle
    ) -> RunHandle:
        """Harbor calls a job succeeded when its pipeline ran; a job whose every
        trial failed its attempt (166) is failed at that attempt's stage."""
        if current.status is not RunStatus.SUCCEEDED or job.kind != HARBOR_RUN_KIND:
            return current
        outcomes = list(
            await session.execute(
                sa.select(
                    Trial.harbor_payload[ATTEMPT_FAILURE_KEY], Trial.exception_type
                )
                .where(Trial.job_id == job.job_id)
                .order_by(Trial.started_at, Trial.trial_id)
            )
        )
        if not outcomes or not all(
            isinstance(failure, dict) or exception_type is not None
            for failure, exception_type in outcomes
        ):
            return current
        if not all(isinstance(failure, dict) for failure, _ in outcomes):
            # Ordinary Harbor exceptions use the existing terminal failure classifier.
            return current.model_copy(update={"status": RunStatus.FAILED})
        first = outcomes[0][0]
        return current.model_copy(
            update={
                "status": RunStatus.FAILED,
                "error": first.get("message") or first.get("code"),
                "failure_stage": _ATTEMPT_PHASE_STAGE.get(
                    str(first.get("phase")), "agent"
                ),
                "failure_reason": str(first.get("code") or "attempt_failed"),
                "failure_retryable": bool(first.get("retryable", False)),
            }
        )

    async def _record_terminal_failure(
        self,
        session: AsyncSession,
        job: JobSubmission,
        current: RunHandle,
        *,
        demoted: bool = False,
    ) -> None:
        """Promote Harbor's terminal outcome into the explicit retry vocabulary."""
        if current.status is not RunStatus.FAILED:
            return
        if current.failure_reason is not None:
            # A job demoted by its own attempts (166) keeps Harbor's attempt
            # classification verbatim -- a different vocabulary and trust
            # boundary than a runner's infrastructure-failure reason. For an
            # undemoted runner reason, 182's registry decides retryability;
            # the runner may only narrow it, never widen past the registry.
            job.failure_stage = (
                current.failure_stage
                if current.failure_stage in ("agent", "grader")
                else _retry_failure_stage(job)
            )
            job.failure_reason = current.failure_reason
            job.failure_retryable = (
                current.failure_retryable
                if demoted
                else retryable_per_policy(
                    job.failure_reason, job.failure_stage, current.failure_retryable
                )
            )
            return
        if job.kind != HARBOR_RUN_KIND:
            job.failure_retryable = False
            return
        trials = list(
            await session.scalars(sa.select(Trial).where(Trial.job_id == job.job_id))
        )
        if job.retry_of_trial_id is not None:
            job.failure_stage = "grader"
            job.failure_reason = "grader_transport"
            job.failure_retryable = not trials or (
                await _job_grading_failure_is_retryable(session, job.job_id, trials)
            )
            return
        if not trials:
            job.failure_stage = "agent"
            job.failure_reason = "run_result_missing"
            job.failure_retryable = False
            return
        failed_agent_trials = [
            trial for trial in trials if _trial_agent_execution_failed(trial)
        ]
        if failed_agent_trials:
            job.failure_stage = "agent"
            failures = [
                trial.harbor_payload.get(ATTEMPT_FAILURE_KEY)
                for trial in failed_agent_trials
            ]
            preagent_failures = [
                failure
                for trial in failed_agent_trials
                if trial.harbor_payload.get("agent_result") is None
                and trial.harbor_payload.get("agent_execution") is None
                and (failure := classify_agent_record(trial.harbor_payload)) is not None
            ]
            primary = min(
                preagent_failures,
                key=lambda failure: (failure.retryable, failure.code),
                default=None,
            )
            job.failure_reason = (
                primary.code if primary is not None else "agent_execution"
            )
            job.failure_retryable = (
                all(failure.retryable for failure in preagent_failures)
                and agent_failure_is_retryable(
                    trial.exception_type for trial in failed_agent_trials
                )
                and all(
                    bool(failure.get("retryable", False))
                    for failure in failures
                    if isinstance(failure, dict)
                )
            )
            return
        job.failure_stage = "grader"
        job.failure_reason = "grader_transport"
        job.failure_retryable = await _job_grading_failure_is_retryable(
            session, job.job_id, trials
        )

    async def _cleanup_and_ack_terminal(
        self,
        session: AsyncSession,
        job: JobSubmission,
        current: RunHandle,
        ingested: IngestSummary | None,
    ) -> PollOutcome:
        """Resume irreversible cleanup without re-reading committed evidence."""
        # Ack belongs to the next transaction and follows the cleanup contract.
        # A transient cleanup failure retains a RUNNING terminal marker and all
        # already-paid relational evidence for a later bounded cleanup pass.
        cleanup = await self._discard_run_secrets(job)
        if not cleanup.complete:
            if cleanup.progressed:
                job.terminalization_attempts = 0
                await store.heartbeat(
                    session, job, lease_seconds=self._settings.lease_seconds
                )
                return PollOutcome(
                    job_id=job.job_id,
                    status=RunStatus.RUNNING,
                    error="runtime cleanup incomplete; terminalization will resume",
                )
            if cleanup.provider_blocked:
                return await self._retry_terminalization(
                    session,
                    job,
                    "runtime cleanup blocked by provider liveness",
                )
            return await self._retry_terminalization(
                session,
                job,
                "runtime cleanup made no progress",
            )

        job.last_error = current.error
        await self._ack_terminal(session, job, status=current.status)
        await self._discard_run_output(session, job)
        await self._fail_fast_group_if_lane_failure(session, job, current.error)
        logger.info(
            "job %s finished status=%s trials=%s unreadable=%s quarantined=%s",
            job.job_id,
            current.status.value,
            ingested.n_trials if ingested else 0,
            ingested.n_unreadable if ingested else 0,
            ingested.n_quarantined if ingested else 0,
        )
        return PollOutcome(
            job_id=job.job_id,
            status=current.status,
            ingested=ingested,
            error=current.error,
        )

    async def _fail_fast_group_if_lane_failure(
        self,
        session: AsyncSession,
        job: JobSubmission,
        error: str | None,
    ) -> None:
        if (
            job.environment != "docker"
            or error is None
            or _DOCKER_DAEMON_FAILURE not in error
        ):
            return
        diagnostic_end = error.index(_DOCKER_DAEMON_FAILURE) + len(
            _DOCKER_DAEMON_FAILURE
        )
        root_reason = shape_scrub(error[:diagnostic_end])
        result = await fail_fast_queued_run_group_siblings(
            session, source_job=job, root_reason=root_reason
        )
        if result is None:
            return
        logger.error(
            "run-group lane fail-fast group_id=%s child_id=%s lane=%s "
            "root_reason=%s cancelled=%d",
            result.group_id,
            job.job_id,
            job.environment,
            root_reason,
            len(result.cancelled_job_ids),
        )

    async def _reconcile_terminal_previews(
        self,
        session: AsyncSession,
        job: JobSubmission,
        *,
        state: LiveStreamState,
        scrub: Callable[[str], str],
    ) -> None:
        if not job.output_dir or job.environment in REMOTE_PHASE_LANES:
            # 445: a batch VM publishes to its bucket and the API reads it there.
            return
        try:
            rows = await session.execute(
                sa.select(Trial.trial_name, Trial.trial_id).where(
                    Trial.job_id == job.job_id
                )
            )
            trial_ids: dict[str, UUID] = {}
            ambiguous: set[str] = set()
            for trial_name, trial_id in rows:
                if trial_name in trial_ids:
                    ambiguous.add(trial_name)
                else:
                    trial_ids[trial_name] = trial_id
            for trial_name in ambiguous:
                trial_ids.pop(trial_name)
            await asyncio.to_thread(
                self._trial_watcher.reconcile_job,
                Path(job.output_dir),
                job_id=job.job_id,
                trial_ids=trial_ids,
                state=state,
                scrub=scrub,
            )
        except Exception as exc:  # noqa: BLE001 -- telemetry cannot sink a job
            logger.warning(
                "terminal live trial reconciliation failed safely for %s (%s)",
                job.job_id,
                type(exc).__name__,
            )

    async def _claim_and_finish_observed_terminal(
        self,
        session: AsyncSession,
        job: JobSubmission,
        handle: RunHandle,
        current: RunHandle,
    ) -> PollOutcome:
        """Commit terminal proof, then exclusively own its result processing."""
        expected_lease_token = job.lease_token
        if job.terminal_status is None:
            job.terminal_status = current.status
            job.terminal_error = current.error
            _checkpoint_runner_classification(job, current)
            await session.commit()
        claimed = await store.claim_terminalization(
            session,
            kinds=self._settings.kinds,
            job_id=job.job_id,
            expected_lease_token=expected_lease_token,
            lease_seconds=self._settings.lease_seconds,
        )
        if claimed is None:
            return PollOutcome(job_id=job.job_id, status=RunStatus.RUNNING)
        remembered = _terminal_handle_from_row(claimed, current)
        return await self._finish_terminal(session, claimed, handle, remembered)

    async def _retry_terminalization(
        self, session: AsyncSession, job: JobSubmission, error: str
    ) -> PollOutcome:
        """Bound result persistence retries without reopening launch spend."""
        job.terminalization_attempts += 1
        job.last_error = error
        if job.terminalization_attempts >= job.max_attempts:
            return await self._finalize_terminalization_failure(session, job)
        await store.heartbeat(session, job, lease_seconds=self._settings.lease_seconds)
        await session.commit()
        return PollOutcome(job_id=job.job_id, status=RunStatus.RUNNING, error=error)

    async def _retry_after_terminal_error(
        self,
        session: AsyncSession,
        job: JobSubmission,
        error: str,
        *,
        cause: BaseException | None = None,
    ) -> PollOutcome:
        """Rollback partial ingest and reacquire the exact terminal lease."""
        job_id = job.job_id
        expected_lease_token = job.lease_token
        await session.rollback()
        claimed = await store.claim_terminalization(
            session,
            kinds=self._settings.kinds,
            job_id=job_id,
            expected_lease_token=expected_lease_token,
            lease_seconds=self._settings.lease_seconds,
        )
        if claimed is None:
            return PollOutcome(job_id=job_id, status=RunStatus.RUNNING, error=error)
        if cause is not None and is_schema_programming_error(cause):
            await store.park_terminalization(session, claimed, error=error)
            await session.commit()
            await assert_database_schema_current(self._sessionmaker)
            raise WorkerRestartRequired(error)
        return await self._retry_terminalization(session, claimed, error)

    async def _finalize_terminalization_failure(
        self, session: AsyncSession, job: JobSubmission
    ) -> PollOutcome:
        """Fail exhausted bookkeeping and stop automatic cleanup retries.

        Any retained evidence remains inert and requires a later janitor or
        manual remediation; terminal acknowledgement prevents relaunch spend.
        """
        error = job.last_error or "terminal result processing failed"
        if job.kind == GATE_KIND and job.cancel_requested_at is None:
            try:
                await record_gate_result(
                    session,
                    job.job_id,
                    run_status=RunStatus.FAILED,
                    run_error=error,
                    meter=self._services.meter,
                )
            except Exception as exc:  # noqa: BLE001 -- retry bookkeeping lane
                logger.exception("gate failure bookkeeping failed for %s", job.job_id)
                await store.heartbeat(
                    session, job, lease_seconds=self._settings.lease_seconds
                )
                return PollOutcome(
                    job_id=job.job_id,
                    status=RunStatus.RUNNING,
                    error=f"gate bookkeeping failed: {type(exc).__name__}",
                )
        await self._reconcile_terminal_previews(
            session,
            job,
            state=LiveStreamState.FAILED,
            scrub=_reject_untrusted_artifact,
        )
        cleanup = await self._discard_run_secrets(job)
        if not cleanup.complete:
            logger.warning(
                "terminal cleanup exhausted automatic retries for %s; "
                "retained state requires janitor or manual remediation",
                job.job_id,
            )
        if job.failure_reason is None:
            # 445: never automatic (no relaunch spend); the operator may rerun it.
            job.failure_stage = _retry_failure_stage(job)
            job.failure_reason = "terminal_result_processing_failed"
            job.failure_retryable = False
        await self._ack_terminal(session, job, status=RunStatus.FAILED)
        await self._discard_run_output(session, job)
        return PollOutcome(job_id=job.job_id, status=RunStatus.FAILED, error=error)

    async def _discard_run_output(
        self, session: AsyncSession, job: JobSubmission
    ) -> None:
        """445: a batch job's local trees were ingest scratch and go; 457: a local
        lane's run folder ships to the bucket, then goes too. The bucket holds
        the record."""
        if job.environment in LOCAL_SHIP_LANES:
            await self._ship_local_output(session, job)
            return
        if job.environment not in REMOTE_PHASE_LANES:
            return
        discard = self._runner_attr(job, "discard_output")
        if discard is None:
            return
        try:
            removed = await asyncio.to_thread(discard, job.job_id)
        except Exception as exc:  # noqa: BLE001 -- scratch cleanup cannot fail a job
            logger.warning(
                "run output cleanup failed safely for %s (%s)",
                job.job_id,
                type(exc).__name__,
            )
            return
        if removed:
            logger.info("job %s discarded local scratch: %s", job.job_id, removed)

    async def _ship_local_output(
        self, session: AsyncSession, job: JobSubmission
    ) -> None:
        """457: a local lane's finished tree ships to the CAS bucket, recorded by
        a `job_provider_phases` row; once that row is durable, the folder goes."""
        rows = {row.phase: row for row in job.provider_phases}
        row = rows.get(LOCAL_SHIP_PHASE)
        if row is not None and row.output_digest:
            # Already shipped (a cancel or a second discard on one pass); only
            # remove is owed. A removal that fails here is not retried by the
            # worker, since the job is already acked: `docker-output-backfill
            # --remove-shipped` is the retry.
            await self._remove_shipped_local_output(job, row, row.output_digest)
            return
        try:
            shipped = await asyncio.wait_for(
                ship_run_folder(job, self._services.storage), _SHIP_DEADLINE_SECONDS
            )
        except Exception as exc:  # noqa: BLE001 -- an unshipped tree is not a failed job
            logger.warning(
                "run folder upload failed for %s (%s: %s)",
                job.job_id,
                type(exc).__name__,
                exc,
            )
            return
        if shipped is None:
            return
        digest = shipped.output_digest
        assert digest is not None  # `ship_run_folder` always sets one
        record_shipped(job, shipped)
        await session.commit()
        row = next(r for r in job.provider_phases if r.phase == LOCAL_SHIP_PHASE)
        await self._remove_shipped_local_output(job, row, digest)

    async def _remove_shipped_local_output(
        self, job: JobSubmission, row: JobProviderPhase, digest: str
    ) -> None:
        """The folder goes only while the durable row still names this exact
        upload; a row a later ship overwrote with another digest keeps it."""
        if row.output_digest != digest:
            logger.warning(
                "run folder kept for %s: row digest no longer matches the "
                "verified upload",
                job.job_id,
            )
            return
        job_dir = local_run_folder(job)
        if job_dir is None or not job_dir.is_dir():
            return
        try:
            await asyncio.to_thread(shutil.rmtree, job_dir)
        except OSError as exc:
            logger.warning(
                "run folder removal failed for %s (%s)", job.job_id, type(exc).__name__
            )

    # -- poll ------------------------------------------------------------

    async def _refresh_live_previews(self, job: JobSubmission) -> None:
        """Best-effort telemetry using the exact job credential scrubber."""
        if not job.output_dir or job.environment in REMOTE_PHASE_LANES:
            # 445: a batch VM publishes to its bucket and the API reads it there.
            return
        try:
            async with self._sessionmaker() as session:
                scrub = await self._live_preview_scrubber(session, job)
            if scrub is None:
                logger.warning(
                    "live trial preview skipped because bound credential "
                    "material is unavailable for %s",
                    job.job_id,
                )
                return
            await asyncio.to_thread(
                self._trial_watcher.watch_job,
                Path(job.output_dir),
                job_id=job.job_id,
                scrub=scrub,
            )
        except Exception as exc:  # noqa: BLE001 -- polling must remain durable
            logger.warning(
                "live trial preview refresh failed safely for %s (%s)",
                job.job_id,
                type(exc).__name__,
            )

    async def _log_redaction_source_job_id(
        self, session: AsyncSession, job: JobSubmission
    ) -> UUID | None:
        """Resolve retained-output lineage from platform rows, never a path alone."""
        if job.retry_of_trial_id is not None:
            trial = await session.get(Trial, job.retry_of_trial_id)
            source = (
                await session.get(JobSubmission, trial.job_id)
                if trial is not None and trial.job_id is not None
                else None
            )
            return (
                source.job_id
                if source is not None and source.submitted_by == job.submitted_by
                else None
            )
        sources = job.harbor_job_config.get("source_jobs")
        if (
            job.retained_output_ref is None
            or not isinstance(sources, list)
            or sources
            != [{"action": "regrade", "type": "cas", "path": job.retained_output_ref}]
        ):
            return None
        from ge_api.db.tables.run_groups import RunGroupAttemptExecution

        return await session.scalar(
            sa.select(JobSubmission.job_id)
            .join(
                RunGroupAttemptExecution,
                RunGroupAttemptExecution.predecessor_job_id == JobSubmission.job_id,
            )
            .where(
                RunGroupAttemptExecution.job_id == job.job_id,
                RunGroupAttemptExecution.attempt_number > 0,
                JobSubmission.retained_output_ref == job.retained_output_ref,
                JobSubmission.task_id == job.task_id,
                JobSubmission.submitted_by == job.submitted_by,
            )
        )

    async def _capture_log_redaction_context(
        self, session: AsyncSession, job: JobSubmission, spec: JobSpec
    ) -> None:
        """Retain the exact injected masking values before any runner can launch."""
        await lock_secret_registry(session)
        materials: list[str] = []
        credential_ids: set[UUID] = set()
        diagnostics_unavailable = False
        if job.attempts > 1:
            try:
                previous = await load_job_log_redaction_materials(
                    session, self._services.secrets, job.job_id
                )
            except JobLogRedactionUncertified:
                diagnostics_unavailable = True
            else:
                diagnostics_unavailable = previous is None
        if job.retry_of_trial_id is not None or job.harbor_job_config.get(
            "source_jobs"
        ):
            source_job_id = await self._log_redaction_source_job_id(session, job)
            if source_job_id is None:
                diagnostics_unavailable = True
            else:
                try:
                    inherited = await load_job_log_redaction_materials(
                        session, self._services.secrets, source_job_id
                    )
                except JobLogRedactionUncertified:
                    diagnostics_unavailable = True
                else:
                    if inherited is None:
                        diagnostics_unavailable = True
                    else:
                        materials.extend(inherited)
                        credential_ids.update(
                            await load_job_log_redaction_credential_ids(
                                session, source_job_id
                            )
                        )
        for role, credential in (
            (CredentialRole.AGENT, spec.credential),
            (CredentialRole.JUDGE, spec.judge_credential),
        ):
            if credential is not None:
                credential_id = await session.scalar(
                    sa.select(JobCredential.credential_id).where(
                        JobCredential.job_id == job.job_id, JobCredential.role == role
                    )
                )
                if credential_id is not None:
                    credential_ids.add(credential_id)
                materials.extend(
                    value
                    for value in credential.env.values()
                    if has_credential_shape(value)
                )
        if spec.gateway_runtime is not None:
            materials.append(spec.gateway_runtime.key)
        if spec.litellm_key and has_credential_shape(spec.litellm_key):
            materials.append(spec.litellm_key)
        await record_job_log_redaction_context(
            session,
            self._services.secrets,
            job.job_id,
            materials,
            diagnostics_unavailable=diagnostics_unavailable,
            credential_ids=tuple(credential_ids),
        )

    async def _live_preview_scrubber(
        self, session: AsyncSession, job: JobSubmission
    ) -> Callable[[str], str] | None:
        credential_ids = {
            credential_id
            for role in CredentialRole
            if (credential_id := job.credential_for(role)) is not None
        }
        if (
            job.gateway_route is not None
            and job.gateway_route.credential_id is not None
        ):
            credential_ids.add(job.gateway_route.credential_id)
        if not credential_ids:
            return shape_scrub
        if job.submitted_by is None:
            return None
        secrets: list[str] = []
        for credential_id in credential_ids:
            credential = await session.get(UserCredential, credential_id)
            if credential is None or credential.user_id != job.submitted_by:
                return None
            try:
                secrets.append(await self._services.secrets.get(credential.secret_ref))
            except SecretNotFound:
                return None
        if job.gateway_route is not None:
            try:
                secrets.append(
                    await self._services.secrets.get(job.gateway_route.secret_ref)
                )
            except SecretNotFound:
                return None
        try:
            captured = await self._captured_redaction_materials(session, job)
        except JobLogRedactionUnavailable:
            return None
        if captured is None:
            return None
        secrets.extend(captured)
        return Scrubber(secrets)

    async def _captured_redaction_materials(
        self, session: AsyncSession, job: JobSubmission
    ) -> list[str] | None:
        """The values injected at launch, None once revoked or purged; an unreadable
        capture raises, since an in-place edit leaves the vault without them."""
        try:
            captured = await load_job_log_redaction_materials(
                session, self._services.secrets, job.job_id
            )
        except JobLogRedactionUncertified:
            return None
        return captured or []

    def _track_preview_task(self, job_id: UUID, task: asyncio.Task[None]) -> None:
        self._preview_tasks[job_id] = task

        def discard(finished: asyncio.Task[None]) -> None:
            if self._preview_tasks.get(job_id) is finished:
                self._preview_tasks.pop(job_id, None)

        task.add_done_callback(discard)

    def _schedule_live_preview(self, job: JobSubmission) -> None:
        if not job.output_dir:
            return
        current = self._preview_tasks.get(job.job_id)
        if current is not None and not current.done():
            return
        if len(self._preview_tasks) >= self._settings.max_running_jobs:
            return
        self._preview_outputs[job.job_id] = Path(job.output_dir)
        task = asyncio.create_task(self._refresh_live_previews(job))
        self._track_preview_task(job.job_id, task)

    def _schedule_live_retirement(self, job: JobSubmission) -> None:
        output_dir = (
            Path(job.output_dir)
            if job.output_dir
            else self._preview_outputs.get(job.job_id)
        )
        self._schedule_live_retirement_for(job.job_id, output_dir)

    def _schedule_live_retirement_for(
        self, job_id: UUID, output_dir: Path | None
    ) -> None:
        if output_dir is None or job_id in self._retiring_previews:
            return
        previous = self._preview_tasks.get(job_id)
        self._retiring_previews.add(job_id)

        async def retire() -> None:
            retired = False
            try:
                if previous is not None:
                    await previous
                await asyncio.to_thread(self._trial_watcher.retire_job, output_dir)
                retired = True
            except Exception as exc:  # noqa: BLE001 -- telemetry is best effort
                logger.warning(
                    "live trial preview retirement failed safely for %s (%s)",
                    job_id,
                    type(exc).__name__,
                )
            finally:
                if retired and self._preview_outputs.get(job_id) == output_dir:
                    self._preview_outputs.pop(job_id, None)
                self._retiring_previews.discard(job_id)

        self._track_preview_task(job_id, asyncio.create_task(retire()))

    async def _sweep_live_previews(self, session: AsyncSession) -> None:
        """Retire local watchers whose durable job is no longer live.

        Another worker may own terminalization or lease exhaustion, so local
        cleanup cannot depend solely on seeing that worker's poll outcome.
        """
        if not self._preview_outputs:
            return
        rows = await session.execute(
            sa.select(
                JobSubmission.job_id,
                JobSubmission.status,
                JobSubmission.terminal_status,
            ).where(JobSubmission.job_id.in_(tuple(self._preview_outputs)))
        )
        live = {
            job_id
            for job_id, status, terminal_status in rows
            if status is RunStatus.RUNNING and terminal_status is None
        }
        for job_id, output_dir in tuple(self._preview_outputs.items()):
            if job_id not in live:
                self._schedule_live_retirement_for(job_id, output_dir)

    def _retire_live_if_terminal(
        self, job: JobSubmission, outcome: PollOutcome
    ) -> None:
        if outcome.status not in (RunStatus.PENDING, RunStatus.RUNNING):
            self._schedule_live_retirement(job)

    async def poll(self, session: AsyncSession, job: JobSubmission) -> PollOutcome:
        """Ask Harbor how a job is doing, and finish it if it has.

        The handle is rebuilt from database columns rather than held in memory,
        which is exactly what makes this work after a restart -- there is no
        in-process state to lose.
        """
        if job.cancel_requested_at is not None:
            outcome = await self._finish_cancellation(session, job)
            self._retire_live_if_terminal(job, outcome)
            return outcome

        handle = RunHandle(
            job_id=job.job_id,
            status=RunStatus.RUNNING,
            external_ref=job.external_ref,
            output_dir=Path(job.output_dir) if job.output_dir else None,
        )

        if job.terminal_status is not None:
            current = _terminal_handle_from_row(job, handle)
        else:
            try:
                current = await self._runner_status(job, handle)
            except Exception as exc:  # noqa: BLE001
                logger.exception("status check failed for job %s", job.job_id)
                # Visible on the row, not only in this process's log.
                job.last_error = f"{STATUS_CHECK_ERROR}{type(exc).__name__}: {exc}"
                await session.flush()
                return PollOutcome(
                    job_id=job.job_id,
                    status=RunStatus.RUNNING,
                    error=f"{type(exc).__name__}: {exc}",
                )

        if (job.last_error or "").startswith(STATUS_CHECK_ERROR):
            job.last_error = None  # the runner answered; the stall is over
        if current.external_ref and current.external_ref != job.external_ref:
            job.external_ref = (
                current.external_ref
            )  # placement moved; survive a host loss
        if current.status in (RunStatus.PENDING, RunStatus.RUNNING):
            await store.heartbeat(
                session, job, lease_seconds=self._settings.lease_seconds
            )
            self._schedule_live_preview(job)
            return PollOutcome(job_id=job.job_id, status=RunStatus.RUNNING)

        # Commit Harbor's terminal observation before collect/ingest. A crash
        # at any later instruction is now a bookkeeping retry, never a lease
        # reclaim that can submit a second paid run.
        outcome = await self._claim_and_finish_observed_terminal(
            session, job, handle, current
        )
        self._retire_live_if_terminal(job, outcome)
        return outcome

    # -- the loop --------------------------------------------------------

    async def resume(self) -> list[UUID]:
        """Re-adopt jobs that were running when this process last stopped.

        Called once at startup, before the loop. Harbor's process outlived us;
        adopting it is a poll, whereas re-queueing it would be a second run
        against the same output directory.
        """
        async with self._sessionmaker() as session:
            jobs = await store.adopt_running(
                session,
                kinds=self._settings.kinds,
                environments=self._served_environments(),
            )
            for job in jobs:
                # The row is legitimately running, but its lease token belongs
                # to a process that no longer exists -- and `heartbeat` and
                # `ack` both require a live one. Issue a fresh token so this
                # worker can finish what the last one started.
                await _release(session, job, self._settings.lease_seconds)
            await session.commit()
            resumed = [job.job_id for job in jobs]
        if resumed:
            logger.info("resumed %d running job(s): %s", len(resumed), resumed)
        return resumed

    def _log_studio_waits(self, wait_reasons: dict[UUID, str]) -> None:
        """INFO once per job per reason change (415); no `last_error` column
        exists for a benign wait, so this is the visibility until one does."""
        for job_id, reason in wait_reasons.items():
            if self._studio_wait_logged.get(job_id) != reason:
                logger.info("job %s waiting: %s", job_id, reason)
                self._studio_wait_logged[job_id] = reason
        for job_id in list(self._studio_wait_logged):
            if job_id not in wait_reasons:
                del self._studio_wait_logged[job_id]

    async def _joint_admission_bound(self, session: AsyncSession) -> int:
        """Pass ceiling for `_joint_admission`: no pass can block a job that is
        not PENDING, so this can never cut the loop short (433 Codex P1)."""
        pending = await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.status == RunStatus.PENDING)
        )
        return int(pending or 0) + 1

    async def _studio_pass(
        self, session: AsyncSession, skipped: set[UUID], *, loads: bool
    ) -> StudioTickAdmission:
        """One Studio admission read; `loads=False` withholds the sessionmaker,
        so the pass reads lanes without starting any model load (423 + 433)."""
        return await studio_admission_for_tick(
            session,
            store=self._services.secrets,
            settings=self._services.settings,
            refresh_cache=self._studio_lane_refresh_at,
            proxy=self._services.litellm_proxy,
            sessionmaker=self._sessionmaker if loads else None,
            load_jobs=self._studio_load_jobs,
            claim_kinds=self._settings.kinds,
            claim_environments=self._served_environments(),
            skip_job_ids=skipped,
        )

    async def _joint_admission(
        self, session: AsyncSession
    ) -> tuple[StudioTickAdmission, RunGroupConcurrencyAdmission, list[UUID]]:
        """Studio lanes and group caps allocated together (433): a job the group
        blocks is left out of Studio's pass, so its lane goes to the next job."""
        runner_cap = self._services.settings.runner.n_concurrent_trials
        cap_alone = await run_group_concurrency_for_tick(session, runner_cap=runner_cap)
        # A cap RUNNING trials already fill blocks a job whatever else happens,
        # so skip those up front instead of one per pass (433 Codex P1).
        skipped: set[UUID] = set(cap_alone.cap_full_job_ids)
        # Settle the group blocks with loads off: a load is a side effect, and a
        # job its group will block must never start one (423 + 433).
        for _passes in range(await self._joint_admission_bound(session)):
            studio = await self._studio_pass(session, skipped, loads=False)
            group = await run_group_concurrency_for_tick(
                session, runner_cap=runner_cap, studio=studio
            )
            newly = {
                job_id for job_id in group.blocked_job_ids if job_id not in skipped
            }
            if not newly:
                break
            skipped |= newly
        else:
            logger.warning("joint admission did not settle; %d jobs held", len(skipped))
        # The group pass skips a Studio-blocked job, so ask the cap alone: a job
        # it holds back cannot run this tick and must not evict a model to load.
        withheld = set(cap_alone.blocked_job_ids) & set(studio.blocked_job_ids)
        studio = await self._studio_pass(session, skipped | withheld, loads=True)
        for job_id in withheld:
            studio.blocked_job_ids.append(job_id)
            studio.wait_reasons[job_id] = "waiting for its run group's concurrency cap"
        group = await run_group_concurrency_for_tick(
            session, runner_cap=runner_cap, studio=studio
        )
        return (
            studio,
            group,
            list({*studio.blocked_job_ids, *group.blocked_job_ids, *skipped}),
        )

    async def _fail_studio_load_losses(
        self, session: AsyncSession, load_failures: dict[UUID, tuple[str, bool]]
    ) -> None:
        """423: fail a PENDING job whose Studio load failed or timed out."""
        for job_id, (error, retryable) in load_failures.items():
            job = await session.get(JobSubmission, job_id)
            if job is None or job.status is not RunStatus.PENDING:
                continue  # cancelled or already resolved between tick reads
            logger.warning("job %s failed on a Studio load: %s", job_id, error)
            await store.fail_studio_load(
                session, job, error=error, failure_retryable=retryable
            )
            self._studio_wait_logged.pop(job_id, None)

    async def _aws_claimable_ids(self, session: AsyncSession) -> list[UUID]:
        from ge_api.db.tables.run_groups import RunGroup, RunGroupAttemptExecution

        membership = (
            sa.select(
                RunGroupAttemptExecution.job_id, RunGroupAttemptExecution.group_id
            )
            .distinct()
            .subquery()
        )
        running = (
            sa.select(membership.c.group_id, sa.func.count().label("count"))
            .join(JobSubmission, JobSubmission.job_id == membership.c.job_id)
            .where(JobSubmission.status == RunStatus.RUNNING)
            .group_by(membership.c.group_id)
            .subquery()
        )
        ranked = (
            sa.select(
                JobSubmission.job_id,
                JobSubmission.available_at,
                JobSubmission.submitted_at,
                RunGroup.parallelism,
                sa.func.coalesce(running.c.count, 0).label("running"),
                sa.func.row_number()
                .over(
                    partition_by=sa.func.coalesce(
                        membership.c.group_id, JobSubmission.job_id
                    ),
                    order_by=[
                        JobSubmission.available_at,
                        JobSubmission.submitted_at,
                        JobSubmission.job_id,
                    ],
                )
                .label("ordinal"),
            )
            .outerjoin(membership, membership.c.job_id == JobSubmission.job_id)
            .outerjoin(RunGroup, RunGroup.group_id == membership.c.group_id)
            .outerjoin(running, running.c.group_id == membership.c.group_id)
            .where(
                JobSubmission.environment == RunnerEnvironment.AWSBATCH.value,
                JobSubmission.status == RunStatus.PENDING,
                JobSubmission.available_at <= datetime.now(UTC),
                JobSubmission.cancel_requested_at.is_(None),
                JobSubmission.kind.in_(self._settings.kinds),
            )
            .subquery()
        )
        return list(
            await session.scalars(
                sa.select(ranked.c.job_id)
                .where(
                    sa.or_(
                        ranked.c.parallelism.is_(None),
                        ranked.c.ordinal <= ranked.c.parallelism - ranked.c.running,
                    )
                )
                .order_by(ranked.c.available_at, ranked.c.submitted_at, ranked.c.job_id)
                .limit(self._settings.max_aws_launches_per_tick)
            )
        )

    async def _start_aws_admission(
        self, session: AsyncSession, job_ids: list[UUID]
    ) -> None:
        from ge_api.db.tables.run_groups import RunGroup, RunGroupAttemptExecution

        await session.execute(
            sa.update(RunGroup)
            .where(
                RunGroup.group_id.in_(
                    sa.select(RunGroupAttemptExecution.group_id).where(
                        RunGroupAttemptExecution.job_id.in_(job_ids),
                        RunGroupAttemptExecution.attempt_number == 0,
                    )
                ),
                RunGroup.parallelism.is_(None),
                RunGroup.aws_admission_deadline.is_(None),
            )
            .values(
                aws_admission_deadline=datetime.now(UTC)
                + timedelta(
                    seconds=self._services.settings.awsbatch.acquisition_seconds
                )
            )
        )

    async def _launch_aws_jobs(
        self, job_ids: list[UUID], cancellation_attempts: set[UUID]
    ) -> None:
        from ge_api.db.tables.run_groups import RunGroup, RunGroupAttemptExecution
        from ge_core.aws_batch.models import Resources

        runner = self._services.runner_for(RunnerEnvironment.AWSBATCH.value)
        admit = getattr(runner, "admit", None)
        if callable(admit):
            async with self._sessionmaker() as admission_session:
                rows = (
                    (
                        await admission_session.execute(
                            sa.select(
                                RunGroupAttemptExecution.job_id,
                                RunGroupAttemptExecution.group_id,
                                RunGroupAttemptExecution.attempt_number,
                                RunGroup.aws_admission_deadline,
                            )
                            .join(
                                RunGroup,
                                RunGroup.group_id == RunGroupAttemptExecution.group_id,
                            )
                            .where(RunGroupAttemptExecution.job_id.in_(job_ids))
                            .distinct()
                        )
                    )
                    .tuples()
                    .all()
                )
                memberships = {
                    job_id: (group_id, number > 0)
                    for job_id, group_id, number, _ in rows
                }
                # A group deadline that has already passed belonged to an earlier
                # tick's admission; jobs claimed now get their own window.
                now = datetime.now(UTC)
                deadlines = {
                    group_id: deadline
                    for _, group_id, _, deadline in rows
                    if deadline is None or deadline > now
                }
                jobs = list(
                    await admission_session.scalars(
                        sa.select(JobSubmission).where(
                            JobSubmission.job_id.in_(job_ids),
                            JobSubmission.cancel_requested_at.is_(None),
                        )
                    )
                )
                groups: dict[tuple[UUID, bool], dict[UUID, Resources]] = {}
                for job in jobs:
                    groups.setdefault(
                        memberships.get(job.job_id, (job.job_id, False)), {}
                    )[job.job_id] = Resources.model_validate(
                        job.environment_kwargs["resources"]
                    )
            await asyncio.gather(
                *(
                    admit(
                        group_id,
                        jobs,
                        deadline=None if retry else deadlines.get(group_id),
                    )
                    for (group_id, retry), jobs in groups.items()
                )
            )
        semaphore = asyncio.Semaphore(self._services.settings.awsbatch.api_concurrency)

        async def launch(job_id: UUID) -> None:
            async with semaphore, self._sessionmaker() as launch_session:
                job = await launch_session.get(JobSubmission, job_id)
                if job is None or job.status is not RunStatus.RUNNING:
                    return
                await self.claim_and_launch(
                    launch_session,
                    claimed_job=job,
                    check_ready=False,
                    cancellation_attempts=cancellation_attempts,
                )
                await launch_session.commit()

        outcomes = await asyncio.gather(
            *(launch(job_id) for job_id in job_ids), return_exceptions=True
        )
        for job_id, outcome in zip(job_ids, outcomes, strict=True):
            if isinstance(outcome, BaseException):
                logger.error(
                    "AWS launch interrupted for %s: %s", job_id, type(outcome).__name__
                )

    async def _poll_aws_jobs(self, job_ids: list[UUID]) -> int:
        if self._services.runner_for(RunnerEnvironment.AWSBATCH.value) is None:
            return 0
        semaphore = asyncio.Semaphore(self._services.settings.awsbatch.api_concurrency)

        async def poll_one(job_id: UUID) -> int:
            async with semaphore, self._sessionmaker() as poll_session:
                # NO KEY UPDATE: the grader allocation journal inserts rows
                # keyed on this job while the poll runs (FK takes KEY SHARE).
                job = await poll_session.scalar(
                    sa.select(JobSubmission)
                    .where(
                        JobSubmission.job_id == job_id,
                        JobSubmission.status == RunStatus.RUNNING,
                        JobSubmission.cancel_requested_at.is_(None),
                    )
                    .with_for_update(skip_locked=True, key_share=True)
                )
                if job is None:
                    return 0
                await self.poll(poll_session, job)
                await poll_session.commit()
                return 1

        outcomes = await asyncio.gather(
            *(poll_one(job_id) for job_id in job_ids), return_exceptions=True
        )
        for job_id, outcome in zip(job_ids, outcomes, strict=True):
            if isinstance(outcome, BaseException):
                logger.error(
                    "AWS poll interrupted for %s: %s", job_id, type(outcome).__name__
                )
        return sum(outcome for outcome in outcomes if isinstance(outcome, int))

    async def tick(self) -> int:
        """One pass: reclaim, launch, poll. Returns work items touched.

        Split out from `run_forever` so tests can drive the loop
        deterministically instead of sleeping and hoping.
        """
        touched = 0
        async with self._sessionmaker() as session:
            # A prior worker may have committed terminal status before revoke.
            # Commit that cleanup before touching unrelated queue work.
            swept_routes = await self._sweep_terminal_gateway_routes(session)
            if swept_routes:
                await session.commit()
                touched += swept_routes
            touched += await purge_revoked_job_log_contexts(
                session, self._services.secrets
            )
            await session.commit()
            refreshed = await self._refresh_expiring_credentials(session)
            # Release per-credential refresh locks before unrelated queue work.
            await session.commit()
            touched += refreshed
            indexed = await self._index_task_runtime(session)
            if indexed:
                await session.commit()
                touched += indexed
            if time.monotonic() >= getattr(self, "_runner_image_reconcile_after", 0.0):
                self._runner_image_reconcile_after = time.monotonic() + 30.0
                try:
                    touched += await reconcile_runner_images(session, self._services)
                except Exception:
                    await session.rollback()
                    logger.exception("automatic runner image reconciliation failed")
            # 233c-2: outside the Harbor job-claim/lease path entirely; the
            # build itself runs as a tracked background task (review finding
            # 1) so a slow build never blocks cancellation or launches below.
            (
                build_touched,
                self._runner_image_build_task,
            ) = await advance_runner_image_builds(
                session,
                self._sessionmaker,
                self._services,
                executors=self._settings.runner_image_build_executors,
                current_task=self._runner_image_build_task,
            )
            touched += build_touched
            if IMAGE_BUILD_KIND in self._settings.kinds:
                recovered_streams = await recover_terminal_image_build_progress(
                    session,
                    watcher=self._trial_watcher,
                    retry_in_seconds=self._settings.retry_backoff_seconds,
                )
                await session.commit()
                if recovered_streams:
                    touched += recovered_streams
            # Cancellation is its own queue lane and takes precedence over
            # ordinary lease recovery. In particular, an UNKNOWN pre-handle
            # runtime must not be heartbeated out of cancellation eligibility.
            # A defensive lease keeps other workers out during this attempt;
            # no-handle requests remain eligible on the next tick so UNKNOWN
            # can eventually become INACTIVE without ever being relaunched.
            attempted_cancellations: set[UUID] = set()
            for _ in range(self._settings.max_cancellations_per_tick):
                cancellation = await store.claim_cancellation(
                    session,
                    kinds=self._settings.kinds,
                    environments=self._served_environments(),
                    exclude_job_ids=attempted_cancellations,
                    lease_seconds=self._settings.lease_seconds,
                )
                if cancellation is None:
                    break
                attempted_cancellations.add(cancellation.job_id)
                outcome = await self._finish_cancellation(session, cancellation)
                self._retire_live_if_terminal(cancellation, outcome)
                if outcome.status is RunStatus.RUNNING:
                    # A finite lane must not let the oldest UNKNOWN runtime
                    # consume every tick forever. The durable schedule gives
                    # later requests a turn without permitting a concurrent
                    # takeover or reopening launch spend.
                    cancellation.available_at = datetime.now(UTC) + timedelta(
                        seconds=self._settings.retry_backoff_seconds
                    )
                # Cleanup and external cancellation are irreversible. Give
                # each claimed job its own durable boundary so a later job's
                # ingest rollback cannot undo this acknowledgement/backoff.
                await session.commit()
                touched += 1

            # Harbor is already terminal for these rows. This lane owns only
            # collect/ingest/gate bookkeeping and is exclusively leased before
            # external IO; ordinary adoption and lease reclaim exclude it.
            attempted_terminalizations: set[UUID] = set()
            for _ in range(100):
                terminal = await store.claim_terminalization(
                    session,
                    kinds=self._settings.kinds,
                    exclude_job_ids=attempted_terminalizations,
                    lease_seconds=self._settings.lease_seconds,
                )
                if terminal is None:
                    break
                attempted_terminalizations.add(terminal.job_id)
                handle = RunHandle(
                    job_id=terminal.job_id,
                    status=RunStatus.RUNNING,
                    external_ref=terminal.external_ref,
                    output_dir=(
                        Path(terminal.output_dir) if terminal.output_dir else None
                    ),
                    started_at=terminal.started_at,
                )
                current = _terminal_handle_from_row(terminal, handle)
                outcome = await self._finish_terminal(
                    session, terminal, handle, current
                )
                self._retire_live_if_terminal(terminal, outcome)
                # The retry path may roll back an aborted transaction, but it
                # must never roll back an earlier job's trials or terminal ack.
                await session.commit()
                touched += 1

            automatic_retries = await schedule_automatic_run_group_retries(
                session,
                now=datetime.now(UTC),
                limit=self._settings.max_run_group_retry_sources_per_tick,
                gateway_route_lifecycle=self._services.gateway_route_lifecycle,
                # Unattended retries must not requeue a GC'd image (PR 230 review).
                image_liveness=image_liveness_from_settings(
                    get_api_settings(), self._services.settings
                ),
            )
            await session.commit()
            touched += automatic_retries.evaluated
            if automatic_retries.evaluated:
                logger.info(
                    "automatic run-group retry evaluated=%d created=%d exhausted=%d "
                    "refused=%d",
                    automatic_retries.evaluated,
                    automatic_retries.created,
                    automatic_retries.exhausted,
                    automatic_retries.refused,
                )

            # Discard before reclaiming: `reclaim_expired` marks an exhausted
            # job FAILED, which is terminal and nothing else cleans up after.
            # A worker killed after launch would otherwise leave a live OAuth
            # bundle on disk permanently -- the same accumulation `poll` closes
            # on the ordinary path.
            for job in await store.expiring_leases(session):
                if await self._recover_uncommitted_local_handle(session, job):
                    touched += 1
                    continue
                if await self._runtime_may_be_live(job):
                    await store.heartbeat(
                        session, job, lease_seconds=self._settings.lease_seconds
                    )
                    touched += 1
                    continue
                if job.attempts >= job.max_attempts:
                    error = job.last_error or (
                        f"image build lease expired after {job.attempts} attempt(s)"
                        if job.kind == IMAGE_BUILD_KIND
                        else "launch failed"
                    )
                    await fail_exhausted_image_build(session, job, error=error)
                    await self._finish_exhausted_launch_cleanup(
                        session,
                        job,
                        error=error,
                        failure_reason="runner_transport",
                        failure_retryable=True,
                        failure_stage=_retry_failure_stage(job),
                        cleanup=await self._discard_run_secrets(job),
                    )
                    touched += 1
            touched += await store.reclaim_expired(session)

            reservations: list[JobSubmission] = []
            harbor_kinds = [
                kind for kind in self._settings.kinds if kind != IMAGE_BUILD_KIND
            ]
            runner_ready = not harbor_kinds or await self._runner_ready()
            local = self._local_environment()
            remote = [
                name
                for name in self._remote_environments()
                if name != RunnerEnvironment.AWSBATCH.value
            ]
            aws_enabled = (
                RunnerEnvironment.AWSBATCH.value in self._remote_environments()
            )
            # PR 248r7 PRRT_...tEOI: probe readiness before claims commit.
            aws_ready = aws_enabled and await self._aws_runner_ready()
            claim_kinds = (
                self._settings.kinds
                if runner_ready or remote or aws_enabled
                else [kind for kind in self._settings.kinds if kind == IMAGE_BUILD_KIND]
            )
            if claim_kinds:
                # Serialize only count-and-claim. Claimed RUNNING rows are the
                # durable capacity reservations another worker counts; commit
                # them before bundle IO or runner.submit so the advisory lock
                # never starves heartbeats or serializes external work.
                await session.execute(
                    sa.text(
                        "SELECT pg_advisory_xact_lock("
                        "hashtext(current_database()), :lock_key)"
                    ),
                    {"lock_key": 0x474521},
                )
                # Local and remote lanes have separate caps (121): a Batch job
                # holds its slot for the VM's lifetime and never uses docker.
                running_local = await store.running_count(
                    session, kinds=self._settings.kinds, environments=[local]
                )
                cap_local = max(0, self._settings.max_running_jobs - running_local)
                local_kinds = (
                    claim_kinds
                    if runner_ready
                    else [k for k in claim_kinds if k == IMAGE_BUILD_KIND]
                )
                cap_remote = 0
                if remote:
                    running_remote = await store.running_count(
                        session, kinds=self._settings.kinds, environments=remote
                    )
                    # fr39K: a no-job quota wait holds no lane slot, so one
                    # contributor's paced group cannot starve the shared cap.
                    running_remote -= await store.quota_waiting_count(
                        session, kinds=self._settings.kinds, environments=remote
                    )
                    cap_remote = max(
                        0, self._settings.max_running_remote_jobs - running_remote
                    )
                await self._warn_if_capacity_exhausted(
                    session,
                    running_count=running_local,
                    capacity=cap_local,
                    environments=[local],
                )
                # 415/433: one snapshot per tick, with Studio lanes and group
                # caps allocated jointly so neither blocks the other's jobs.
                (
                    studio,
                    group_concurrency,
                    blocked_job_ids,
                ) = await self._joint_admission(session)
                self._log_studio_waits(studio.wait_reasons)
                await self._fail_studio_load_losses(session, studio.load_failures)

                def _reserve_admitted_trials(job: JobSubmission) -> None:
                    candidates = [
                        value
                        for value in (
                            studio.reservations.get(job.job_id),
                            group_concurrency.reservations.get(job.job_id),
                        )
                        if value is not None
                    ]
                    if candidates:
                        reserve_lanes(job, min(candidates))

                for _ in range(self._settings.max_launches_per_tick):
                    claimed = None
                    if cap_local > 0 and local_kinds:
                        claimed = await store.claim(
                            session,
                            kinds=local_kinds,
                            environments=[local],
                            lease_seconds=self._settings.lease_seconds,
                            exclude_job_ids=blocked_job_ids,
                        )
                        if claimed is not None:
                            cap_local -= 1
                    if claimed is None and cap_remote > 0:
                        claimed = await store.claim(
                            session,
                            kinds=claim_kinds,
                            environments=remote,
                            lease_seconds=self._settings.lease_seconds,
                            exclude_job_ids=blocked_job_ids,
                        )
                        if claimed is not None:
                            cap_remote -= 1
                    if claimed is None:
                        break
                    _reserve_admitted_trials(claimed)
                    reservations.append(claimed)
                    touched += 1

                if aws_ready:
                    running_aws = await store.running_count(
                        session,
                        kinds=self._settings.kinds,
                        environments=[RunnerEnvironment.AWSBATCH.value],
                    )
                    # Deployment-wide cap across every group (229d); the
                    # per-group ceiling above is unrelated and stays.
                    cap_aws = max(
                        0,
                        self._services.settings.awsbatch.max_running_jobs - running_aws,
                    )
                    eligible_aws = [
                        job_id
                        for job_id in await self._aws_claimable_ids(session)
                        if job_id not in blocked_job_ids
                    ][:cap_aws]
                    await self._start_aws_admission(session, eligible_aws)
                    for _ in range(len(eligible_aws)):
                        claimed = await store.claim(
                            session,
                            kinds=claim_kinds,
                            environments=[RunnerEnvironment.AWSBATCH.value],
                            lease_seconds=self._settings.lease_seconds,
                            job_ids=eligible_aws,
                        )
                        if claimed is None:
                            break
                        _reserve_admitted_trials(claimed)
                        reservations.append(claimed)
                        touched += 1

                await session.commit()

            heartbeat_guards: dict[UUID, tuple[asyncio.Event, asyncio.Task[None]]] = {}
            for job in reservations:
                if job.lease_token is None:
                    continue
                stop = asyncio.Event()
                heartbeat_guards[job.job_id] = (
                    stop,
                    asyncio.create_task(
                        self._heartbeat_reservation(job.job_id, job.lease_token, stop)
                    ),
                )
            try:
                aws_jobs = [
                    job
                    for job in reservations
                    if job.environment == RunnerEnvironment.AWSBATCH.value
                ]
                if aws_jobs:
                    await self._launch_aws_jobs(
                        [job.job_id for job in aws_jobs], attempted_cancellations
                    )
                for job in reservations:
                    guard = heartbeat_guards.get(job.job_id)
                    try:
                        if job.environment != RunnerEnvironment.AWSBATCH.value:
                            await self.claim_and_launch(
                                session,
                                claimed_job=job,
                                check_ready=False,
                                cancellation_attempts=attempted_cancellations,
                            )
                    except BaseException:
                        if guard is not None:
                            guard[0].set()
                        # Release any row lock taken while materialising or
                        # recording this launch before its independent
                        # heartbeat is awaited.
                        await session.rollback()
                        if guard is not None:
                            await guard[1]
                            heartbeat_guards.pop(job.job_id, None)
                        raise

                    if guard is not None:
                        guard[0].set()
                    # Persist the handle (or nack) and release this job's row
                    # lock one launch at a time. Later reservations continue
                    # heartbeating while they wait for their turn.
                    await session.commit()
                    if guard is not None:
                        await guard[1]
                        heartbeat_guards.pop(job.job_id, None)
            finally:
                # Cancellation or a database error may leave reservations we
                # never reached. Do not leak their heartbeat tasks.
                if heartbeat_guards:
                    await session.rollback()
                for stop, _ in heartbeat_guards.values():
                    stop.set()
                if heartbeat_guards:
                    await asyncio.gather(
                        *(task for _, task in heartbeat_guards.values()),
                        return_exceptions=True,
                    )

            await self._maybe_reconcile_remote_lanes(session)

            # Include the jobs launched above, while retaining adoption of
            # durable RUNNING rows from before this worker/tick.
            running = await store.adopt_running(
                session,
                kinds=self._settings.kinds,
                exclude_job_ids=attempted_cancellations,
            )
            aws_running = [
                job.job_id
                for job in running
                if job.environment == RunnerEnvironment.AWSBATCH.value
            ]
            # Plain values, not ORM rows: a rollback inside one poll expires every
            # row loaded above and the next read would lazy-load (MissingGreenlet).
            local_running = [
                (job.job_id, job.cancel_requested_at is not None)
                for job in running
                if job.environment != RunnerEnvironment.AWSBATCH.value
            ]
            await session.commit()
            if aws_running:
                touched += await self._poll_aws_jobs(aws_running)
            for job_id, cancel_requested in local_running:
                if cancel_requested:
                    if (
                        len(attempted_cancellations)
                        >= self._settings.max_cancellations_per_tick
                    ):
                        continue
                    attempted_cancellations.add(job_id)
                row = await session.get(JobSubmission, job_id)
                if row is None:
                    continue
                if sa.inspect(row).expired:  # an earlier poll rolled back
                    await session.refresh(row)
                await self.poll(session, row)
                # Polling may ingest, remove credentials, and acknowledge a
                # terminal job.  Give each job its own durable boundary so a
                # later heartbeat/database failure cannot roll those effects
                # back after external cleanup has already happened.
                await session.commit()
                touched += 1

            await self._sweep_live_previews(session)
            await session.commit()
        return touched

    async def run_forever(self, stop: asyncio.Event | None = None) -> None:
        await self.resume()
        stop = stop or asyncio.Event()
        while not stop.is_set():
            try:
                await self.tick()
            except WorkerFailFast:
                raise
            except Exception:  # noqa: BLE001 -- the loop must outlive one bad tick
                logger.exception("worker tick failed; continuing")
            try:
                await asyncio.wait_for(
                    stop.wait(), timeout=self._settings.poll_interval_seconds
                )
            except TimeoutError:
                continue

    async def close(self) -> None:
        # 233c-2 review finding 1: never leave the tracked background build
        # orphaned -- wait for it (it always records its own outcome first).
        if self._runner_image_build_task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await self._runner_image_build_task
        # 423: a load cut off here reads as unloaded, so the next start reloads.
        for load in list(self._studio_load_jobs.values()):
            if load.task is not None and not load.task.done():
                load.task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await load.task
        self._studio_load_jobs.clear()
        runners = {id(self._services.runner): self._services.runner}
        runners.update(
            {id(runner): runner for runner in self._services.runners.values()}
        )
        for runner in runners.values():
            close = getattr(runner, "close", None)
            if close is not None:
                await close()


def _requested_machine_type(kwargs: Mapping[str, Any]) -> str | None:
    """The job's own machine type, or None so each candidate's order stands."""
    requested = kwargs.get("machine_type")
    return str(requested) if requested else None


def _requested_boot_disk(kwargs: Mapping[str, Any]) -> int | None:
    """The job's own boot disk (415), or None for the settings default."""
    requested = kwargs.get("disk_gb")
    return int(requested) if requested else None


def _provisioning_model(kwargs: Mapping[str, Any], settings: GcpBatchSettings) -> str:
    """Upper-cased once, as the runner sends it to Batch and the quota metric reads."""
    return str(kwargs.get("provisioning_model") or settings.provisioning_model).upper()


async def _release(
    session: AsyncSession, job: JobSubmission, lease_seconds: int
) -> None:
    """Give an adopted job a fresh lease token.

    Only used on resume: the row is legitimately running, but its lease belongs
    to a process that no longer exists.
    """
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4

    job.lease_token = uuid4()
    job.lease_expires_at = datetime.now(UTC) + timedelta(seconds=lease_seconds)
    await session.flush()
