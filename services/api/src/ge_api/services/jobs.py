"""Submitting a plain Harbor run against a task we already hold (ticket 014).

Every trial in the database arrived by importing a job directory someone ran by
hand, or -- since 010 -- by the gate ladder, which submits its own jobs and
names its own agents. Neither is the thing SPEC 8.7 item 1 actually promises:
*a lab hands us a job, and we run it*. This module is that entrypoint.

**It is deliberately thin, and the thinness is the design.** Everything hard is
already built and this file must not grow a second copy of any of it:

* the queue is `job_submissions` (`ge_worker.store`), leased with
  `FOR NO KEY UPDATE SKIP LOCKED`;
* the pre-flight refusal is `CostMeter.check_ceiling`, called here for the same
  reason `enqueue_gate_run` calls it -- a refusal has to reach the person who
  asked, and refusing at dequeue time tells them minutes later;
* the bytes are rebuilt on disk by `materialise_bundle`, keyed by content, and
  the *worker* does that rather than this module, because the process that runs
  Harbor is the one that needs Harbor's inputs on a filesystem it can see (D12);
* fan-out across agents and models, concurrency, retries and pass@k are all
  Harbor's. If any of them appears here the seam has slipped (D11).

So what is left is: name the bundle, name the agents, check the ceiling, insert
a row. That is the whole submission path, and it is short because the durable
parts were built first.

Ordinary launches also persist `task_id`: it is the stable server-side scope
used to serialize retries and simultaneous browser tabs before either can
create a second paid run. Historical and gate rows remain nullable.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import shutil
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from functools import partial
from itertools import chain
from pathlib import Path, PurePosixPath
from typing import Any, cast
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.adapters.harbor_roster import native_agent_definitions, native_key_provider
from ge_api.db.base import uuid_array
from ge_api.db.tables import (
    ADDITIONAL_GRADING,
    REPLACE_GRADING,
    Campaign,
    CampaignTask,
    DraftRevision,
    DraftRevisionRun,
    JobCredential,
    JobEnv,
    JobGatewayRoute,
    JobModelRoute,
    JobModelTarget,
    JobSandboxGpu,
    JobSandboxImage,
    JobSubmission,
    RunGroupAttemptExecution,
    RunGroupJob,
    Task,
    TaskDraft,
    Trial,
    UserCredential,
    ValidityGateRun,
)
from ge_api.schemas import (
    JobSubmitRequest,
    JudgeSelectorsRead,
    RunGroupLaunchRequest,
    TeamLaunchConfig,
)
from ge_api.services.api_proxy import (
    gateway_provider as credential_gateway_provider,
)
from ge_api.services.api_proxy import (
    proxy_catalog,
    proxy_provider,
    upstream_name,
)
from ge_api.services.continuation import (
    CONTINUATION_CONFIG_KEY,
    ContinuationPlan,
    plan_continuation,
    read_task_continuation,
)
from ge_api.services.credentials import (
    CREDENTIAL_RUN_SECONDS_CONFIG_KEY,
    CredentialPreflight,
    CredentialSelectionAmbiguous,
    CredentialUnusable,
    assert_usable_for_run,
    credential_health,
    credential_requirements_for_agents,
    is_raw_judge_credential,
    list_credentials,
    lock_credential_admission_scope,
    raw_judge_credential_refusal,
    read_credential,
    select_credentials_for_job,
)
from ge_api.services.endpoints import (
    OVER_COPIED_BUDGET_REFUSAL,
    SelfHostedAliasFacts,
    judge_admission_refusal,
    judge_sampling,
    owned_alias_facts,
    self_hosted_route_refusal,
)
from ge_api.services.evaluation_config import (
    campaign_judge_refusal,
    reasoning_effort_kwarg,
    same_judge_selectors,
)
from ge_api.services.evaluation_config_lineage import TEAM_OPERATOR_CONFIG_KEY
from ge_api.services.harness_releases import HarnessVersionRefused, release_digests
from ge_api.services.job_env import JobEnvRefused, build_job_env
from ge_api.services.launch_admission import admit_launch
from ge_api.services.launch_organization import OrganizationCache, retry_organization
from ge_api.services.model_catalogs import (
    ListingVersionRefused,
    borrowed_catalog,
    credential_ref,
    enumeration_credential,
    rejected_elsewhere,
    selected_account_catalog,
    user_listed_catalog,
)
from ge_api.services.owner_key_spend import OWNER_KEYS_SPEND_REFUSAL, spends_owner_keys
from ge_api.services.owner_trust import (
    LineageSubject,
    raw_judge_credential_admitted_for_subject,
    raw_judge_credentials_admitted_for_subjects,
    start_sh_refusal_for_subject,
)
from ge_api.services.regrade import (
    latest_regrade_choice,
    provenance_failure,
    regrade_task_choices,
    resolve_regrade_roots,
    source_agent_provenance,
    source_agent_requests,
)
from ge_api.services.run_outputs import (
    LOCAL_SHIP_PHASE,
    WORKER_LOCAL_ENVIRONMENTS,
    trial_subtree,
)
from ge_api.services.run_visibility import HARBOR_RUN_KIND
from ge_api.services.runs import config_agents, runs_team
from ge_api.services.skill_overlays import overlay_skills
from ge_api.services.trial_policy import (
    GRADING_REPLACEMENT_ACTIVE,
    authoritative_trial,
    scored_attempt,
)
from ge_api.services.visibility import runnable_to, trial_readable_to
from ge_api.settings import CredentialModelCatalog
from ge_cli_core.models.credential import GATEWAY_KINDS
from ge_cli_core.models.job_env import (
    JOB_ENV_SELECTOR_NAMES,
    effort_selector,
    judge_provider_for_selector,
    safe_job_env_selectors,
    with_default_judge_effort,
)
from ge_cli_core.models.model_providers import (
    CatalogSource,
    ModelProvider,
    ModelSurface,
    gateway_only_credential_providers,
    judge_billed_by_platform_gateway,
    litellm_byok_provider,
    litellm_byok_provider_for_model,
    own_key_judge_row,
    own_key_model,
    provider_for_harness,
)
from ge_cli_core.models.model_shapes import (
    is_self_hosted_alias,
    login_deployment_alias,
    self_hosted_canonical_model,
)
from ge_cli_core.models.platform_gateway_providers import (
    is_platform_gateway_model,
    normalize_platform_gateway_model,
)
from ge_core.adapters.cheaperinference_catalog import (
    cheaperinference_price_is_fresh,
    current_price,
)
from ge_core.adapters.direct_openrouter_gateway import budgeted_attempt_usd
from ge_core.adapters.factory import Services
from ge_core.adapters.model_catalogs import OPENROUTER_PROVIDER_ID, ModelCatalogService
from ge_core.bundle import (
    SKILL_OVERLAY_CONFIG_KEY,
    managed_task_reference_digest,
    materialise_bundle,
    skill_reference_digests,
    task_reference,
)
from ge_core.config import get_settings, retired_lane_refusal
from ge_core.gcp_batch.manifest import GRADED_IN_PLACE
from ge_core.gcp_batch.shape import phase_seconds, trial_waves
from ge_core.gcp_batch.start_sh import START_SH_KEY
from ge_core.harbor.batch_evidence import strict_tree_digest
from ge_core.harbor.compaction import CompactionSetting
from ge_core.harbor.continuation import TaskContinuation
from ge_core.harbor.evidence import LOCAL_JOBS_SUBDIR
from ge_core.harbor.harness_registry import HarnessRegistryView
from ge_core.harbor.harness_releases import harness_release, pinned_version
from ge_core.harbor.image_sources import POLICY, ImageSourceError
from ge_core.harbor.lane_reservation import strip_lane_reservation
from ge_core.harbor.launch_options import (
    CATALOG_CONTEXT_WINDOWS,
    CATALOG_EFFORTS,
    LaunchOption,
    LaunchOptionRefused,
    Scalar,
    admit_launch_options,
    catalog_choices_for,
    effort_option,
    spelled_scalar,
    takes_a_tier,
    user_facing_launch_options,
)
from ge_core.harbor.provider_support import (
    compaction_lands,
    compaction_setting_for,
    direct_route_records_no_provider,
    harness_admits_model,
)
from ge_core.harbor.regrade_policy import (
    agent_outputs_recorded,
    recorded_trial_complete,
    source_agent_failure_refusal,
    source_agent_refusal,
)
from ge_core.harbor.sampling_kwargs import run_sampling_kwargs
from ge_core.harbor.team_environment import (
    DEFAULT_TEAM_BUDGET_USD,
    TEAM_AGENT_NAME,
    admit_team_agent_kwargs,
    team_inner_harness,
)
from ge_core.lanes import RUNNER_IMAGE_LANES
from ge_core.layer_manifest import (
    MAX_LAYER_MANIFEST_BYTES,
    LayerManifestError,
    decode_layer_manifest,
    digest_bytes,
    encode_layer_manifest,
    fingerprint_entries,
    manifest_entry_bytes,
    read_layer_manifest,
)
from ge_core.models.credential import (
    RUNNABLE_HEALTH,
    CredentialKind,
    CredentialProvider,
    CredentialRole,
    credential_source_for,
    provider_display_name,
)
from ge_core.models.load_settings import LoadSettingValues, configuration_settings
from ge_core.models.review import ReviewState
from ge_core.models.sampling import SamplingValues, carried_sampling
from ge_core.models.start_env import JUDGE_ENV_PREFIX
from ge_core.models.task import TaskVisibility
from ge_core.ports.gateway_route import (
    GatewayChannel,
    GatewayProtocol,
    GatewayRouteLifecycle,
    GatewayRoutePlan,
)
from ge_core.ports.identity import Principal
from ge_core.ports.meter import CostMeter, enforce_ceiling
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogModel,
    CatalogUnavailableReason,
    FreshnessRequirement,
    ModelCatalog,
    ModelCredentialRef,
    ModelGateway,
    ModelPrice,
    ModelRoute,
    ModelRouteTarget,
    ModelSelection,
    ModelTarget,
    ObservedModelUsage,
    UsageDisposition,
    bound_price,
)
from ge_core.ports.runner import RunStatus, TeamExecutionDescriptor
from ge_core.ports.storage import ObjectStorage
from ge_core.run_plugins import JUDGE_ROLE, role_route_id
from ge_core.task_judge import missing_launch_judge_refusal, names_no_judge_selector
from ge_core.task_tree import ManifestTree

logger = logging.getLogger(__name__)

DEFAULT_JOB_ESTIMATED_TOKENS_PER_TRIAL = 100_000
DEFAULT_JOB_BLENDED_USD_PER_MILLION_TOKENS = 15.0
#: ``oracle`` needs no agent credential, but it still invokes a paid verifier.
#: Credential-free and spend-free are different properties; only Harbor's nop
#: agent is guaranteed to execute without a model call.
ZERO_COST_NATIVE_AGENTS = frozenset({"nop"})
GRADING_SOURCE_KIND_REFUSAL = "grader-only retry requires an ordinary Harbor run"
GRADING_ACTIVE_REPLACEMENT = "grading replacement is active"
GRADING_PURPOSES = (REPLACE_GRADING, ADDITIONAL_GRADING)
ADDITIONAL_GRADING_UNSCORED = "another judge grades only a run that scored"
JUDGE_REQUIRED = "name the judge to add (REWARDKIT_JUDGE)"
OWN_KEY_JUDGE_REFUSAL = (
    "a judge on a saved API key needs the gateway, which this deployment has off"
)
#: Why another user's grading of a run offers no Retry: a replace is the run owner's.
OWNER_REGRADES_THE_RUN = "only the run's owner regrades it; add another judge instead"
#: Why a counted regrade cannot leave the setup of a campaign that has not published.
CAMPAIGN_REGRADE_LOCKED = "a campaign keeps its lane until it publishes"
CAMPAIGN_REGRADE_JUDGE_LOCKED = (
    "a campaign keeps its judge and reasoning level until it publishes"
)
OTHERS_RUN_OWN_VERSION = (
    "a judge added to another user's run grades its own task version on its own lane"
)
GRADING_OUTPUTS_UNAVAILABLE = "retained agent outputs are unavailable"
RETAINED_AGENT_RESULT_MISSING = "retained trial has no successful agent result"
VERSION_NEEDS_ADMISSION = (
    "a regrade against another task version or lane, or of a start.sh run, "
    "needs lane admission"
)


def no_task_refusal(task_id: UUID | None) -> str:
    """The refusal for a task version the principal cannot see, or that is gone."""
    return f"no task {task_id}"


GRADING_OUTPUTS_TOO_LARGE = "retained agent outputs exceed the regrade evidence bound"
#: Most bytes a worker-local regrade will digest in the API process; matches
#: the trial artifact snapshot default (Codex PR 397 security review).
REGRADE_EVIDENCE_MAX_BYTES = 2 * 1024**3
#: Most tree entries a worker-local regrade will list; empty files bypass the
#: byte bound (Codex PR 397 r2). Matches the trial artifact snapshot default.
REGRADE_EVIDENCE_MAX_ENTRIES = 100_000
#: Path metadata is unbounded by file size (Codex PR 397 r3): the manifest a
#: regrade digests may not exceed what any layer-manifest reader accepts.
REGRADE_EVIDENCE_MAX_MANIFEST_BYTES = MAX_LAYER_MANIFEST_BYTES


class JobSubmissionRefused(RuntimeError):
    """The job cannot be run against the task it named.

    A task with no `archive_digest` has no bundle in the store, so there is
    nothing to put on disk for Harbor to read. Raised rather than enqueued and
    failed later: a job that can never launch should be refused while the
    caller is still there to be told.
    """


class ModelListUnread(JobSubmissionRefused):
    """The credential's model list is still being made or could not be read, so nobody
    knows whether it serves the model."""

    def __init__(
        self, message: str, reason: CatalogUnavailableReason | None = None
    ) -> None:
        """Keep the list's *reason* beside the text a person reads."""
        super().__init__(message)
        self.reason = reason


class EffortUnnamed(JobSubmissionRefused):
    """The pick runs only at a reasoning effort, and the launch names none."""


class OwnKeyCatalogUnreadable(ModelListUnread):
    """The key's model list could not be read, whatever the credential's state."""


class OwnKeyCatalogRetryable(OwnKeyCatalogUnreadable):
    """The original account's listing failed without a permanent credential verdict."""


#: How long a held job waits on the publish it started before failing outright,
#: with the same "resubmit" text the refusal would have used (422).
IMAGE_PUBLISH_WAIT_CEILING = timedelta(minutes=45)


def _declared_run_seconds(task: TaskContinuation | None, waves: int = 1) -> float:
    """Both phases' clocks for each wave of trials a credential must outlive, counted
    as the Batch limit does; 0 when the task declares no finite agent time."""
    # A verifier-only task gets the usual lead: none of the 258 run-group tasks declares
    # a verifier timeout without an agent one, and all 25 checked-in multi-step
    # task.tomls declare a root [agent] timeout (checked 2026-10-29).
    if task is None or not task.agent_timeout_sec or math.isinf(task.agent_timeout_sec):
        return 0.0
    return float(
        waves * sum(phase_seconds(p, task.clocks) for p in ("agent", "verifier"))
    )


def _lead_waves(
    n_attempts: int,
    targets: Sequence[ModelTarget],
    agents: Sequence[str],
    models: Sequence[str] | None,
) -> int:
    """The waves of trials a credential must outlive, over the entries
    `task_job_config` submits (`_agent_entries`)."""
    entries = _agent_entries(agents, models, targets)
    # One at a time: admission stamps the trials run at once after this preflight,
    # and may grant fewer than Harbor's four (`reserve_group_trials`).
    return trial_waves({"n_attempts": n_attempts, "agents": entries}, 1)


def longest_declared_run(
    continuations: Iterable[TaskContinuation | None],
    *,
    n_attempts: int,
    agents: Sequence[str],
    models: Sequence[str] | None,
    targets: Sequence[ModelTarget],
) -> float:
    """The longest run any of these tasks declares under one launch's settings, never
    less than the run `submit_task_job` asks its credential preflight to cover."""
    waves = _lead_waves(n_attempts, targets, agents, models)
    return max((_declared_run_seconds(c, waves) for c in continuations), default=0.0)


def _agent_entries(
    agents: Sequence[str],
    models: Sequence[str] | None = None,
    targets: Sequence[ModelTarget] | None = None,
    *,
    direct_proxy: bool = False,
) -> list[dict[str, Any]]:
    """Harbor's `agents` entries: one per target, else one per agent and model."""
    if targets:
        return [
            {
                "name": target.harness,
                "model_name": target.provider_model_id
                if direct_proxy
                else f"openrouter/{target.provider_model_id}",
            }
            for target in targets
        ]
    if models:
        return [
            {"name": agent, "model_name": model} for agent in agents for model in models
        ]
    return [{"name": agent} for agent in agents]


async def publish_org(session: AsyncSession, job: JobSubmission) -> str | None:
    """The org whose images a held job waits on: its task's, or its draft's; a gate
    job (Harbor checks) names its task version or draft revision on its gate run."""
    task_id = job.task_id
    draft_org = sa.select(TaskDraft.org).join(
        DraftRevision, DraftRevision.draft_id == TaskDraft.draft_id
    )
    if task_id is None:
        org = await session.scalar(
            draft_org.join(
                DraftRevisionRun,
                DraftRevisionRun.revision_id == DraftRevision.revision_id,
            ).where(DraftRevisionRun.job_id == job.job_id)
        )
        gate = None if org else await session.get(ValidityGateRun, job.job_id)
        if gate is None:
            return org
        if gate.draft_revision_id is not None:
            return await session.scalar(
                draft_org.where(DraftRevision.revision_id == gate.draft_revision_id)
            )
        task_id = gate.task_id
    return await session.scalar(sa.select(Task.org).where(Task.task_id == task_id))


@dataclass(frozen=True, slots=True)
class ImagePublishPlan:
    """A dataset workflow a new job will wait for once its spend checks pass."""

    workflow_id: str
    start: Callable[[], Awaitable[str]]


async def publish_admitted_images(plans: Iterable[ImagePublishPlan]) -> None:
    """Start or join each dataset workflow once for the admitted jobs."""
    started: set[str] = set()
    for plan in plans:
        if plan.workflow_id not in started:
            await plan.start()
            started.add(plan.workflow_id)


def image_publish_hold(workflow_id: str | None) -> dict[str, Any]:
    """The columns that hold a job on the image publish *workflow_id*; the worker
    starts or joins it and maps the task's images before launch."""
    return {
        "wait_reason": "image_publish",
        "last_error": (
            f"waiting for image publish {workflow_id}" if workflow_id else None
        ),
    }


async def replacement_images(
    session: AsyncSession, source: JobSubmission
) -> tuple[list[JobSandboxImage], dict[str, Any]]:
    """A replacement's images (frozen digests kept, the rest mapped afresh) and its
    hold on the org's image publish while a reference is unmapped, whoever retries."""
    from ge_api.services.image_bindings import task_image_map, valid_digest_alias

    kept = [
        JobSandboxImage(
            reference=row.reference, registry_reference=row.registry_reference
        )
        for row in source.sandbox_images
    ]
    task = await session.get(Task, source.task_id) if source.task_id else None
    refs = None if task is None else task.runtime_image_references
    if refs is None or task is None or task.runtime_image_policy == POLICY:
        return kept, await pending_publish_hold(session, source)
    # A frozen row stays even when the index omits it: a registry pin never appears
    # there, and a stale index has not learned what admission read from the bundle.
    frozen = {
        row.reference: row
        for row in kept
        if valid_digest_alias(row.reference, row.registry_reference)
    }
    mapping, unmapped = await task_image_map(
        session, [ref for ref in refs if ref not in frozen], task_id=task.task_id
    )
    images = [
        *frozen.values(),
        *(
            JobSandboxImage(reference=ref, registry_reference=target)
            for ref, target in mapping.items()
        ),
    ]
    if not unmapped:
        return images, {}
    # Any user's retry may start the org's publish: one run per org, of that org's own
    # images. The admin rule stays on a fresh submit's route.
    return images, await publish_hold(session, source)


async def pending_publish_hold(
    session: AsyncSession, source: JobSubmission
) -> dict[str, Any]:
    """A replacement of a source that died held on its image publish is held
    too (422, Codex security PR 425), so the worker remaps before launch."""
    if source.wait_reason != "image_publish":
        return {}
    return await publish_hold(session, source)


async def publish_hold(session: AsyncSession, source: JobSubmission) -> dict[str, Any]:
    """The columns that hold a replacement on its dataset's image publish; the worker
    starts or joins that publish and maps the task's images before launch."""
    from ge_api.services.temporal_control import images_workflow_id

    org = await publish_org(session, source)
    return image_publish_hold(images_workflow_id(org) if org else None)


def replacement_hold(
    images: Sequence[JobSandboxImage], publish_hold: Mapping[str, Any] | None
) -> dict[str, Any]:
    """A replacement's wait: its image publish, else the worker's one probe of its
    images at claim (427), so no retry holds its request on the registry."""
    # Review note: a publish hold skips the probe, as on a launch, so a frozen image
    # lost while another is unmapped would fail at the VM's pull. 0 of 8,333 jobs in 60
    # days (2026-10-31) recorded a lost image, and cleanup only deletes runner builds.
    if publish_hold:
        return dict(publish_hold)
    return {"wait_reason": "sandbox_preflight"} if images else {}


class ActiveJobInvariantError(RuntimeError):
    """A principal/task scope contains more than one nonterminal platform run."""


def judge_key_secret_ref(
    lifecycle: GatewayRouteLifecycle, job_id: UUID, model: str, judge_model: str | None
) -> str | None:
    """Where a run's judge-only key is stored (STA-101, TM-26), so an agent phase
    never holds a gateway judge's alias. None without one, or when it is *model*."""
    if judge_model is None or judge_model == model:
        return None
    return lifecycle.secret_ref(role_route_id(job_id, JUDGE_ROLE))


@dataclass(frozen=True, slots=True)
class PlatformGatewayIntent:
    lifecycle: GatewayRouteLifecycle
    plan: GatewayRoutePlan
    #: A gateway judge alias the verifier reaches on its own key (144, STA-101).
    judge_model: str | None = None
    model_quantization: str | None = None
    judge_model_quantization: str | None = None
    model_context_length: int | None = None
    judge_model_context_length: int | None = None
    #: The agents told to compact against that window, sorted: applied, not asked.
    compaction: tuple[str, ...] = ()
    model_supports_reasoning: bool | None = None
    model_default_reasoning_effort: str | None = None
    model_sampling: SamplingValues | None = None
    judge_model_sampling: SamplingValues | None = None
    #: The Studio model's last-load settings and lanes, frozen beside its sampling.
    #: Review (Codex, PR 766): the judge's load settings are not frozen, by design. A
    #: judge reloaded while a run is queued grades with what it serves; refusing that
    #: run would be one more internal-match refusal the owner asked to dial back.
    model_load_settings: LoadSettingValues | None = None
    model_parallel_slots: int | None = None
    credential_id: UUID | None = None
    provider: CredentialProvider | None = None
    upstream_model: str | None = None
    deployment_alias: str | None = None
    input_cost_per_token: float | None = None
    output_cost_per_token: float | None = None
    cache_read_input_token_cost: float | None = None
    cache_creation_input_token_cost: float | None = None
    catalog_endpoint: str | None = None
    catalog_observed_at: datetime | None = None
    #: The user key this route was admitted on; an in-place edit swaps it.
    credential_secret_ref: str | None = None
    #: The catalog's per-request fee. A resubmit reads it back off the route row.
    request_cost: float | None = None
    #: The owned alias's listing for this admission, outside the frozen route.
    endpoint_model: CatalogModel | None = None

    @property
    def identity(self) -> tuple[object, ...]:
        return (
            self.lifecycle.gateway_id,
            # The gateway entry, so a route admitted under its alias compares equal.
            self.deployment_alias or self.plan.gateway_model,
            self.judge_model,
            self.model_quantization,
            self.judge_model_quantization,
            self.credential_id,
            self.upstream_model,
            self.model_sampling or None,
            self.judge_model_sampling or None,
            _compacting_window(self.model_context_length, bool(self.compaction)),
            self.judge_model_context_length,
            configuration_settings(self.model_load_settings),
            self.compaction,
        )

    def route_row(self, *, job_id: UUID) -> JobGatewayRoute:
        """The job's gateway route row, keyed by its own alias and secret path."""
        return JobGatewayRoute(
            gateway_id=self.lifecycle.gateway_id,
            key_alias=f"ge-job-{job_id}",
            model=self.plan.gateway_model,
            judge_model=self.judge_model,
            model_quantization=self.model_quantization,
            judge_model_quantization=self.judge_model_quantization,
            model_context_length=self.model_context_length,
            judge_model_context_length=self.judge_model_context_length,
            compaction=bool(self.compaction),
            model_supports_reasoning=self.model_supports_reasoning,
            model_default_reasoning_effort=self.model_default_reasoning_effort,
            model_sampling=self.model_sampling,
            judge_model_sampling=self.judge_model_sampling,
            # Review (argument text copied onto every route of a run group): each job
            # keeps its own frozen values so a retry or regrade reads them without its
            # group, as with sampling. A list at the 32,768-character bound on every
            # task of the largest benchmark is one owner's deliberate act.
            model_load_settings=self.model_load_settings,
            model_parallel_slots=self.model_parallel_slots,
            protocol=self.plan.protocol.value,
            secret_ref=self.lifecycle.secret_ref(job_id),
            judge_secret_ref=judge_key_secret_ref(
                self.lifecycle, job_id, self.plan.gateway_model, self.judge_model
            ),
            funding_route=("byo_api_key" if self.credential_id else "platform"),
            credential_id=self.credential_id,
            credential_secret_ref=self.credential_secret_ref,
            provider=self.provider,
            upstream_model=self.upstream_model,
            deployment_alias=self.deployment_alias,
            input_cost_per_token=self.input_cost_per_token,
            output_cost_per_token=self.output_cost_per_token,
            cache_read_input_token_cost=self.cache_read_input_token_cost,
            cache_creation_input_token_cost=self.cache_creation_input_token_cost,
            request_cost=self.request_cost,
            catalog_endpoint=self.catalog_endpoint,
            catalog_observed_at=self.catalog_observed_at,
        )


# Review finding shown invalid: these helpers stay beside the quote they feed.
# Submission and the worker already call this module; a second module would be
# another home for the same policy, and this change adds no new caller.
OWN_KEY_BUDGET_CONFIG_KEY = "ge_own_key_budget"


@dataclass(frozen=True, slots=True)
class OwnKeyBudget:
    """Submission inputs for repricing a held route while keeping other spend."""

    base_estimated_usd: float
    estimated_tokens: int
    additional_estimated_usd: float
    trial_count: int | None = None


def own_key_budget(config: Mapping[str, Any]) -> OwnKeyBudget | None:
    """Read complete stored repricing inputs, or None when absent or malformed."""
    values = config.get(OWN_KEY_BUDGET_CONFIG_KEY)
    if not isinstance(values, dict):
        return None
    base = values.get("base_estimated_usd")
    tokens = values.get("estimated_tokens")
    additional = values.get("additional_estimated_usd")
    trials = values.get("trial_count")
    if (
        type(base) not in (int, float)
        or type(tokens) is not int
        or tokens <= 0
        or type(additional) not in (int, float)
        or ("trial_count" in values and (type(trials) is not int or trials <= 0))
    ):
        return None
    try:
        base = float(cast(int | float, base))
        additional = float(cast(int | float, additional))
    except OverflowError:
        return None
    if (
        not math.isfinite(base)
        or base < 0
        or not math.isfinite(additional)
        or additional < 0
    ):
        return None
    return OwnKeyBudget(
        base,
        tokens,
        additional,
        trials if "trial_count" in values else None,
    )


def own_key_request_cost(price: ModelPrice | None) -> float:
    """The fee in an admitted quote; zero records that no fee was quoted."""
    if price is None or price.request_usd is None:
        return 0.0
    return float(price.request_usd)


def own_key_quote_bounds(
    budget: OwnKeyBudget, config: Mapping[str, Any]
) -> tuple[int, int]:
    """Per-trial tokens and the trial count for a stored own-key quote.
    When the count does not divide the allowance, one trial covers all of it."""
    trials = budget.trial_count
    # Review finding shown invalid (2026-11-27): this fallback only covers a
    # stored budget that omits trial_count. Reprice calls it from service.py,
    # and a new job writes trial_count with the allowance. The stored agent
    # list is unique harnesses and cannot recover a gateway target count.
    if trials is None:
        attempts = config.get("n_attempts")
        agents = config.get("agents")
        trials = (
            attempts * len(agents)
            if type(attempts) is int
            and attempts > 0
            and isinstance(agents, list)
            and agents
            else 1
        )
    if budget.estimated_tokens % trials != 0:
        return budget.estimated_tokens, 1
    return budget.estimated_tokens // trials, trials


def _quote_model_price(price: PlatformGatewayIntent | OwnKeyPrice) -> ModelPrice:
    """The stored rates the shared attempt budget multiplies, fee included."""
    request: float | None
    if isinstance(price, OwnKeyPrice):
        request = own_key_request_cost(price.model.price)
        observed = price.catalog_observed_at
    else:
        request = price.request_cost
        observed = price.catalog_observed_at or datetime.now(UTC)

    def rate(value: float) -> Decimal:
        """One stored rate at the route column's scale."""
        return bound_price(Decimal(str(value)))

    return ModelPrice(
        input_usd_per_token=rate(price.input_cost_per_token or 0),
        output_usd_per_token=rate(price.output_cost_per_token or 0),
        input_cache_read_usd_per_token=(
            None
            if price.cache_read_input_token_cost is None
            else rate(price.cache_read_input_token_cost)
        ),
        input_cache_write_usd_per_token=(
            None
            if price.cache_creation_input_token_cost is None
            else rate(price.cache_creation_input_token_cost)
        ),
        request_usd=None if request is None else rate(request),
        observed_at=observed,
    )


def own_key_estimated_usd(
    base_estimated_usd: float,
    price: PlatformGatewayIntent | OwnKeyPrice,
    *,
    tokens_per_trial: int,
    trial_count: int,
) -> float:
    """The direct attempt budget for every trial, floored at the original base."""
    total = (
        budgeted_attempt_usd(_quote_model_price(price), tokens_per_trial) * trial_count
    )
    return max(base_estimated_usd, float(total))


_STORED_ESTIMATE_USD = Decimal("0.00000001")


def same_stored_estimate(left: float | None, right: float | None) -> bool:
    """Whether two job estimates are one quote at the stored comparison scale."""
    if left is None or right is None:
        return left is right
    return _stored_estimate(left) == _stored_estimate(right)


def stored_estimate_rose(fresh: float, previous: float) -> bool:
    """Whether *fresh* is higher than *previous* at the stored comparison scale."""
    return _stored_estimate(fresh) > _stored_estimate(previous)


def _stored_estimate(value: float) -> Decimal:
    """One job estimate at one hundred-millionth of a dollar.
    A value the decimal context cannot quantize compares as itself."""
    amount = Decimal(str(value))
    try:
        return amount.quantize(_STORED_ESTIMATE_USD)
    except InvalidOperation:
        return amount


def _with_user_gateway_budget(
    base_estimated_usd: float,
    intent: PlatformGatewayIntent | None,
    *,
    estimated_tokens_per_trial: int,
    trial_count: int,
) -> float:
    """Raise an own-key route's base to the shared per-trial attempt budget."""
    if (
        intent is None
        or intent.credential_id is None
        or intent.input_cost_per_token is None
    ):
        return base_estimated_usd
    return own_key_estimated_usd(
        base_estimated_usd,
        intent,
        tokens_per_trial=estimated_tokens_per_trial,
        trial_count=trial_count,
    )


def _launch_estimate_usd(
    intent: PlatformGatewayIntent | None,
    *,
    agents: list[str],
    models: list[str] | None,
    caller_estimated_usd: float | None,
    n_attempts: int,
    tokens_per_trial: int,
    blended_usd_per_million_tokens: float,
    trial_count: int,
    judge_selector: str | None,
    proxy_targets: Sequence[ModelTarget] = (),
) -> tuple[float, float, float]:
    """The base, budgeted total and judge share the spend check prices a launch at."""
    if proxy_targets:
        agents = [target.harness for target in proxy_targets]
        models = None
    server_estimate = estimate_task_job_usd(
        agents=agents,
        models=[intent.plan.gateway_model] if intent is not None else models,
        n_attempts=n_attempts,
        tokens_per_trial=tokens_per_trial,
        usd_per_million_tokens=blended_usd_per_million_tokens,
    )
    # A caller may claim a task costs more, never less than the platform derives
    # from the requested fan-out, whatever entrypoint reached this function.
    base = max(server_estimate, caller_estimated_usd or 0.0)
    total = _with_user_gateway_budget(
        base,
        intent,
        estimated_tokens_per_trial=tokens_per_trial,
        trial_count=trial_count,
    )
    judge = 0.0
    if intent is not None and _billed_gateway_judge(judge_selector):
        # The judge spends on its own key: budget one more trial's worth each.
        judge = estimate_task_job_usd(
            agents=["judge"],
            models=None,
            n_attempts=trial_count,
            tokens_per_trial=tokens_per_trial,
            usd_per_million_tokens=blended_usd_per_million_tokens,
        )
    return base, total + judge, judge


def _billed_gateway_judge(selector: str | None) -> ModelProvider | None:
    """The gateway-routed judge row the platform pays for, if `selector` names one."""
    provider = _judge_rides_platform_gateway(selector)
    return (
        provider
        if provider is not None and judge_billed_by_platform_gateway(provider)
        else None
    )


def _own_key_routing(lifecycle: GatewayRouteLifecycle | None) -> bool:
    """Whether this deployment can route a saved key through its gateway."""
    return lifecycle is not None and get_settings().cheaperinference_byok_enabled


def _judge_key_through_gateway(
    env: dict[str, str] | None,
    *,
    judge_credential_id: UUID | None,
    gateway_on: bool,
) -> dict[str, str] | None:
    """A judge on its provider's own route with a key takes that row's own-key route,
    so every judge on a saved key goes through the gateway this deployment runs."""
    judge = (env or {}).get("REWARDKIT_JUDGE", "")
    if not gateway_on or judge_credential_id is None:
        return env
    row = judge_provider_for_selector(judge)
    own_key = row.own_key_judge_prefix if row is not None else None
    if row is None or own_key is None or judge.startswith(f"{own_key}/"):
        return env
    if not judge.startswith(f"{row.judge_route_prefix}/"):
        return env
    assert env is not None
    model = judge.removeprefix(f"{row.judge_route_prefix}/")
    return {**env, "REWARDKIT_JUDGE": f"{own_key}/{model}"}


def _judge_rides_platform_gateway(selector: str | None) -> ModelProvider | None:
    """The provider row, when `selector` names a judge that takes no
    credential of its own and rides the job's gateway route instead (425)."""
    provider = judge_provider_for_selector(selector)
    if provider is not None and provider.judge_via_platform_gateway:
        return provider
    return None


def catalog_reasoning(model: CatalogModel | None) -> tuple[bool | None, str | None]:
    """Whether a catalog row takes an effort and the provider's default for it;
    a row that lists no efforts says nothing, so both stay unknown."""
    # Review finding shown invalid: vendor catalogs are fixed endpoints no user can
    # redirect; the copied-settings budget guards self-hosted. A cap needs an incident.
    if model is None or not model.efforts:
        return None, None
    return True, model.default_effort or None


async def _with_catalog_facts(
    intent: PlatformGatewayIntent,
    catalogs: ModelCatalogService | None,
    *,
    session: AsyncSession,
    admission: ModelAdmission,
) -> PlatformGatewayIntent:
    """Freeze a platform route's catalog reasoning and window; a catalog it cannot
    read freezes nothing and refuses nothing."""
    if catalogs is None or intent.deployment_alias is not None:
        return intent
    model = intent.plan.gateway_model
    try:
        catalog = await admission.catalog(
            session,
            catalogs,
            model.partition("/")[0],
            freshness=FreshnessRequirement.DISPLAY_ALLOW_STALE,
        )
    except KeyError:
        return intent
    listed = next((m for m in catalog.models if m.harbor_model_name == model), None)
    supports, default = catalog_reasoning(listed)
    if supports is not None:
        intent = replace(
            intent,
            model_supports_reasoning=supports,
            model_default_reasoning_effort=default,
        )
    if listed is not None and intent.model_context_length is None:
        intent = replace(intent, model_context_length=listed.context_length)
    return intent


def _compacting_window(window: int | None, compacts: bool) -> int | None:
    """The window a route's identity compares: only a compacting route is told
    anything from it, so a catalog that re-lists a window changes no other job."""
    return window if compacts else None


# Review (a ticked card the catalog read at submit cannot size is dropped, not
# refused): the card reads the same catalog row the route freezes, and a launch
# refusal is barred by CLAUDE.md Code rule 14; the run's settings show no compact_at.
def _with_compaction(
    intent: PlatformGatewayIntent,
    harnesses: Sequence[str],
    choices: Mapping[str, bool] | None,
) -> PlatformGatewayIntent:
    """Compact each agent whose card is switched on and whose setting lands on 90% of
    the route's window; a card left out, or `false`, sends no setting."""
    return replace(
        intent,
        compaction=tuple(
            sorted(
                harness
                for harness in set(harnesses)
                if (choices or {}).get(harness) is True
                and compaction_lands(harness, intent.model_context_length)
            )
        ),
    )


def _is_team_agents(agents: Sequence[str]) -> bool:
    """Whether *agents* names `team-agent` exclusively (including duplicates)."""
    return bool(agents) and set(agents) == {TEAM_AGENT_NAME}


def _gateway_harnesses(
    agents: Sequence[str],
    targets: Sequence[ModelTarget],
    agent_options: Mapping[str, Any] | None = None,
) -> tuple[str, ...]:
    """Resolve harnesses for gateway route planning (inner harness for `team-agent`)."""
    if targets:
        return tuple(dict.fromkeys(target.harness for target in targets))
    if _is_team_agents(agents):
        return (team_inner_harness({"kwargs": agent_options or {}}),)
    return tuple(dict.fromkeys(agents))


_MISSING_ENDPOINT_MODEL = (
    "self-hosted model is not served by one of your connected endpoints"
)


def _platform_gateway_intent(
    lifecycle: GatewayRouteLifecycle | None,
    *,
    registry: HarnessRegistryView | None,
    targets: Sequence[ModelTarget],
    agents: Sequence[str],
    models: Sequence[str] | None,
    submitted_by: str | None,
    credential_id: UUID | None,
    litellm_key: str | None,
    self_hosted: Mapping[str, SelfHostedAliasFacts] | None = None,
    judge_selector: str | None = None,
    judge_credential_id: UUID | None = None,
    agent_options: Mapping[str, Any] | None = None,
) -> PlatformGatewayIntent | None:
    """Validate explicit platform routing and bind its durable intent."""
    if lifecycle is None:
        gateway_judge = _judge_rides_platform_gateway(judge_selector)
        if gateway_judge is not None:
            if gateway_judge.id == "cheaperinference":
                raise JobSubmissionRefused(
                    "the CheaperInference judge rides the run's platform "
                    "gateway route; pick a gateway-routed target or another "
                    "judge"
                )
            raise JobSubmissionRefused(
                f"a {gateway_judge.id} judge requires the platform gateway route"
            )
        return None
    if registry is None:
        raise JobSubmissionRefused("retained harness routing evidence is unavailable")
    if submitted_by is None:
        raise JobSubmissionRefused("platform gateway routing requires a submitter")
    if credential_id is not None or litellm_key is not None:
        raise JobSubmissionRefused(
            "platform gateway routing cannot be combined with another agent key"
        )
    named = (
        [target.provider_model_id for target in targets]
        if targets
        else list(models or ())
    )
    try:
        requested = {
            model
            if is_self_hosted_alias(model)
            else normalize_platform_gateway_model(model)
            for model in named
        }
    except ValueError as exc:
        raise JobSubmissionRefused(str(exc)) from exc
    if len(requested) != 1:
        raise JobSubmissionRefused(
            "one platform gateway job must use one exact provider model"
        )
    model = next(iter(requested))
    harnesses = _gateway_harnesses(agents, targets, agent_options)
    if any(harness in ZERO_COST_NATIVE_AGENTS for harness in harnesses):
        raise JobSubmissionRefused(
            "zero-cost harnesses do not use the platform model gateway"
        )
    facts = self_hosted or {}
    model_quantization: str | None = None
    model_context_length: int | None = None
    model_sampling: SamplingValues | None = None
    model_load_settings: LoadSettingValues | None = None
    model_parallel_slots: int | None = None
    reasoning: tuple[bool | None, str | None] = (None, None)
    deployment_alias: str | None = None
    try:
        if is_self_hosted_alias(model):
            if model not in facts:
                raise JobSubmissionRefused(_MISSING_ENDPOINT_MODEL)
            if facts[model].requires_quantization:
                raise JobSubmissionRefused(
                    "self-hosted GGUF model quantization is unknown; "
                    "refresh the endpoint or declare it"
                )
            if facts[model].copied_over_budget:
                raise JobSubmissionRefused(OVER_COPIED_BUDGET_REFUSAL)
            if not facts[model].has_lanes and not facts[model].worker_loadable:
                raise JobSubmissionRefused(
                    f"load the model on {facts[model].endpoint_label} before launching"
                )
            model_quantization = facts[model].quantization
            model_context_length = facts[model].context_length
            model_load_settings = facts[model].load_settings
            model_parallel_slots = facts[model].parallel_slots
            reasoning = (
                facts[model].supports_reasoning,
                facts[model].default_reasoning_effort,
            )
            # The job carries the model's own name; the alias only names its entry.
            plan = registry.self_hosted_plan(
                harnesses, self_hosted_canonical_model(facts[model].model_id)
            )
            deployment_alias = model
            # Only what the route's protocol carries is recorded: top-k set on
            # the model never reaches the server on the Anthropic route.
            model_sampling = carried_sampling(
                facts[model].sampling, plan.protocol.value
            )
        else:
            # Review finding shown invalid: "platform gateway" and "platform provider"
            # name the LiteLLM service and its registry, not who pays, so the #1581
            # owner's-keys wording does not apply to this message.
            if not is_platform_gateway_model(model):
                raise JobSubmissionRefused(
                    "platform gateway model must be qualified by a registered "
                    "platform provider"
                )
            plan = registry.platform_litellm_plan(harnesses, model)
    except ValueError as exc:
        raise JobSubmissionRefused(str(exc)) from exc
    judge_model, judge_model_quantization = _gateway_judge_intent(
        facts,
        judge_selector=judge_selector,
        judge_credential_id=judge_credential_id,
    )
    return PlatformGatewayIntent(
        lifecycle=lifecycle,
        plan=plan,
        judge_model=judge_model,
        model_quantization=model_quantization,
        judge_model_quantization=judge_model_quantization,
        model_context_length=model_context_length,
        judge_model_context_length=facts[judge_model].context_length
        if judge_model is not None and judge_model in facts
        else None,
        model_supports_reasoning=reasoning[0],
        model_default_reasoning_effort=reasoning[1],
        model_sampling=model_sampling,
        judge_model_sampling=judge_sampling(facts, judge_model),
        # Review (no load settings frozen for a self-hosted judge): a run graded by a
        # self-hosted judge joins no round, so nothing would compare a judge's KV cache
        # type or arguments; the route has one set of these columns, the agent
        # model's. Recording a judge's would be four more columns and a second check.
        model_load_settings=model_load_settings,
        model_parallel_slots=model_parallel_slots,
        deployment_alias=deployment_alias,
        endpoint_model=facts[model].catalog_model if deployment_alias else None,
    )


def _gateway_judge_intent(
    self_hosted: Mapping[str, SelfHostedAliasFacts],
    *,
    judge_selector: str | None,
    judge_credential_id: UUID | None,
) -> tuple[str | None, str | None]:
    """Validate and freeze a judge routed by the job's own gateway route
    (self-hosted or CheaperInference, 425): never a separate credential."""
    provider = _judge_rides_platform_gateway(judge_selector)
    if provider is None:
        return None, None
    if judge_credential_id is not None:
        raise JobSubmissionRefused(
            f"a {provider.id} judge grades through the platform gateway; "
            "it cannot be combined with a judge credential"
        )
    assert judge_selector is not None
    # Strip only the outer litellm wrapper, if any: the gateway's own
    # registered alias keeps the row's harbor model name (425's compound
    # judge_route_prefix is a client-facing fact, not the gateway's key).
    outer = provider.judge_route_wrapper or provider.harbor_model_prefix
    alias = judge_selector.removeprefix(f"{outer}/")
    if provider.id != "self-hosted":
        return alias, None
    judge_facts = self_hosted.get(alias)
    if judge_facts is None:
        raise JobSubmissionRefused(
            "self-hosted judge is not served by one of your connected endpoints"
        )
    if (refusal := judge_admission_refusal(judge_facts)) is not None:
        raise JobSubmissionRefused(refusal)
    if not judge_facts.has_lanes and not judge_facts.worker_loadable:
        raise JobSubmissionRefused(
            f"load the judge model on {judge_facts.endpoint_label} before launching"
        )
    return alias, judge_facts.quantization


def _can_reuse_own_key_quote(
    route: JobGatewayRoute,
    credential: UserCredential,
    *,
    gateway_id: str,
    model: str,
) -> bool:
    """Whether this active route can replay its stored quote for the key and model."""
    return (
        route.is_byok
        and route.gateway_id == gateway_id
        and route.provider is credential.provider
        and route.credential_id == credential.credential_id
        and route.model == model
        and route.input_cost_per_token is not None
        and route.output_cost_per_token is not None
        and (
            (route.token_id is not None and route.request_cost is None)
            or (
                route.credential_secret_ref == credential.secret_ref
                and route.request_cost is not None
                and route.catalog_endpoint is not None
                and route.catalog_observed_at is not None
                and cheaperinference_price_is_fresh(route.catalog_observed_at)
            )
        )
    )


async def _save_legacy_replay_price(
    session: AsyncSession,
    active: JobSubmission,
    gateway_intent: PlatformGatewayIntent | None,
) -> None:
    """Save the matching fresh price before replaying an unminted legacy job."""
    route = active.gateway_route
    if (
        route is not None
        and route.is_byok
        and route.token_id is None
        and route.request_cost is None
        and gateway_intent is not None
        and gateway_intent.request_cost is not None
    ):
        # The worker already owns this row while it checks and fails a launch.
        # Its conditional write orders the replay before or after that decision.
        current = await session.scalar(
            sa.update(JobSubmission)
            .where(
                JobSubmission.job_id == active.job_id,
                JobSubmission.status.in_((RunStatus.PENDING, RunStatus.RUNNING)),
                JobSubmission.cancel_requested_at.is_(None),
                JobSubmission.terminal_status.is_(None),
                sa.exists().where(
                    JobGatewayRoute.job_id == active.job_id,
                    JobGatewayRoute.token_id.is_(None),
                    JobGatewayRoute.released_at.is_(None),
                    JobGatewayRoute.request_cost.is_(None),
                ),
            )
            .values(status=JobSubmission.status)
            .returning(JobSubmission.job_id)
        )
        if current is None:
            raise JobSubmissionRefused("active job's gateway quote changed; resubmit")
        # Keep the full price that produced the matching estimate together.
        updated = await session.scalar(
            sa.update(JobGatewayRoute)
            .where(
                JobGatewayRoute.job_id == active.job_id,
                JobGatewayRoute.token_id.is_(None),
                JobGatewayRoute.released_at.is_(None),
                JobGatewayRoute.request_cost.is_(None),
                JobGatewayRoute.credential_secret_ref
                == gateway_intent.credential_secret_ref,
                JobGatewayRoute.input_cost_per_token.is_not_distinct_from(
                    route.input_cost_per_token
                ),
                JobGatewayRoute.output_cost_per_token.is_not_distinct_from(
                    route.output_cost_per_token
                ),
                JobGatewayRoute.cache_read_input_token_cost.is_not_distinct_from(
                    route.cache_read_input_token_cost
                ),
                JobGatewayRoute.cache_creation_input_token_cost.is_not_distinct_from(
                    route.cache_creation_input_token_cost
                ),
                JobGatewayRoute.catalog_endpoint.is_not_distinct_from(
                    route.catalog_endpoint
                ),
                JobGatewayRoute.catalog_observed_at.is_not_distinct_from(
                    route.catalog_observed_at
                ),
                sa.exists().where(
                    JobSubmission.job_id == active.job_id,
                    JobSubmission.status.in_((RunStatus.PENDING, RunStatus.RUNNING)),
                    JobSubmission.cancel_requested_at.is_(None),
                    JobSubmission.terminal_status.is_(None),
                ),
            )
            .values(
                input_cost_per_token=gateway_intent.input_cost_per_token,
                output_cost_per_token=gateway_intent.output_cost_per_token,
                cache_read_input_token_cost=gateway_intent.cache_read_input_token_cost,
                cache_creation_input_token_cost=(
                    gateway_intent.cache_creation_input_token_cost
                ),
                request_cost=gateway_intent.request_cost,
                catalog_endpoint=gateway_intent.catalog_endpoint,
                catalog_observed_at=gateway_intent.catalog_observed_at,
            )
            .returning(JobGatewayRoute.job_id)
        )
        if updated is None:
            raise JobSubmissionRefused("active job's gateway quote changed; resubmit")


async def _litellm_byok_intent(
    session: AsyncSession,
    lifecycle: GatewayRouteLifecycle,
    registry: HarnessRegistryView,
    catalogs: ModelCatalogService,
    *,
    job_id: UUID,
    submitted_by: str,
    credential_id: UUID,
    targets: Sequence[ModelTarget],
    agents: Sequence[str],
    models: Sequence[str] | None,
    self_hosted: Mapping[str, SelfHostedAliasFacts],
    judge_selector: str | None,
    judge_credential_id: UUID | None,
    admission: ModelAdmission | None = None,
    replay_route: JobGatewayRoute | None = None,
    agent_options: Mapping[str, Any] | None = None,
) -> PlatformGatewayIntent | None:
    """Freeze a user-funded route on the credential's own-key row (460): priced by
    its listing, else the row, else OpenRouter's price for the same model."""
    credential = await read_credential(
        session, credential_id=credential_id, user_id=submitted_by
    )
    row = credential_gateway_provider(credential)
    if row is None:
        return None
    name = provider_display_name(credential.provider)
    if (
        credential.kind not in GATEWAY_KINDS
        or credential_health(credential) not in RUNNABLE_HEALTH
    ):
        raise JobSubmissionRefused(f"{name} credential is not runnable")
    named = (
        [target.provider_model_id for target in targets]
        if targets
        else list(models or ())
    )
    canonical = {value for value in named}
    if len(canonical) != 1:
        raise JobSubmissionRefused(
            f"one {name} BYOK job must use one exact provider model"
        )
    selected_model = next(iter(canonical))
    named_model = own_key_model(row, selected_model)
    model_row = litellm_byok_provider_for_model(selected_model)
    if named_model is None and model_row is not None and model_row is not row:
        other = provider_display_name(model_row.credential_provider)
        raise JobSubmissionRefused(
            f"this {name} key cannot be combined with the {other} model "
            f"{selected_model}"
        )
    if named_model is None:
        raise JobSubmissionRefused(f"{name} model route is invalid")
    prefix = f"{row.harbor_model_prefix}/"
    model_id = named_model.removeprefix(prefix)
    upstream_model = upstream_name(row, model_id)
    harnesses = _gateway_harnesses(agents, targets, agent_options)
    canonical_model = f"{prefix}{model_id}"
    try:
        proof = registry.platform_litellm_plan(harnesses, canonical_model)
    except ValueError as exc:
        raise JobSubmissionRefused(str(exc)) from exc
    billed_judge = _billed_gateway_judge(judge_selector)
    if billed_judge is not None:
        # One key carries one funding source: never mix platform judge spend
        # into the user's own-key route (425 Codex).
        raise JobSubmissionRefused(
            f"a {billed_judge.id} judge is billed to the owner's key and cannot "
            f"share a run on your own {name} key; pick a target on the owner's "
            "keys or another judge"
        )
    judge_model, judge_model_quantization = _gateway_judge_intent(
        self_hosted,
        judge_selector=judge_selector,
        judge_credential_id=judge_credential_id,
    )
    # The job carries the real model; the login's gateway entry is named apart.
    alias = login_deployment_alias(credential.credential_id, upstream_model)
    if (
        replay_route is not None
        and _can_reuse_own_key_quote(
            replay_route,
            credential,
            gateway_id=lifecycle.gateway_id,
            model=canonical_model,
        )
        and replay_route.upstream_model == upstream_model
        and replay_route.deployment_alias == alias
        and replay_route.protocol == proof.protocol.value
    ):
        channel = proof.delivery()
        return PlatformGatewayIntent(
            lifecycle=lifecycle,
            plan=GatewayRoutePlan(
                gateway_model=replay_route.model,
                harbor_model=channel.harbor_model(replay_route.model),
                protocol=proof.protocol,
                channel=channel,
            ),
            judge_model=judge_model,
            judge_model_quantization=judge_model_quantization,
            judge_model_sampling=judge_sampling(self_hosted, judge_model),
            judge_model_context_length=self_hosted[judge_model].context_length
            if judge_model is not None and judge_model in self_hosted
            else None,
            credential_id=credential.credential_id,
            credential_secret_ref=credential.secret_ref,
            provider=credential.provider,
            upstream_model=replay_route.upstream_model,
            deployment_alias=replay_route.deployment_alias,
            model_context_length=replay_route.model_context_length,
            input_cost_per_token=replay_route.input_cost_per_token,
            output_cost_per_token=replay_route.output_cost_per_token,
            cache_read_input_token_cost=replay_route.cache_read_input_token_cost,
            cache_creation_input_token_cost=(
                replay_route.cache_creation_input_token_cost
            ),
            request_cost=replay_route.request_cost,
            catalog_endpoint=replay_route.catalog_endpoint,
            catalog_observed_at=replay_route.catalog_observed_at,
            model_supports_reasoning=replay_route.model_supports_reasoning,
            model_default_reasoning_effort=replay_route.model_default_reasoning_effort,
        )
    price = await admit_own_key_price(
        session, catalogs, row, credential, model_id=model_id, admission=admission
    )
    channel = proof.delivery()
    plan = GatewayRoutePlan(
        gateway_model=canonical_model,
        harbor_model=channel.harbor_model(canonical_model),
        protocol=proof.protocol,
        channel=channel,
    )
    return PlatformGatewayIntent(
        lifecycle=lifecycle,
        plan=plan,
        judge_model=judge_model,
        judge_model_quantization=judge_model_quantization,
        judge_model_sampling=judge_sampling(self_hosted, judge_model),
        judge_model_context_length=self_hosted[judge_model].context_length
        if judge_model is not None and judge_model in self_hosted
        else None,
        credential_id=credential.credential_id,
        credential_secret_ref=price.credential_secret_ref,
        provider=credential.provider,
        upstream_model=upstream_model,
        deployment_alias=alias,
        model_context_length=price.model.context_length,
        input_cost_per_token=price.input_cost_per_token,
        output_cost_per_token=price.output_cost_per_token,
        cache_read_input_token_cost=price.cache_read_input_token_cost,
        cache_creation_input_token_cost=price.cache_creation_input_token_cost,
        request_cost=own_key_request_cost(price.model.price),
        catalog_endpoint=price.catalog_endpoint,
        catalog_observed_at=price.catalog_observed_at,
        model_supports_reasoning=catalog_reasoning(price.model)[0],
        model_default_reasoning_effort=catalog_reasoning(price.model)[1],
    )


@dataclass(frozen=True, slots=True)
class OwnKeyPrice:
    """A listed model and its optional rates at admission."""

    credential_secret_ref: str
    input_cost_per_token: float | None
    output_cost_per_token: float | None
    cache_read_input_token_cost: float | None
    cache_creation_input_token_cost: float | None
    catalog_endpoint: str | None
    catalog_observed_at: datetime
    model: CatalogModel


async def admit_own_key_price(
    session: AsyncSession,
    catalogs: ModelCatalogService,
    row: ModelProvider,
    credential: UserCredential,
    *,
    model_id: str,
    admission: ModelAdmission | None = None,
) -> OwnKeyPrice:
    """Authorize the listed model independently of optional token rates."""
    name = provider_display_name(credential.provider)
    admitted_ref = credential.secret_ref
    ref = credential_ref(credential)
    catalog = await catalogs.own_key_catalog(
        row.id,
        credential=ref,
        freshness=FreshnessRequirement.ADMISSION_FRESH,
        listed=admission.own_key_listing(row.id, ref) if admission else None,
        read_public=partial(admission.own_key_public_catalog, session, catalogs)
        if admission is not None
        else None,
    )
    if admission is not None and catalog.freshness is CatalogFreshness.FRESH:
        admission.keep_own_key_listing(row.id, ref, catalog)
    await session.refresh(credential)
    if (
        credential_health(credential) not in RUNNABLE_HEALTH
        or credential.secret_ref != admitted_ref
    ):
        raise JobSubmissionRefused(
            f"{name} credential became unusable during admission"
        )
    if catalog.reason is not None and not catalog.models:
        # Report the listing error before checking the model's price.
        if catalog.reason is CatalogUnavailableReason.CREDENTIAL_UNUSABLE:
            # A rejected key is no unreadable list: a retry never keeps the old quote.
            raise ModelListUnread(f"{name} rejected this API key", catalog.reason)
        refusal = (
            OwnKeyCatalogRetryable
            if catalog.reason.retryable
            else OwnKeyCatalogUnreadable
        )
        raise refusal(
            f"{name} could not list models for this key ({catalog.reason})",
            catalog.reason,
        )
    match = next(
        (model for model in catalog.models if model.provider_model_id == model_id),
        None,
    )
    if (
        catalog.credential_id != credential.credential_id
        or match is None
        or not match.available
    ):
        raise JobSubmissionRefused(f"{name} model is unavailable for this credential")
    match = replace(match, price=current_price(match.price))
    rate = match.price
    cache_read = rate.input_cache_read_usd_per_token if rate else None
    cache_write = rate.input_cache_write_usd_per_token if rate else None
    return OwnKeyPrice(
        credential_secret_ref=admitted_ref,
        input_cost_per_token=float(rate.input_usd_per_token) if rate else None,
        output_cost_per_token=float(rate.output_usd_per_token) if rate else None,
        cache_read_input_token_cost=float(cache_read)
        if cache_read is not None
        else None,
        cache_creation_input_token_cost=float(cache_write)
        if cache_write is not None
        else None,
        catalog_endpoint=catalog.endpoint,
        catalog_observed_at=rate.observed_at
        if rate
        else catalog.observed_at or datetime.now(UTC),
        model=match,
    )


def _own_key_row_for(
    target: ModelTarget,
    key_provider: CredentialProvider | None = None,
    *,
    via_gateway: bool = False,
) -> ModelProvider | None:
    """The own-key row a target's model names, unless its harness takes that
    provider's key natively, where the native route keeps the key (2026-10-22)."""
    row = litellm_byok_provider_for_model(target.provider_model_id)
    key_row = litellm_byok_provider(key_provider) if key_provider else None
    listed_by_openrouter = (
        row is None or row.upstream is None or row.upstream.openrouter_namespace
    )
    if (
        via_gateway
        and key_row is not None
        and row is not key_row
        and listed_by_openrouter
        and own_key_model(key_row, target.provider_model_id) is not None
    ):
        # A gateway pick on an OpenRouter key names OpenRouter's bare id, for any
        # provider OpenRouter lists; CheaperInference's ids stay its own.
        row = key_row
    if row is None:
        return None
    if key_provider is not None and key_provider is not row.credential_provider:
        # A key never takes another provider's row: OpenRouter also lists
        # `openai/`, `anthropic/` and `deepseek/` ids under its own namespace.
        return None
    definitions = {item.name: item for item in native_agent_definitions()}
    if native_key_provider(definitions.get(target.harness)) is row.credential_provider:
        return None
    return row


def _byok_launch_row(
    targets: Sequence[ModelTarget],
    provider: CredentialProvider | None,
    *,
    via_gateway: bool,
) -> ModelProvider | None:
    """Select the own-key row whose credential and route a launch would use."""
    for target in targets:
        row = _own_key_row_for(target, provider, via_gateway=via_gateway)
        if row is not None:
            return row
    if provider is not None and provider in gateway_only_credential_providers():
        # A gateway-only key has no other use, so its own row judges the target.
        return litellm_byok_provider(provider)
    return None


def _own_key_gateway_model(
    targets: Sequence[ModelTarget],
    credential: UserCredential | None,
    registry: HarnessRegistryView,
    *,
    submitted_by: str,
    model_effort: str | None = None,
    agent_options: Mapping[str, Any] | None = None,
) -> str | None:
    """The gateway model exact targets that are installed CLIs on the submitter's
    OpenRouter key would route to (one model, one plan, options it names); else None."""
    row = litellm_byok_provider(CredentialProvider.OPENROUTER)
    if (
        row is None
        or not targets
        or credential is None
        or credential.user_id != submitted_by
        or credential.provider is not CredentialProvider.OPENROUTER
        or not all(direct_route_records_no_provider(t.harness) for t in targets)
    ):
        return None
    model_names = {own_key_model(row, target.provider_model_id) for target in targets}
    model = model_names.pop() if len(model_names) == 1 else None
    if model is None:
        return None
    try:
        registry.platform_litellm_plan(
            tuple(dict.fromkeys(target.harness for target in targets)), model
        )
    except ValueError:
        return None
    if model_effort is not None:
        return None
    try:
        carried = [
            {
                option.name
                for option in user_facing_launch_options(harness)
                if CredentialProvider.OPENROUTER.value in option.gateway_providers
            }
            for harness in {target.harness for target in targets}
        ]
    except (LaunchOptionRefused, ImportError, ValueError):
        return None
    option_names = set(agent_options or ())
    return model if all(option_names <= names for names in carried) else None


async def _gateway_lists_the_options(
    session: AsyncSession,
    catalogs: ModelCatalogService,
    harnesses: Collection[str],
    gateway_model: str,
    agent_options: Mapping[str, Any] | None,
    admission: ModelAdmission | None,
) -> bool:
    """Whether the gateway's fresh catalog offers the model every named launch option
    value, which direct never checked; a miss leaves the order on the direct route."""
    if not agent_options:
        return True
    for harness in harnesses:
        try:
            served = await gateway_option_models(
                catalogs, harness, gateway_model, session=session, admission=admission
            )
        except JobSubmissionRefused:
            return False
        efforts = catalog_choices_for(served)[CATALOG_EFFORTS]
        if any(spelled_scalar(v) not in efforts for v in agent_options.values()):
            return False
    return True


@dataclass(frozen=True, slots=True)
class DraftRunSubject:
    """Stored bytes and immutable identity for one authoring revision; `task_id`
    names the run-group member whose slot it runs in, None for a lone draft run."""

    task_id: UUID | None
    draft_id: UUID
    draft_revision_id: UUID
    archive_digest: str
    digest: str
    org: str
    state: ReviewState = ReviewState.DRAFT
    contributor_id: str | None = None
    forked_from_digest: str | None = None
    base_task_id: UUID | None = None


def _lineage_subject(subject: Task | DraftRunSubject) -> LineageSubject:
    """Extract contributor and fork-lineage fields for raw judge admission."""
    if isinstance(subject, DraftRunSubject):
        return LineageSubject(
            contributor_id=subject.contributor_id,
            state=ReviewState.DRAFT,
            visibility=TaskVisibility.PRIVATE,
            forked_from_digest=subject.forked_from_digest,
            base_task_id=subject.base_task_id,
        )
    return LineageSubject(
        contributor_id=getattr(subject, "contributor_id", None),
        state=getattr(subject, "state", None),
        visibility=getattr(subject, "visibility", None),
        forked_from_digest=getattr(subject, "forked_from_digest", None),
    )


async def subjects_admit_raw_judge(
    session: AsyncSession,
    subjects: Sequence[Task | DraftRunSubject],
    submitted_by: str | None,
) -> list[bool]:
    """Whether each subject in *subjects* qualifies for raw judge credentials."""
    return await raw_judge_credentials_admitted_for_subjects(
        session,
        [_lineage_subject(subject) for subject in subjects],
        submitted_by=submitted_by,
    )


async def _subject_admits_raw_judge(
    session: AsyncSession, subject: Task | DraftRunSubject, submitted_by: str | None
) -> bool:
    """Whether *subject* qualifies for raw non-proxied judge credentials."""
    if isinstance(subject, DraftRunSubject):
        return await raw_judge_credential_admitted_for_subject(
            session,
            submitted_by=submitted_by,
            contributor_id=subject.contributor_id,
            state=ReviewState.DRAFT,
            visibility=TaskVisibility.PRIVATE,
            forked_from_digest=subject.forked_from_digest,
            base_task_id=subject.base_task_id,
        )
    return await raw_judge_credential_admitted_for_subject(
        session,
        submitted_by=submitted_by,
        contributor_id=getattr(subject, "contributor_id", None),
        state=getattr(subject, "state", None),
        visibility=getattr(subject, "visibility", None),
        forked_from_digest=getattr(subject, "forked_from_digest", None),
    )


NO_STORED_ARCHIVE_REFUSAL = (
    "This task version has no stored archive, so it cannot be launched."
)


def _subject_label(subject: Task | DraftRunSubject) -> str | None:
    """Human-readable label for a task version or draft revision."""
    if isinstance(subject, Task):
        return f"Task: {subject.org}/{subject.name}, version {subject.version}."
    if (revision_id := getattr(subject, "draft_revision_id", None)) is not None:
        return f"Draft revision: {revision_id} of {getattr(subject, 'org', 'unknown')}."
    if (org := getattr(subject, "org", None)) and (
        name := getattr(subject, "name", None)
    ):
        return f"Task: {org}/{name}."
    return None


def _no_archive_refusal(subject: Task | DraftRunSubject) -> str:
    """The approved sentence, then the task version or draft revision it is about."""
    label = _subject_label(subject)
    return (
        f"{NO_STORED_ARCHIVE_REFUSAL} {label}" if label else NO_STORED_ARCHIVE_REFUSAL
    )


def require_launch_judge(
    subject: Task | DraftRunSubject,
    *,
    requires_judge: bool,
    env: Mapping[str, str] | None,
    judge_credential_id: UUID | None,
    graded_in_place: bool = False,
) -> None:
    """Refuse a judge-required launch when no judge selector or key is given."""
    if not missing_launch_judge_refusal(
        requires_judge=requires_judge,
        env=env,
        has_judge_credential=judge_credential_id is not None,
        graded_in_place=graded_in_place,
    ):
        return
    refusal = missing_launch_judge_refusal(
        requires_judge=requires_judge,
        env=env,
        has_judge_credential=judge_credential_id is not None,
        graded_in_place=graded_in_place,
        subject_label=_subject_label(subject),
    )
    assert refusal is not None
    raise JobSubmissionRefused(refusal)


def require_stored_archive(subject: Task | DraftRunSubject) -> None:
    """Refuse a subject with no stored bundle before any launch step starts.

    Harbor reads the bundle from the store, so a version with no `archive_digest`
    cannot run. Callers check this before resolve_sandbox can start an image publish.
    """
    if not subject.archive_digest:
        raise JobSubmissionRefused(_no_archive_refusal(subject))


async def _lock_current_draft_revision(
    session: AsyncSession,
    *,
    draft_id: UUID,
    revision_id: UUID,
    submitted_by: str,
) -> None:
    """Serialize enqueue with authoring edits and reject a stale revision."""
    draft = await session.scalar(
        sa.select(TaskDraft)
        .where(
            TaskDraft.draft_id == draft_id,
            TaskDraft.contributor_id == submitted_by,
        )
        .with_for_update()
    )
    if draft is None or draft.current_revision_id != revision_id:
        raise JobSubmissionRefused(
            "draft changed since it was read; reload before running"
        )


async def _lock_retry_scope_and_refuse_active(
    session: AsyncSession,
    *,
    submitted_by: str,
    task_id: UUID | None,
    draft_revision_id: UUID | None,
) -> None:
    subject_id = task_id or draft_revision_id
    if subject_id is None:
        raise JobSubmissionRefused("the original attempt has no run scope")
    await _lock_submission_scope(session, submitted_by=submitted_by, task_id=subject_id)
    active = (
        await active_task_job(session, submitted_by=submitted_by, task_id=task_id)
        if task_id is not None
        else await active_draft_job(
            session,
            submitted_by=submitted_by,
            revision_id=cast(UUID, draft_revision_id),
        )
    )
    if active is not None:
        raise JobSubmissionRefused(
            f"active job {active.job_id} already exists for this task"
        )


def _copy_job_env(rows: Sequence[JobEnv]) -> list[JobEnv]:
    return _copy_env({row.name: row.value for row in rows})


def _copy_env(env: Mapping[str, str]) -> list[JobEnv]:
    try:
        return build_job_env(env)
    except JobEnvRefused as exc:
        raise JobSubmissionRefused(str(exc)) from exc


async def _readmit_self_hosted_route(
    session: AsyncSession,
    source: JobGatewayRoute,
    *,
    user_id: str,
    agent_only: bool = False,
) -> None:
    """A frozen self-hosted alias is retried only while it is still served
    by the submitter's live endpoint and, as a judge, still certified."""
    reason = await self_hosted_route_refusal(
        session,
        user_id=user_id,
        model=source.entry_model,
        judge_model=None if agent_only else source.judge_model,
        model_quantization=source.model_quantization,
        judge_model_quantization=source.judge_model_quantization,
        model_sampling=source.model_sampling,
        judge_model_sampling=source.judge_model_sampling,
        model_context_length=source.model_context_length,
        judge_model_context_length=source.judge_model_context_length,
        model_load_settings=source.model_load_settings,
        protocol=source.protocol,
        require_snapshot_match=True,
        hold_sampling=True,
    )
    if reason is not None:
        raise JobSubmissionRefused(reason)


def _byok_retry_refusal(source: JobGatewayRoute) -> str:
    name = provider_display_name(source.provider) if source.provider else "BYOK"
    return f"{name} BYOK retries require a fresh model admission; submit a new run"


async def own_key_retry_prices(
    session: AsyncSession,
    source: JobGatewayRoute,
    catalogs: ModelCatalogService | None,
    *,
    user_id: str,
    admission: ModelAdmission | None = None,
) -> dict[str, Any]:
    """An own-key replacement's quote: the source's while fresh on the same key, else
    the key's price now, or the source's when the list is unreadable or has no rates."""
    assert source.credential_id is not None  # `is_byok` means a credential is named
    credential = await read_credential(
        session, credential_id=source.credential_id, user_id=user_id
    )
    row = credential_gateway_provider(credential)
    name = provider_display_name(credential.provider)
    if row is None or credential.kind not in GATEWAY_KINDS:
        raise JobSubmissionRefused(_byok_retry_refusal(source))
    if credential_health(credential) not in RUNNABLE_HEALTH:
        raise JobSubmissionRefused(f"{name} credential is not runnable")
    if (
        credential.provider is source.provider
        and credential.secret_ref == source.credential_secret_ref
        and source.catalog_observed_at is not None
        and cheaperinference_price_is_fresh(source.catalog_observed_at)
    ):
        return own_key_route_prices(source)
    # Review (2026-12-19: listing under the retry's locks; an old quote reprices the
    # shared entry) does not hold: a batch lists each key once, success or failure,
    # under the client timeout, and only past a day; any two launches on one key and
    # model rewrite that entry's price the same way.
    unreadable = admission is not None and admission.own_key_unreadable(
        credential.credential_id
    )
    try:
        price = (
            await admit_own_key_price(
                session,
                catalogs,
                row,
                credential,
                model_id=source.model.removeprefix(f"{row.harbor_model_prefix}/"),
                admission=admission,
            )
            if catalogs is not None and not unreadable
            else None
        )
    except OwnKeyCatalogUnreadable:
        if admission is not None:
            admission.keep_own_key_unreadable(credential.credential_id)
        price = None
    if price is None or (
        price.input_cost_per_token is None and source.input_cost_per_token is not None
    ):
        # Keep the source's rates: an unreadable or unpriced list never blocks a retry.
        return {
            **own_key_route_prices(source),
            "credential_secret_ref": credential.secret_ref,
        }
    return own_key_route_prices(
        price, request_cost=own_key_request_cost(price.model.price)
    )


def own_key_route_prices(
    quote: JobGatewayRoute | OwnKeyPrice, *, request_cost: float | None = None
) -> dict[str, Any]:
    """An own-key route's quote columns, read from a stored route or a fresh price."""
    return {
        "credential_secret_ref": quote.credential_secret_ref,
        "input_cost_per_token": quote.input_cost_per_token,
        "output_cost_per_token": quote.output_cost_per_token,
        "cache_read_input_token_cost": quote.cache_read_input_token_cost,
        "cache_creation_input_token_cost": quote.cache_creation_input_token_cost,
        "request_cost": quote.request_cost
        if isinstance(quote, JobGatewayRoute)
        else request_cost,
        "catalog_endpoint": quote.catalog_endpoint,
        "catalog_observed_at": quote.catalog_observed_at,
    }


async def _retry_gateway_route(
    session: AsyncSession,
    source: JobGatewayRoute | None,
    lifecycle: GatewayRouteLifecycle | None,
    replacement_job_id: UUID,
    *,
    user_id: str,
    credential_override: bool,
    may_spend_owner_keys: bool,
    agent_only: bool = False,
    catalogs: ModelCatalogService | None = None,
    admission: ModelAdmission | None = None,
) -> JobGatewayRoute | None:
    """A replacement keeps the source's gateway route under its own key; an own-key
    route keeps its quote while fresh, else takes the key's price now."""
    if source is None:
        return None
    if not may_spend_owner_keys and spends_owner_keys(
        source.is_byok,
        source.entry_model,
        None if agent_only else source.judge_model,
    ):
        raise JobSubmissionRefused(OWNER_KEYS_SPEND_REFUSAL)
    if credential_override:
        raise JobSubmissionRefused(
            "a gateway run keeps its original funding route and credential"
        )
    if lifecycle is None or lifecycle.gateway_id != source.gateway_id:
        raise JobSubmissionRefused("the retry's platform gateway route is unavailable")
    prices = (
        await own_key_retry_prices(
            session, source, catalogs, user_id=user_id, admission=admission
        )
        if source.is_byok
        else own_key_route_prices(source)
    )
    await _readmit_self_hosted_route(
        session, source, user_id=user_id, agent_only=agent_only
    )
    return JobGatewayRoute(
        gateway_id=source.gateway_id,
        key_alias=f"ge-job-{replacement_job_id}",
        model=source.model,
        judge_model=None if agent_only else source.judge_model,
        model_quantization=source.model_quantization,
        judge_model_quantization=source.judge_model_quantization,
        model_context_length=source.model_context_length,
        judge_model_context_length=source.judge_model_context_length,
        compaction=source.compaction,
        model_supports_reasoning=source.model_supports_reasoning,
        model_default_reasoning_effort=source.model_default_reasoning_effort,
        model_sampling=source.model_sampling,
        judge_model_sampling=source.judge_model_sampling,
        model_load_settings=source.model_load_settings,
        model_parallel_slots=source.model_parallel_slots,
        protocol=source.protocol,
        token_id=None,
        secret_ref=lifecycle.secret_ref(replacement_job_id),
        judge_secret_ref=judge_key_secret_ref(
            lifecycle,
            replacement_job_id,
            source.model,
            None if agent_only else source.judge_model,
        ),
        funding_route=source.funding_route,
        credential_id=source.credential_id,
        provider=source.provider,
        upstream_model=source.upstream_model,
        # The same login's entry serves the replacement; no entry is made per job.
        deployment_alias=source.deployment_alias,
        **prices,
    )


async def _regrade_judge_route(
    session: AsyncSession,
    source: JobGatewayRoute | None,
    lifecycle: GatewayRouteLifecycle | None,
    replacement_job_id: UUID,
    *,
    user_id: str,
    judge_selector: str | None,
    may_spend_owner_keys: bool,
) -> JobGatewayRoute | None:
    """445: a regrade that switches judge gets a route serving only that judge
    (its own key, its own allowlist); a credentialed judge needs no route."""
    provider = _judge_rides_platform_gateway(judge_selector)
    if provider is None:
        return None
    if not may_spend_owner_keys and _billed_gateway_judge(judge_selector) is not None:
        raise JobSubmissionRefused(OWNER_KEYS_SPEND_REFUSAL)
    if lifecycle is None:
        raise JobSubmissionRefused(
            f"a {provider.id} judge requires the platform gateway route"
        )
    if source is not None and source.is_byok:
        raise JobSubmissionRefused(_byok_retry_refusal(source))
    assert judge_selector is not None
    outer = provider.judge_route_wrapper or provider.harbor_model_prefix
    alias = judge_selector.removeprefix(f"{outer}/")
    facts = await owned_alias_facts(
        session, user_id=user_id, aliases=[alias], hold_sampling=True
    )
    judge_model, quantization = _gateway_judge_intent(
        facts, judge_selector=judge_selector, judge_credential_id=None
    )
    assert judge_model is not None
    # Only a self-hosted judge has a model row; a hosted one froze no load.
    judge_facts = facts.get(judge_model)
    return JobGatewayRoute(
        gateway_id=lifecycle.gateway_id,
        key_alias=f"ge-job-{replacement_job_id}",
        # The agent never runs in a regrade, so the judge is the key's only model.
        model=judge_model,
        judge_model=judge_model,
        model_quantization=quantization,
        judge_model_quantization=quantization,
        model_context_length=facts[judge_model].context_length
        if judge_model is not None and judge_model in facts
        else None,
        judge_model_context_length=facts[judge_model].context_length
        if judge_model is not None and judge_model in facts
        else None,
        # `model` is the judge here; both snapshots describe its current settings.
        model_sampling=judge_sampling(facts, judge_model),
        judge_model_sampling=judge_sampling(facts, judge_model),
        model_load_settings=judge_facts.load_settings if judge_facts else None,
        model_parallel_slots=judge_facts.parallel_slots if judge_facts else None,
        protocol=GatewayProtocol.OPENAI_COMPATIBLE.value,
        token_id=None,
        secret_ref=lifecycle.secret_ref(replacement_job_id),
        funding_route="platform",
    )


async def _regrade_source_judge_route(
    session: AsyncSession,
    source: JobGatewayRoute | None,
    lifecycle: GatewayRouteLifecycle | None,
    replacement_job_id: UUID,
    *,
    user_id: str,
    judge_credential: bool = False,
    may_spend_owner_keys: bool,
) -> JobGatewayRoute | None:
    """A regrade keeping its judge carries only that judge's frozen route; the
    agent never runs, so its self-hosted model is neither re-admitted nor loaded."""
    if source is None:
        return None
    if source.judge_model is None:
        if judge_credential or is_self_hosted_alias(source.entry_model):
            # A judge credential replaces the verifier's gateway env, and only a
            # gateway judge (judge_model set) grades through a self-hosted alias.
            return None
        # A hosted route's env reaches the verifier too, so its judge may need it.
        if source.is_byok:
            # The user's key funds the agent, which a regrade never runs.
            raise JobSubmissionRefused(_byok_retry_refusal(source))
        return await _retry_gateway_route(
            session,
            source,
            lifecycle,
            replacement_job_id,
            user_id=user_id,
            credential_override=False,
            may_spend_owner_keys=may_spend_owner_keys,
        )
    judge = source.judge_model
    if not may_spend_owner_keys and spends_owner_keys(source.is_byok, judge, judge):
        raise JobSubmissionRefused(OWNER_KEYS_SPEND_REFUSAL)
    if lifecycle is None:
        raise JobSubmissionRefused("the retry's platform gateway route is unavailable")
    # As `_regrade_judge_route` (445) does, a BYOK source is not rebuilt as a
    # platform judge-only route; the user-funded facts belong to the agent.
    if source.is_byok:
        raise JobSubmissionRefused(_byok_retry_refusal(source))
    # A route freezes no judge load settings, so they come live, as in 445's rebuild.
    judge_facts = (
        await owned_alias_facts(
            session, user_id=user_id, aliases=[judge], hold_sampling=True
        )
    ).get(judge)
    load_settings = judge_facts.load_settings if judge_facts else None
    reason = await self_hosted_route_refusal(
        session,
        user_id=user_id,
        model=judge,
        judge_model=judge,
        model_load_settings=load_settings,
        model_quantization=source.judge_model_quantization,
        judge_model_quantization=source.judge_model_quantization,
        model_sampling=source.judge_model_sampling,
        judge_model_sampling=source.judge_model_sampling,
        model_context_length=source.judge_model_context_length,
        judge_model_context_length=source.judge_model_context_length,
        require_snapshot_match=True,
        hold_sampling=True,
    )
    if reason is not None:
        raise JobSubmissionRefused(reason)
    return JobGatewayRoute(
        # A fresh judge-only key needs only the gateway this deployment runs now.
        gateway_id=lifecycle.gateway_id,
        key_alias=f"ge-job-{replacement_job_id}",
        # As in a switched-judge regrade, the judge is the key's only model.
        model=judge,
        judge_model=judge,
        model_quantization=source.judge_model_quantization,
        judge_model_quantization=source.judge_model_quantization,
        model_context_length=source.judge_model_context_length,
        judge_model_context_length=source.judge_model_context_length,
        model_sampling=source.judge_model_sampling,
        judge_model_sampling=source.judge_model_sampling,
        model_load_settings=load_settings,
        model_parallel_slots=judge_facts.parallel_slots if judge_facts else None,
        protocol=GatewayProtocol.OPENAI_COMPATIBLE.value,
        token_id=None,
        secret_ref=lifecycle.secret_ref(replacement_job_id),
        funding_route=source.funding_route,
    )


async def start_sh_retry_refusal(
    session: AsyncSession,
    source: JobSubmission,
    subject: Task | TaskDraft | None,
    principal: Principal,
) -> str | None:
    """Check submitter, subject lineage and lane for a package agent retry."""
    from ge_api.services.run_group_lanes import start_sh_lane_refusal

    if source.submitted_by != principal.user_id:
        return "only the package run's original submitter may retry its agents"
    if subject is None:
        return "the original package task version is unavailable"
    return start_sh_lane_refusal(
        source.environment
    ) or await start_sh_refusal_for_subject(session, subject, principal.user_id)


async def retry_agent_job(
    session: AsyncSession,
    source_job_id: UUID,
    *,
    meter: CostMeter,
    principal: Principal,
    model_gateway: ModelGateway | None = None,
    model_catalogs: Sequence[CredentialModelCatalog] = (),
    catalogs: ModelCatalogService | None = None,
    estimated_tokens_per_trial: int = DEFAULT_JOB_ESTIMATED_TOKENS_PER_TRIAL,
    credential_id: UUID | None = None,
    judge_credential_id: UUID | None = None,
    gateway_route_lifecycle: GatewayRouteLifecycle | None = None,
    may_spend_owner_keys: bool,
    lane_refusal: Callable[[str], str | None] = lambda lane: None,
    model_admission: ModelAdmission | None = None,
) -> JobSubmission:
    """Create or replay one immutable replacement for a failed agent attempt."""
    grouped = await session.get(RunGroupJob, source_job_id) is not None or bool(
        await session.scalar(
            sa.select(
                sa.exists().where(
                    RunGroupAttemptExecution.job_id == source_job_id,
                    RunGroupAttemptExecution.attempt_number > 0,
                )
            )
        )
    )
    read = (
        sa.select(JobSubmission)
        .where(JobSubmission.job_id == source_job_id)
        .execution_options(populate_existing=True)
    )
    # Lock order: the group retry locks the group, then this job, like the group route.
    source = await session.scalar(
        read if grouped else read.with_for_update(key_share=True)
    )
    submitted_by = principal.user_id
    if (
        source is None
        or source.submitted_by != submitted_by
        or source.purged_at is not None
    ):
        raise JobSubmissionRefused(f"no job {source_job_id}")
    if grouped:
        # Lazy: that module imports this one. A group job reruns through its slots.
        from ge_api.services.run_group_retries import retry_run_group_job

        if credential_id is not None or judge_credential_id is not None:
            raise JobSubmissionRefused(
                "a run-group job reruns on the run's own credentials"
            )
        return await retry_run_group_job(
            session,
            source,
            meter=meter,
            principal=principal,
            gateway_route_lifecycle=gateway_route_lifecycle,
            may_spend_owner_keys=may_spend_owner_keys,
            lane_refusal=lane_refusal,
            catalogs=catalogs,
        )
    replacement = await session.scalar(
        sa.select(JobSubmission).where(JobSubmission.retry_of_job_id == source_job_id)
    )
    if replacement is not None:
        return replacement
    if not (
        source.kind == HARBOR_RUN_KIND
        and source.status is RunStatus.FAILED
        and source.failure_stage == "agent"
        and source.failure_retryable is True
        # A grading-only job has no agent run to clone; its trial page regrades it.
        and source.retry_of_trial_id is None
    ):
        raise JobSubmissionRefused("this attempt has no retryable agent failure")
    if refusal := lane_refusal(source.environment):
        raise JobSubmissionRefused(refusal)
    draft_run = await session.get(DraftRevisionRun, source.job_id)
    task: Task | None = None
    draft: TaskDraft | None = None
    if source.task_id is not None:
        task = await session.scalar(
            sa.select(Task).where(
                Task.task_id == source.task_id, runnable_to(principal)
            )
        )
        if task is None:
            raise JobSubmissionRefused(no_task_refusal(source.task_id))
    elif draft_run is not None:
        revision = await session.get(DraftRevision, draft_run.revision_id)
        draft = (
            await session.get(TaskDraft, revision.draft_id)
            if revision is not None
            else None
        )
        if (
            draft is None
            or draft.contributor_id != submitted_by
            or draft.current_revision_id != draft_run.revision_id
        ):
            raise JobSubmissionRefused(f"no job {source_job_id}")
    else:
        raise JobSubmissionRefused("the original attempt has no run scope")
    if START_SH_KEY in source.harbor_job_config:
        subject: Task | TaskDraft | None = draft if draft is not None else task
        if refusal := await start_sh_retry_refusal(session, source, subject, principal):
            raise JobSubmissionRefused(refusal)

    agents, models = config_agents(source.harbor_job_config)
    if not agents:
        raise JobSubmissionRefused(
            "the original attempt has no frozen agent configuration"
        )

    bindings: list[JobCredential] = []
    # Review finding shown invalid: a retry re-checks the source's judge binding on
    # purpose; a run-only judge beside a named selector always failed grading, so
    # refusing here spares the agent spend. The source's env decides the selector.
    task_default_judge = names_no_judge_selector(
        {row.name: row.value for row in source.env}
    )
    source_bindings = {
        binding.role: binding.credential_id for binding in source.credentials
    }
    selected_ids = {
        CredentialRole.AGENT: credential_id
        or source_bindings.get(CredentialRole.AGENT),
        CredentialRole.JUDGE: judge_credential_id
        or source_bindings.get(CredentialRole.JUDGE),
    }
    if source.gateway_route is not None:
        # No agent credential (the route is rebuilt below under the
        # replacement's key); a credential-backed judge is re-selected.
        selected_credentials = {}
        judge_id = selected_ids[CredentialRole.JUDGE]
        if judge_id is not None:
            try:
                selected_credentials.update(
                    await select_credentials_for_job(
                        session,
                        user_id=submitted_by,
                        agents=(),
                        judge_credential_id=judge_id,
                        task_default_judge=task_default_judge,
                    )
                )
            except CredentialUnusable as exc:
                raise JobSubmissionRefused(str(exc)) from exc
    elif source.model_route is None:
        try:
            selected_credentials = await select_credentials_for_job(
                session,
                user_id=submitted_by,
                agents=agents,
                agent_credential_id=selected_ids[CredentialRole.AGENT],
                judge_credential_id=selected_ids[CredentialRole.JUDGE],
                task_default_judge=task_default_judge,
            )
        except (CredentialSelectionAmbiguous, CredentialUnusable) as exc:
            raise JobSubmissionRefused(str(exc)) from exc
        await validate_models_for_selected_credential(
            session,
            models=models,
            selected=selected_credentials,
            catalogs=model_catalogs,
            service=catalogs,
            agents=agents,
            harness_versions=_frozen_harness_versions(source.harbor_job_config),
            admission=model_admission,
        )
    else:
        selected_credentials = {}
        agent_id = selected_ids[CredentialRole.AGENT]
        if agent_id is None:
            raise JobSubmissionRefused("the original attempt has no agent credential")
        agent = await read_credential(
            session, credential_id=agent_id, user_id=submitted_by
        )
        if agent.provider is not CredentialProvider.OPENROUTER:
            raise JobSubmissionRefused(
                "fresh agent credential provider does not match the "
                "persisted model route"
            )
        if agent.kind is not CredentialKind.API_KEY:
            raise JobSubmissionRefused(
                "persisted model route requires an API-key agent credential"
            )
        if credential_health(agent) not in RUNNABLE_HEALTH:
            raise JobSubmissionRefused(
                "agent credential is not runnable; select a fresh credential"
            )
        selected_credentials[CredentialRole.AGENT] = agent
        judge_id = selected_ids[CredentialRole.JUDGE]
        if judge_id is not None:
            try:
                selected_credentials.update(
                    await select_credentials_for_job(
                        session,
                        user_id=submitted_by,
                        agents=(),
                        judge_credential_id=judge_id,
                        task_default_judge=task_default_judge,
                    )
                )
            except CredentialUnusable as exc:
                raise JobSubmissionRefused(str(exc)) from exc
    if (judge_cred := selected_credentials.get(CredentialRole.JUDGE)) is not None:
        source_judge_selector = next(
            (row.value for row in source.env if row.name == "REWARDKIT_JUDGE"), None
        )
        if is_raw_judge_credential(judge_cred, source_judge_selector):
            admitted = (
                await _subject_admits_raw_judge(session, task, submitted_by)
                if task is not None
                else await raw_judge_credential_admitted_for_subject(
                    session,
                    submitted_by=submitted_by,
                    contributor_id=draft.contributor_id if draft is not None else None,
                    state=ReviewState.DRAFT,
                    visibility=TaskVisibility.PRIVATE,
                    forked_from_digest=draft.forked_from_digest
                    if draft is not None
                    else None,
                    base_task_id=draft.base_task_id if draft is not None else None,
                )
            )
            if refusal := raw_judge_credential_refusal(
                judge_cred, source_judge_selector, admitted=admitted
            ):
                raise JobSubmissionRefused(refusal)
    for binding in source.credentials:
        selected = selected_credentials.get(binding.role)
        if selected is None:
            raise JobSubmissionRefused(
                f"the original attempt has no runnable {binding.role.value} credential"
            )
        bindings.append(
            JobCredential(role=binding.role, credential_id=selected.credential_id)
        )
    if credential_id is not None and not any(
        row.role is CredentialRole.AGENT for row in source.credentials
    ):
        raise JobSubmissionRefused("the original attempt has no agent credential")
    if judge_credential_id is not None and not any(
        row.role is CredentialRole.JUDGE for row in source.credentials
    ):
        raise JobSubmissionRefused("the original attempt has no judge credential")

    if runs_team(source.harbor_job_config):
        # Lazy: that module imports this one.
        from ge_api.services.team_submission import (
            require_retry_seats,
            require_team_judge,
        )

        await require_retry_seats(
            session,
            source.job_id,
            user_id=submitted_by,
            may_spend_owner_keys=may_spend_owner_keys,
            catalogs=catalogs,
        )
        await require_team_judge(
            session,
            catalogs,
            {row.name: row.value for row in source.env},
            selected_credentials.get(CredentialRole.JUDGE),
        )

    prepared_route: ModelRoute | None = None
    route_admission: tuple[UserCredential, str] | None = None
    if source.model_route is not None:
        route = source.model_route
        selected_agent = selected_credentials.get(CredentialRole.AGENT)
        if selected_agent is None:
            raise JobSubmissionRefused("the original attempt has no agent credential")
        if model_gateway is None:
            raise JobSubmissionRefused("persisted model route cannot be re-admitted")
        try:
            selection = ModelSelection(
                targets=tuple(
                    ModelTarget(target.harness_name, target.provider_model_id)
                    for target in route.targets
                ),
                attempts=int(source.harbor_job_config.get("n_attempts") or 1),
                token_bound=estimated_tokens_per_trial,
            )
            admitted_ref = selected_agent.secret_ref
            ceiling = await meter.ceiling_for(submitted_by)
            spent_usd = await meter.total_spend(user_id=submitted_by)
            prepared_route = await model_gateway.prepare_run(
                selection,
                ModelCredentialRef(
                    credential_id=selected_agent.credential_id,
                    owner_id=selected_agent.user_id,
                    provider=selected_agent.provider,
                    kind=selected_agent.kind,
                    secret_ref=selected_agent.secret_ref,
                    health=credential_health(selected_agent),
                    source=credential_source_for(selected_agent.kind),
                ),
                ceiling,
                spent_usd=spent_usd,
            )
        except ValueError as exc:
            raise JobSubmissionRefused(str(exc)) from exc
        expected_targets = tuple(
            (target.harness_name, target.provider_model_id) for target in route.targets
        )
        actual_targets = tuple(
            (target.harness, target.provider_model_id)
            for target in prepared_route.targets
        )
        if actual_targets != expected_targets:
            await _abandon_prepared_route(model_gateway, prepared_route)
            raise JobSubmissionRefused(
                "model gateway changed the frozen retry target selection"
            )
        await session.refresh(selected_agent)
        if (
            credential_health(selected_agent) not in RUNNABLE_HEALTH
            or selected_agent.secret_ref != admitted_ref
        ):
            await _abandon_prepared_route(model_gateway, prepared_route)
            raise JobSubmissionRefused(
                "agent credential became unusable during route preparation"
            )
        if datetime.now(UTC) >= prepared_route.fresh_until:
            await _abandon_prepared_route(model_gateway, prepared_route)
            raise JobSubmissionRefused("model catalog changed during route preparation")
        route_admission = (selected_agent, admitted_ref)

    try:
        await _lock_retry_scope_and_refuse_active(
            session,
            submitted_by=submitted_by,
            task_id=source.task_id,
            draft_revision_id=(draft_run.revision_id if draft_run else None),
        )
        # Only a priced model route holds admission; a native retry resolves its key
        # at launch by design, like a native submission.
        if route_admission is not None:
            await _hold_route_admission(session, *route_admission)
        if runs_team(source.harbor_job_config):
            from ge_api.services.team_submission import hold_retry_seat_keys

            await hold_retry_seat_keys(
                session, source.job_id, refusal=JobSubmissionRefused
            )
        if draft_run is not None:
            assert revision is not None and draft is not None
            await _lock_current_draft_revision(
                session,
                draft_id=revision.draft_id,
                revision_id=draft_run.revision_id,
                submitted_by=submitted_by,
            )
        organization_id = await retry_organization(session, source, submitted_by)
        organization_id = await admit_launch(
            session, user_id=submitted_by, organization_id=organization_id
        )
    except BaseException:
        await _abandon_prepared_route(model_gateway, prepared_route)
        raise
    if prepared_route is None:
        await enforce_ceiling(
            meter, user_id=submitted_by, estimated_usd=source.estimated_usd or 0.0
        )
    route_row = _model_route_row(prepared_route) if prepared_route is not None else None
    replacement_job_id = uuid4()
    gateway_route = await _retry_gateway_route(
        session,
        source.gateway_route,
        gateway_route_lifecycle,
        replacement_job_id,
        user_id=submitted_by,
        credential_override=credential_id is not None,
        may_spend_owner_keys=may_spend_owner_keys,
        catalogs=catalogs,
        admission=model_admission,
    )

    images, hold = await replacement_images(session, source)

    replacement = JobSubmission(
        job_id=replacement_job_id,
        gateway_route=gateway_route,
        kind=source.kind,
        submitted_by=source.submitted_by,
        organization_id=organization_id,
        task_id=source.task_id,
        deployment=source.deployment,
        retry_of_job_id=source.job_id,
        status=RunStatus.PENDING,
        environment=source.environment,
        sandbox_project_id=source.sandbox_project_id,
        sandbox_region=source.sandbox_region,
        sandbox_machine_type=source.sandbox_machine_type,
        sandbox_provisioning_model=source.sandbox_provisioning_model,
        sandbox_vcpus=source.sandbox_vcpus,
        sandbox_memory_mib=source.sandbox_memory_mib,
        sandbox_disk_gib=source.sandbox_disk_gib,
        sandbox_gpus=JobSandboxGpu.copies(source.sandbox_gpus),
        sandbox_graded_in_place=source.sandbox_graded_in_place,
        harbor_job_config=strip_lane_reservation(deepcopy(source.harbor_job_config)),
        estimated_usd=(
            float(prepared_route.total_estimated_usd)
            if prepared_route is not None
            else source.estimated_usd
        ),
        judge_estimated_usd=source.judge_estimated_usd,
        max_attempts=source.max_attempts,
        # A platform proxy key is plaintext execution material. The retry
        # re-resolves durable credential ids and never replays this legacy field.
        credentials=bindings,
        # An own-key judge whose gateway was switched off since is refused at launch
        # by `freeze_judge_route` with its reason; production keeps it on.
        env=_copy_job_env(source.env),
        model_route=route_row,
        sandbox_images=images,
        **replacement_hold(images, hold),
    )
    session.add(replacement)
    try:
        await session.flush()
    except BaseException:
        await session.rollback()
        await _abandon_prepared_route(model_gateway, prepared_route)
        raise
    if runs_team(source.harbor_job_config):
        from ge_api.services.team_submission import clone_team

        await clone_team(
            session,
            source.job_id,
            replacement.job_id,
            lifecycle=gateway_route_lifecycle,
            catalogs=catalogs,
            admission=model_admission,
            refusal=JobSubmissionRefused,
        )
    elif (source.harbor_job_config.get(START_SH_KEY) or {}).get("gateway_seats"):
        from ge_api.services.team_submission import freeze_launcher_seats

        await freeze_launcher_seats(
            session,
            replacement,
            lifecycle=gateway_route_lifecycle,
            catalogs=catalogs,
            admission=model_admission,
            own_keys=get_settings().cheaperinference_byok_enabled,
            retry=True,
        )
    if draft_run is not None:
        try:
            session.add(
                DraftRevisionRun(
                    job_id=replacement.job_id,
                    revision_id=draft_run.revision_id,
                    digest=draft_run.digest,
                )
            )
            await session.flush()
        except BaseException:
            await session.rollback()
            await _abandon_prepared_route(model_gateway, prepared_route)
            raise
    return replacement


async def campaign_regrade_refusal(
    session: AsyncSession,
    agent_job_id: UUID,
    judge: Mapping[str, str],
    lane: str | None,
) -> str | None:
    """Why a counted regrade of *agent_job_id* under *judge* on *lane* cannot run while
    its campaign can still publish: another lane, or a judge it did not lock."""
    setup = await session.scalar(
        sa.select(Campaign.setup)
        .join(CampaignTask, CampaignTask.campaign_id == Campaign.campaign_id)
        .join(
            RunGroupAttemptExecution,
            sa.and_(
                RunGroupAttemptExecution.group_id == CampaignTask.group_id,
                RunGroupAttemptExecution.task_id == CampaignTask.task_id,
            ),
        )
        .where(
            RunGroupAttemptExecution.job_id == agent_job_id,
            # Review finding shown invalid: an ended campaign never publishes, so it has
            # no result to hold, and a lock there would never lift: the ended first
            # proof's trials could not take a named judge, their one way to a record.
            Campaign.status.in_(("open", "complete")),
            # Review finding shown invalid: once published, its trials are ordinary
            # public trials, whose counted regrades take any judge; holding the judge
            # past publish would add a refusal no other public trial has.
            Campaign.published_at.is_(None),
        )
    )
    if setup is None:
        return None
    if lane != setup["lane"]:
        return CAMPAIGN_REGRADE_LOCKED
    if (unusable := campaign_judge_refusal(judge)) is not None:
        return unusable
    # Review finding shown invalid: no live campaign holds a pledged tile graded off
    # its setup's judge (production, 2026-11-12), and a join can no longer make one.
    if not same_judge_selectors(judge, setup["judge"]):
        return CAMPAIGN_REGRADE_JUDGE_LOCKED
    return None


async def retry_grading_job(
    session: AsyncSession,
    source_trial_id: UUID,
    *,
    meter: CostMeter,
    principal: Principal,
    storage: ObjectStorage,
    judge_credential_id: UUID | None = None,
    env: Mapping[str, str] | None = None,
    task_id: UUID | None = None,
    environment: str | None = None,
    admit_version: AdmitTaskVersion | None = None,
    gateway_route_lifecycle: GatewayRouteLifecycle | None = None,
    estimated_tokens_per_trial: int = DEFAULT_JOB_ESTIMATED_TOKENS_PER_TRIAL,
    blended_usd_per_million_tokens: float = (
        DEFAULT_JOB_BLENDED_USD_PER_MILLION_TOKENS
    ),
    may_spend_owner_keys: bool,
    lane_refusal: Callable[[str], str | None] = lambda lane: None,
    purpose: str = REPLACE_GRADING,
    walked_root: Trial | None = None,
    organization_cache: OrganizationCache | None = None,
    # True when a fan-out already ran the prepaid gate once for every grading.
    balance_checked: bool = False,
    # From a fan-out that gated first: the organization read for each one it named.
    checked_organizations: Mapping[UUID | None, UUID | None] | None = None,
    pending_publishes: dict[UUID, ImagePublishPlan] | None = None,
) -> JobSubmission:
    """Queue one native Harbor regrade against retained agent evidence. *env* may
    pick another reviewed judge, *task_id* pin a version, *environment* pick a lane;
    an `additional` *purpose* grades beside the counted grade and never replaces it."""
    if purpose not in GRADING_PURPOSES:
        raise JobSubmissionRefused(f"unknown grading purpose {purpose}")
    # Another version or lane, or a start.sh run, is admitted like a fresh run, through
    # *admit_version* (the route's `resolve_sandbox`); without it, no such regrade.
    trial = await session.get(Trial, source_trial_id, populate_existing=True)
    if trial is None or not await may_grade(session, trial, principal, purpose):
        raise JobSubmissionRefused(f"no trial {source_trial_id}")
    # The grading is the caller's: their meter, their credential, their job.
    submitted_by = principal.user_id
    if trial.job_id is None:
        raise JobSubmissionRefused("retained trial has no source job")
    # The grading settings a regrade keeps (judge rows, credential, route) are
    # the requested trial's own job; evidence and lineage are the root's.
    grading = await session.get(JobSubmission, trial.job_id, populate_existing=True)
    if grading is None:
        raise JobSubmissionRefused("retained trial has no source job")
    # A caller that already walked *source_trial_id*'s lineage passes the root it found.
    root = walked_root or await regrade_root_trial(session, trial)
    # Authorize the run the grading stands for, not only the trial asked for: a judge
    # someone added is their trial, but a replace of it would replace the owner's grade.
    if not await may_grade(session, root, principal, purpose):
        raise JobSubmissionRefused(f"no trial {source_trial_id}")
    if root.submitted_by != submitted_by and (
        (task_id is not None and task_id not in (trial.task_id, root.task_id))
        or (environment is not None and environment != grading.environment)
    ):
        # The owner reads the grading only if it ran their run's own task version.
        raise JobSubmissionRefused(OTHERS_RUN_OWN_VERSION)
    job_ids = {grading.job_id}
    if root.job_id is not None:
        job_ids.add(root.job_id)
        root_job = await session.get(JobSubmission, root.job_id)
        if root_job is not None and root_job.source_agent_job_id is not None:
            job_ids.add(root_job.source_agent_job_id)
    job_ids.add(grading.source_agent_job_id or root.job_id or grading.job_id)
    locked_jobs = {
        job.job_id: job
        for job in await session.scalars(
            sa.select(JobSubmission)
            .where(JobSubmission.job_id.in_(job_ids))
            .order_by(JobSubmission.job_id)
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
    }
    if any(job.purged_at is not None for job in locked_jobs.values()):
        raise JobSubmissionRefused(GRADING_OUTPUTS_UNAVAILABLE)
    trial = await session.scalar(
        sa.select(Trial)
        .where(Trial.trial_id == source_trial_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    if trial is None or not await may_grade(session, trial, principal, purpose):
        raise JobSubmissionRefused("no such trial")
    grading = locked_jobs.get(trial.job_id)
    if grading is None:
        raise JobSubmissionRefused("the source job is no longer recorded")
    # Walk again under the job locks: trial ingest holds FOR NO KEY UPDATE on its job
    # until it commits, so this walk reads every trial an ingest wrote after the first.
    root_resolution = (await resolve_regrade_roots(session, [trial]))[trial.trial_id]
    if root_resolution.cyclic:
        raise JobSubmissionRefused(GRADING_LINEAGE_CYCLIC)
    root = root_resolution.trial
    if root is not trial:
        # Regrading a replacement regrades the attempt it stands for: one
        # lineage root, so no two successful regrades can both count.
        trial = await session.scalar(
            sa.select(Trial)
            .where(Trial.trial_id == root.trial_id)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
        assert trial is not None
        if not await may_grade(session, trial, principal, purpose):
            raise JobSubmissionRefused("no such trial")
    if refusal := source_agent_failure_refusal(root_resolution.source_failure):
        raise JobSubmissionRefused(refusal)
    # Only the graded job's submitter inherits its judge rows, which others read as
    # redacted; anyone else names the judge they add.
    inherits = grading.submitted_by == submitted_by
    if not inherits and "REWARDKIT_JUDGE" not in (env or {}):
        raise JobSubmissionRefused(JUDGE_REQUIRED)
    # A start.sh run can keep its judge, or that judge's model and login, in its `.env`
    # picks. Unreviewed here: the request may replace a row today's lists refuse.
    launch = grading.harbor_job_config.get(START_SH_KEY)
    judge_rows = {row.name: row.value for row in grading.env}
    source_rows = [
        JobEnv(name=name, value=value)
        for name, value in start_sh_judge_env(launch, judge_rows).items()
    ]
    source_key = grading.credential_for(CredentialRole.JUDGE) or (
        start_sh_judge_login(launch) if source_rows else None
    )
    env_rows = regrade_env(source_rows if inherits else [], env)
    # The judge and key that will grade, inherited or named, take the own-key route,
    # so regrading an older run never hands its grader the saved key.
    effective = {row.name: row.value for row in env_rows}
    inherited_key = source_key if inherits else None
    grading_key = judge_credential_id or (
        None
        if _judge_rides_platform_gateway(effective.get("REWARDKIT_JUDGE"))
        else inherited_key
    )
    env_rows = _copy_env(
        _judge_key_through_gateway(
            effective,
            judge_credential_id=grading_key,
            gateway_on=_own_key_routing(gateway_route_lifecycle),
        )
        or {}
    )
    if purpose == ADDITIONAL_GRADING:
        # Any judge, the launch one too, may grade a run again (principal, 2026-10-23).
        if not await run_scored(session, trial):
            raise JobSubmissionRefused(ADDITIONAL_GRADING_UNSCORED)
    else:
        # The lock reads what would run, since a regrade with no picks inherits the
        # requested grading's judge and lane, which an added grade may have moved.
        if root.job_id is not None and (
            locked := await campaign_regrade_refusal(
                session,
                root.job_id,
                {row.name: row.value for row in env_rows},
                environment or grading.environment,
            )
        ):
            raise JobSubmissionRefused(locked)
        replacement = await session.scalar(
            replacement_gradings(trial.trial_id).limit(1)
        )
        if replacement is not None and grading_replacement_is_active(replacement):
            return replacement
    if not agent_outputs_recorded(trial.harbor_payload):
        raise JobSubmissionRefused(RETAINED_AGENT_RESULT_MISSING)
    # A CAS-only replacement's agent marker can be a legacy grader error or a genuine
    # source failure; without provenance it stays refused.
    proven = (
        grading.source_agent_provenance is not None
        and provenance_failure(grading.source_agent_provenance) is None
    )
    # *trial* is the walk's root, so its count is the one the walk read.
    if not proven and (
        refusal := source_agent_refusal(
            trial.harbor_payload,
            source_agent_requests(trial.harbor_payload, root_resolution.trial_count),
        )
    ):
        raise JobSubmissionRefused(refusal)
    choices = await regrade_task_choices(
        session, trial, principal=principal, storage=storage
    )
    # A counted regrade grades the latest version, no matter what (principal, Oct 31);
    # a run group's slot names its benchmark's newest, and an added grade pins one.
    if task_id is None and purpose == REPLACE_GRADING:
        choice = await latest_regrade_choice(session, choices, principal)
    else:
        wanted = task_id if task_id is not None else trial.task_id
        choice = next((c for c in choices if c.task.task_id == wanted), None)
        # Another version runs its verifier on this user's key, so it must be runnable.
        if wanted != trial.task_id and not await session.scalar(
            sa.select(runnable_to(principal)).where(Task.task_id == wanted)
        ):
            choice = None
    if choice is None:
        raise JobSubmissionRefused(no_task_refusal(task_id or trial.task_id))
    task = choice.task
    if trial.job_id is None:
        raise JobSubmissionRefused("retained trial has no source job")
    source = locked_jobs.get(grading.source_agent_job_id or trial.job_id)
    source_refusal = grading_evidence_refusal(source, trial)
    if source_refusal is not None or source is None:
        raise JobSubmissionRefused(source_refusal or GRADING_OUTPUTS_UNAVAILABLE)
    # The default and the switch test are the regraded trial's own job's lane, which
    # a cross-lane regrade made differ from the root run's (review).
    lane = environment or grading.environment
    switched = lane != grading.environment
    if refusal := (
        launch_lane_refusal(environment)
        or lane_refusal(lane)
        or regrade_lane_refusal(lane)
    ):
        raise JobSubmissionRefused(refusal)
    if choice.refusal is not None:
        raise JobSubmissionRefused(choice.refusal)
    effective_regrade_env = {row.name: row.value for row in env_rows}
    if names_no_judge_selector(effective_regrade_env) and grading_key is None:
        facts = await read_task_continuation(storage, task.archive_digest)
        require_launch_judge(
            task,
            requires_judge=(
                isinstance(facts, TaskContinuation) and facts.requires_judge
            ),
            env=effective_regrade_env,
            judge_credential_id=None,
        )
    config = strip_lane_reservation(deepcopy(grading.harbor_job_config))
    if not inherits:
        # The skill overlay record is an owner-only read; a grading runs no agent.
        config.pop(SKILL_OVERLAY_CONFIG_KEY, None)
    # Harbor grades the recorded trial again; the launcher only ever starts a new one,
    # and its agent name without the key would read as a team run with seats.
    if config.pop(START_SH_KEY, None) is not None:
        config.pop("agents", None)
    # Harbor matches a recorded trial to the task by name and steps, never digest,
    # so any version of the same task can grade it; ingest files it under that one.
    config["tasks"] = [{"path": task_reference(task.archive_digest or "")}]
    sandbox_images, hold = await replacement_images(session, grading)
    sandbox = {
        "sandbox_project_id": grading.sandbox_project_id,
        "sandbox_region": grading.sandbox_region,
        "sandbox_machine_type": grading.sandbox_machine_type,
        "sandbox_provisioning_model": grading.sandbox_provisioning_model,
        "sandbox_disk_gib": grading.sandbox_disk_gib,
        "sandbox_gpus": JobSandboxGpu.copies(grading.sandbox_gpus),
    }
    # A start.sh launch that graded in place froze no image for our grader. Its regrades
    # drop the key, so the run that made the output says it, not the last grading.
    admits = (
        task.task_id != trial.task_id
        or switched
        or (START_SH_KEY in source.harbor_job_config and source.sandbox_graded_in_place)
    )
    publish = None
    if admits:
        if admit_version is None:
            raise JobSubmissionRefused(VERSION_NEEDS_ADMISSION)
        selection = {"provider": lane} if switched else source_lane_selection(grading)
        admitted, wait = await admit_version(task, selection)
        if isinstance(wait, ImagePublishPlan):
            publish = wait
        else:
            hold = wait
        columns = sandbox_columns(admitted)
        sandbox_images = columns["sandbox_images"]
        # A fix may give its grader a GPU, so its own admission sets the grader machine.
        sandbox = {key: columns[key] for key in sandbox}
        config.pop("environment", None)
        if (images := admitted.get("source_build_images")) is not None:
            config["environment"] = {
                "type": "docker",
                "kwargs": {"source_build_images": images},
            }
    evidence_digest: str | None
    if lane in WORKER_LOCAL_ENVIRONMENTS:
        evidence_digest = await _local_regrade_evidence_digest(source, trial, storage)
        config["n_attempts"] = 1
        config["source_jobs"] = [{"action": "regrade", "type": "local", "path": None}]
    else:
        # Same shape the run-group grader retry builds: no agent, one retained
        # CAS output; the Batch adapter starts the handle in the grader phase.
        tree = source_output_tree(source)
        if tree is None:
            raise JobSubmissionRefused(GRADING_OUTPUTS_UNAVAILABLE)
        if source.environment in WORKER_LOCAL_ENVIRONMENTS:
            # The presence and completeness check a docker target gets (review).
            await _local_regrade_evidence_digest(source, trial, storage)
        folder = _retained_trial_folder(trial)
        if (bad_path := _trial_name_refusal(folder)) is not None:
            raise JobSubmissionRefused(bad_path)
        evidence_digest = f"cas:{tree[0]}:{tree[1]}"
        config.pop("agents", None)
        config.pop("n_attempts", None)
        # The grader rebuilds only the named trial, so one attempt of a packed run
        # is regraded on its own, as the local lane's wrapper already does.
        config["source_jobs"] = [
            {
                "action": "regrade",
                "type": "cas",
                "path": evidence_digest,
                "trial": folder,
            }
        ]
    judge_selector = next(
        (row.value for row in env_rows if row.name == "REWARDKIT_JUDGE"), None
    )
    # Review finding shown invalid: "read a start.sh source's judge here too". It froze
    # no judge route, so it counts as switched and a gateway judge gets one built.
    source_selector = next(
        (row.value for row in grading.env if row.name == "REWARDKIT_JUDGE"), None
    )
    # 445: a switched judge gets its own route, rebuilt below; an unchanged one
    # keeps only the source judge's route. Another user's judge always builds its own.
    judge_switched = judge_selector != source_selector or not inherits
    routed_judge = _judge_rides_platform_gateway(judge_selector)
    if judge_credential_id is not None and (
        routed_judge is not None
        or (
            not judge_switched
            and grading.gateway_route is not None
            and grading.gateway_route.judge_model is not None
        )
    ):
        # The credential would replace the gateway verifier channel (submit rule).
        kind = (
            routed_judge.id
            if routed_judge is not None
            else "self-hosted"
            if grading.gateway_route is not None
            and is_self_hosted_alias(grading.gateway_route.judge_model or "")
            else "gateway-routed"
        )
        raise JobSubmissionRefused(
            f"a {kind} judge grades through the platform gateway; "
            "it cannot be combined with a judge credential"
        )
    # A gateway-routed judge carries no credential, so the source's is dropped; only the
    # graded job's own submitter falls back to its credential, never another user.
    own_source_judge = source_key if grading.submitted_by == submitted_by else None
    selected_judge_id = (
        None if routed_judge is not None else judge_credential_id or own_source_judge
    )
    if own_key_judge_row(judge_selector or "") and not _own_key_routing(
        gateway_route_lifecycle
    ):
        raise JobSubmissionRefused(OWN_KEY_JUDGE_REFUSAL)
    judge_row = judge_provider_for_selector(judge_selector)
    if (
        judge_row is not None
        and judge_row.credential_kinds
        and not judge_row.judge_via_platform_gateway
        and selected_judge_id is None
    ):
        raise JobSubmissionRefused(
            f"REWARDKIT_JUDGE={judge_selector} needs a judge credential "
            f"({judge_row.credential_provider.value})"
        )
    credentials: list[JobCredential] = []
    if selected_judge_id is not None:
        try:
            selected = (
                await select_credentials_for_job(
                    session,
                    user_id=submitted_by,
                    agents=(),
                    judge_credential_id=selected_judge_id,
                    task_default_judge=names_no_judge_selector(
                        {row.name: row.value for row in env_rows}
                    ),
                )
            )[CredentialRole.JUDGE]
        except CredentialUnusable as exc:
            raise JobSubmissionRefused(str(exc)) from exc
        pairing = _judge_credential_refusal(judge_selector, selected)
        if pairing is not None:
            raise JobSubmissionRefused(pairing)
        if is_raw_judge_credential(selected, judge_selector) and (
            refusal := raw_judge_credential_refusal(
                selected,
                judge_selector,
                admitted=await _subject_admits_raw_judge(session, task, submitted_by),
            )
        ):
            raise JobSubmissionRefused(refusal)
        credentials.append(
            JobCredential(
                role=CredentialRole.JUDGE,
                credential_id=selected.credential_id,
            )
        )

    # Another judge's grading is outside the one-active-run rule (`active_task_job`
    # skips it), so the adder's other runs on the task never refuse it.
    if purpose != ADDITIONAL_GRADING:
        await _lock_retry_scope_and_refuse_active(
            session,
            submitted_by=submitted_by,
            task_id=task.task_id,
            draft_revision_id=None,
        )
    grading_estimate = grading_estimate_usd(
        grading,
        env_rows,
        estimated_tokens_per_trial=estimated_tokens_per_trial,
        blended_usd_per_million_tokens=blended_usd_per_million_tokens,
        inherits=inherits,
    )
    await enforce_ceiling(meter, user_id=submitted_by, estimated_usd=grading_estimate)
    organization_id = await retry_organization(
        session, grading, submitted_by, cache=organization_cache
    )
    if checked_organizations is not None:
        organization_id = checked_organizations[organization_id]
    elif not balance_checked:
        organization_id = await admit_launch(
            session, user_id=submitted_by, organization_id=organization_id
        )
    # An admission's images were probed just above.
    if not admits:
        hold = replacement_hold(sandbox_images, hold)
    replacement_job_id = uuid4()
    gateway_route = (
        await _regrade_judge_route(
            session,
            grading.gateway_route if inherits else None,
            gateway_route_lifecycle,
            replacement_job_id,
            user_id=submitted_by,
            judge_selector=judge_selector,
            may_spend_owner_keys=may_spend_owner_keys,
        )
        if judge_switched
        else await _regrade_source_judge_route(
            session,
            grading.gateway_route,
            gateway_route_lifecycle,
            replacement_job_id,
            user_id=submitted_by,
            judge_credential=selected_judge_id is not None,
            may_spend_owner_keys=may_spend_owner_keys,
        )
    )
    if publish is not None:
        if pending_publishes is not None:
            pending_publishes[replacement_job_id] = publish
            hold = image_publish_hold(publish.workflow_id)
        else:
            hold = image_publish_hold(await publish.start())
    replacement = JobSubmission(
        job_id=replacement_job_id,
        gateway_route=gateway_route,
        kind=grading.kind,
        submitted_by=submitted_by,
        organization_id=organization_id,
        task_id=task.task_id,
        deployment=grading.deployment,
        retry_of_trial_id=trial.trial_id,
        grading_purpose=purpose,
        source_agent_job_id=grading.source_agent_job_id or source.job_id,
        # Review: the locked trial rules out an original's no-Trial CAS read;
        # a replacement copies its record without reading the source tree.
        source_agent_provenance=await source_agent_provenance(
            session, grading, storage
        ),
        source_evidence_digest=evidence_digest,
        status=RunStatus.PENDING,
        environment=lane,
        **sandbox,
        harbor_job_config=config,
        retained_output_ref=source.retained_output_ref,
        estimated_usd=grading_estimate,
        max_attempts=grading.max_attempts,
        credential_source=grading.credential_source,
        # See agent retry: retained evidence is reusable; plaintext proxy keys are not.
        credentials=credentials,
        env=env_rows,
        sandbox_images=sandbox_images,
        **hold,
    )
    session.add(replacement)
    await session.flush()
    return replacement


#: Admits a task version on a lane as a fresh run would: `(task, selection)` to the
#: lane's environment kwargs and any hold columns or deferred image publication.
AdmitTaskVersion = Callable[
    [Task, dict[str, Any]],
    Awaitable[tuple[dict[str, Any], dict[str, Any] | ImagePublishPlan]],
]


def source_lane_selection(grading: JobSubmission) -> dict[str, Any]:
    """The `SandboxSelection` fields of the lane the regraded trial's job ran on."""
    return {
        "provider": grading.environment,
        "project_id": grading.sandbox_project_id,
        "region": grading.sandbox_region,
        "machine_type": grading.sandbox_machine_type,
        "provisioning_model": grading.sandbox_provisioning_model,
        "disk_gb": grading.sandbox_disk_gib,
    }


def bounded_tree_digest(trial_dir: Path) -> str:
    """`strict_tree_digest` under the regrade evidence bounds; one rule for
    the API's admission, the worker's retention and its pre-launch rehash."""
    return strict_tree_digest(
        trial_dir,
        max_bytes=REGRADE_EVIDENCE_MAX_BYTES,
        max_entries=REGRADE_EVIDENCE_MAX_ENTRIES,
        max_manifest_bytes=REGRADE_EVIDENCE_MAX_MANIFEST_BYTES,
        # An agent's workspace keeps its in-tree links (npm's node_modules/.bin).
        internal_symlinks=True,
    )


TRIAL_PATH_REFUSAL = "retained trial path leaves its source job"


def _retained_trial_folder(trial: Trial) -> str:
    """The trial's folder in its job's retained agent tree: a grader phase's trial is
    Harbor's regrade, named afresh, so it names the agent trial it graded."""
    source = (trial.harbor_payload.get("config") or {}).get("source_trial")
    path = source.get("path") if isinstance(source, dict) else None
    return (
        PurePosixPath(path).name if isinstance(path, str) and path else trial.trial_name
    )


def _trial_name_refusal(trial_name: str) -> str | None:
    """A trial name is one folder inside its job's tree; anything else (`..`, a
    separator) could name a path outside it once joined."""
    if trial_name in {"", ".", ".."} or "/" in trial_name or "\\" in trial_name:
        return TRIAL_PATH_REFUSAL
    return None


def grading_evidence_refusal(source: JobSubmission | None, trial: Trial) -> str | None:
    """`grading_source_refusal`, plus: a worker-local run regrades only from the
    tree it shipped to the bucket, never from a folder on any host's disk."""
    refusal = grading_source_refusal(source)
    if refusal is not None or source is None:
        return refusal
    if source.environment not in WORKER_LOCAL_ENVIRONMENTS:
        return None
    if (bad_path := _trial_name_refusal(trial.trial_name)) is not None:
        return bad_path
    return None if shipped_output_digest(source) else GRADING_OUTPUTS_UNAVAILABLE


def shipped_output_digest(source: JobSubmission) -> str | None:
    """457: the bucket tree a worker-local lane shipped (`LOCAL_SHIP_PHASE`), if any."""
    return next(
        (
            row.output_digest
            for row in source.provider_phases
            if row.phase == LOCAL_SHIP_PHASE and row.output_digest
        ),
        None,
    )


def source_output_tree(source: JobSubmission) -> tuple[str, UUID] | None:
    """The bucket tree holding a run's trials and the job id its layout is filed
    under: a local lane's shipped tree (457), else the retained `cas:` output (182)."""
    if source.environment in WORKER_LOCAL_ENVIRONMENTS:
        shipped = shipped_output_digest(source)
        return (shipped, source.job_id) if shipped else None
    ref = source.retained_output_ref or ""
    # `cas:<digest>:<job_id>`; the digest itself may carry `sha256:`.
    digest, _, job_id = ref.removeprefix("cas:").rpartition(":")
    try:
        return (digest, UUID(job_id)) if ref.startswith("cas:") and digest else None
    except ValueError:
        return None


async def _shipped_trial_digest(
    source: JobSubmission, trial: Trial, storage: ObjectStorage
) -> str | None:
    """The evidence digest of one trial in its job's shipped tree, read from the
    tree's manifest alone; the worker re-hashes the rebuilt folder before running."""
    source_tree = source_output_tree(source)
    if source_tree is None:
        return None
    ship_digest, archived_by = source_tree
    try:
        entries = decode_layer_manifest(await read_layer_manifest(storage, ship_digest))
    except (OSError, ValueError, LayerManifestError) as exc:
        raise JobSubmissionRefused(
            "retained agent outputs are temporarily unavailable"
        ) from exc
    prefix = f"{LOCAL_JOBS_SUBDIR}/{archived_by}/{trial.trial_name}/"
    subtree = [
        replace(entry, path=entry.path.removeprefix(prefix))
        for entry in entries
        if entry.path.startswith(prefix)
    ]
    if not subtree:
        return None
    # Review (custom, PR 1299): a shipped link's size is its target's, and the worker's
    # rehash charges a link its target's bytes (`tree_entries`), so the bounds agree.
    if (
        len(subtree) > REGRADE_EVIDENCE_MAX_ENTRIES
        or sum(entry.size or 0 for entry in subtree) > REGRADE_EVIDENCE_MAX_BYTES
    ):
        raise JobSubmissionRefused(GRADING_OUTPUTS_TOO_LARGE)
    # The bound the worker's rehash (`bounded_tree_digest`) applies to the rebuild.
    charged = sum(manifest_entry_bytes(entry.path) for entry in subtree)
    if charged > REGRADE_EVIDENCE_MAX_MANIFEST_BYTES:
        raise JobSubmissionRefused(GRADING_OUTPUTS_TOO_LARGE)
    manifest = encode_layer_manifest(fingerprint_entries(subtree))
    tree = ManifestTree(entries=tuple(subtree), files={})
    if not recorded_trial_complete(tree.root, trial.harbor_payload):
        raise JobSubmissionRefused("retained agent outputs are incomplete")
    return digest_bytes(manifest)


async def _local_regrade_evidence_digest(
    source: JobSubmission, trial: Trial, storage: ObjectStorage
) -> str:
    """The digest of a worker-local trial's evidence, read from the tree its run
    shipped to the bucket (`LOCAL_SHIP_PHASE`); the worker re-hashes the rebuild."""
    if (shipped := await _shipped_trial_digest(source, trial, storage)) is not None:
        return shipped
    raise JobSubmissionRefused(GRADING_OUTPUTS_UNAVAILABLE)


def launch_lane_refusal(lane: str | None) -> str | None:
    """Why a lane a request names is not one a fresh run could launch on; None
    when the request names none or a registered lane."""
    from ge_api.services.run_group_lanes import lane_providers  # lanes import jobs

    if lane is None or lane in lane_providers():
        return None
    return f"the {lane} lane is not a lane a run can launch on"


def regrade_lane_refusal(lane: str) -> str | None:
    """Why *lane* cannot run a grader-only regrade; None for a worker-local lane
    or a registered remote one."""
    if lane in WORKER_LOCAL_ENVIRONMENTS:
        return None
    if retired := retired_lane_refusal(lane):
        return retired
    from ge_api.services.run_group_lanes import lane_for  # lanes import jobs

    try:
        registered = lane_for(lane)
    except KeyError:
        registered = None
    return (
        None
        if registered is not None
        else f"the {lane} lane has no grader-only regrade"
    )


def grading_source_refusal(source: JobSubmission | None) -> str | None:
    """Why this source job's retained evidence cannot back a grader-only
    regrade; None when it can. One rule for the trial page and the route."""
    if source is None:
        return GRADING_OUTPUTS_UNAVAILABLE
    if source.kind != HARBOR_RUN_KIND:
        return GRADING_SOURCE_KIND_REFUSAL
    if source.environment in WORKER_LOCAL_ENVIRONMENTS:
        return None if source.output_dir is not None else GRADING_OUTPUTS_UNAVAILABLE
    if refusal := regrade_lane_refusal(source.environment):
        return refusal
    if source.retained_output_ref is None:
        return GRADING_OUTPUTS_UNAVAILABLE
    return None


def is_cas_regrade_config(config: Mapping[str, Any]) -> bool:
    """A grader-only config: no agents, one retained-output regrade source."""
    if config.get("agents"):
        return False
    sources = config.get("source_jobs")
    return (
        isinstance(sources, list)
        and len(sources) == 1
        and isinstance(sources[0], dict)
        and sources[0].get("action") == "regrade"
        and sources[0].get("type") == "cas"
    )


def grading_estimate_usd(
    grading: JobSubmission,
    env_rows: Sequence[JobEnv],
    *,
    estimated_tokens_per_trial: int,
    blended_usd_per_million_tokens: float,
    inherits: bool = True,
) -> float:
    """What a regrade of *grading*'s trial by the judge in *env_rows* is budgeted:
    the graded job's own estimate, raised to a judge trial when the platform pays."""
    estimate = grading.estimated_usd or 0.0
    selector = next((r.value for r in env_rows if r.name == "REWARDKIT_JUDGE"), None)
    source = next((r.value for r in grading.env if r.name == "REWARDKIT_JUDGE"), None)
    switched = selector != source or not inherits
    if switched and _billed_gateway_judge(selector) is not None:
        # 445: the platform pays this judge per token, as a fresh submit budgets it;
        # another user's grading gets a fresh route, so it is a switch too.
        judge_trial_usd = estimate_task_job_usd(
            agents=["judge"],
            models=None,
            n_attempts=1,
            tokens_per_trial=estimated_tokens_per_trial,
            usd_per_million_tokens=blended_usd_per_million_tokens,
        )
        estimate = max(estimate, judge_trial_usd)
    return estimate


def regrade_env(
    rows: Sequence[JobEnv], override: Mapping[str, str] | None
) -> list[JobEnv]:
    """A request that names `REWARDKIT_JUDGE` is the whole judge selection and
    replaces the source's rows; otherwise the source's rows are kept, with any
    other selector applied over them (Codex PR 395 r2: a blank model must clear)."""
    current = {row.name: row.value for row in rows}
    requested = dict(override or {})
    merged = (
        with_default_judge_effort(requested) or {}
        if "REWARDKIT_JUDGE" in requested
        else {**current, **requested}
    )
    return _copy_env(merged)


def _judge_credential_refusal(
    judge_selector: str | None, credential: UserCredential
) -> str | None:
    """A judge only runs on its own provider's credential (registry row)."""
    row = judge_provider_for_selector(judge_selector)
    if row is None:
        return None
    if (
        row.credential_provider is credential.provider
        and credential.kind
        in row.judge_kinds(own_key=own_key_judge_row(judge_selector or "") is not None)
    ):
        return None
    return (
        f"judge credential provider {credential.provider.value} cannot serve "
        f"REWARDKIT_JUDGE={judge_selector} ({row.credential_provider.value} required)"
    )


GRADING_LINEAGE_CYCLIC = "regrade lineage is cyclic; this trial cannot be regraded"


async def regrade_root_trial(
    session: AsyncSession, trial: Trial, *, check_source: bool = False
) -> Trial:
    """Follow a trial's regrade lineage and optionally refuse an unknown source."""
    root = (await resolve_regrade_roots(session, [trial], check_source=check_source))[
        trial.trial_id
    ]
    if root.cyclic:
        raise JobSubmissionRefused(GRADING_LINEAGE_CYCLIC)
    if refusal := source_agent_failure_refusal(root.source_failure):
        raise JobSubmissionRefused(refusal)
    return root.trial


def start_sh_judge_env(
    launch: Mapping[str, Any] | None, rows: Mapping[str, str]
) -> dict[str, str]:
    """A job's judge *rows* over the judge its `start.sh` launch's `.env` picks name,
    from plain values that are a reviewed selection; a saved login is never read."""
    env = (launch or {}).get("env") or {}
    judge = env.get("REWARDKIT_JUDGE", {}).get("value")
    if not judge:
        return dict(rows)
    names = ("REWARDKIT_JUDGE", "REWARDKIT_MODEL", effort_selector(judge) or "")
    picked = safe_job_env_selectors(
        {n: env[n]["value"] for n in names if "value" in env.get(n, {})}
    )
    return picked | dict(rows)


def start_sh_judge_login(launch: Mapping[str, Any] | None) -> UUID | None:
    """The one saved login a `start.sh` launch gave its judge, by id; None when its
    judge names pick none, or two."""
    env = (launch or {}).get("env") or {}
    # Review finding shown invalid: "say why two logins carry none". The regrade's own
    # check then asks for a login; `part` is only which half of one a name takes.
    picked = {
        entry["credential"]
        for name, entry in env.items()
        if name.startswith(JUDGE_ENV_PREFIX) and "credential" in entry
    }
    return UUID(picked.pop()) if len(picked) == 1 else None


async def grading_source_judge(
    session: AsyncSession, source: JobSubmission | None
) -> str | None:
    """The source job's `REWARDKIT_JUDGE` selector, None when it ran no judge."""
    if source is None:
        return None
    judges = await judge_selectors_for_jobs(session, [source.job_id])
    judge = judges.get(source.job_id)
    return judge.backend if judge else None


#: The reviewed judge env selectors a `JudgeSelectorsRead` is built from (430).
JUDGE_ENV_NAMES = tuple(sorted(JOB_ENV_SELECTOR_NAMES))


async def judge_selectors_for_jobs(
    session: AsyncSession, job_ids: Iterable[UUID]
) -> dict[UUID, JudgeSelectorsRead]:
    """One job's reviewed judge selectors, batched over a page (430): its `JobEnv`
    rows over its `start.sh` picks; a job naming no judge is absent."""
    ids = {job_id for job_id in job_ids if job_id is not None}
    if not ids:
        return {}
    # `args` and other values have no size limit, so of a `start.sh` block the database
    # sends only the entries under the judge names.
    picks = sa.func.jsonb_strip_nulls(
        sa.func.jsonb_build_object(
            *chain.from_iterable(
                (
                    sa.literal(name, sa.Text),
                    JobSubmission.harbor_job_config[(START_SH_KEY, "env", name)],
                )
                for name in JUDGE_ENV_NAMES
            )
        )
    )
    rows: sa.Result[Any] = await session.execute(
        sa.union_all(
            sa.select(JobEnv.job_id, JobEnv.name, JobEnv.value).where(
                JobEnv.job_id.in_(ids), JobEnv.name.in_(JUDGE_ENV_NAMES)
            ),
            # A start.sh run keeps its judge in its config: a row with no name.
            sa.select(JobSubmission.job_id, sa.null(), sa.cast(picks, sa.Text)).where(
                JobSubmission.job_id.in_(ids),
                JobSubmission.harbor_job_config.has_key(START_SH_KEY),
            ),
        )
    )
    by_job: dict[UUID, dict[str, str]] = {}
    launched: dict[UUID, dict[str, Any]] = {}
    for job_id, name, value in rows:
        if name is None:
            launched[job_id] = {"env": json.loads(value)}
        else:
            by_job.setdefault(job_id, {})[name] = value
    # A start.sh job can hold both, and its rows are what our grader ran.
    for job_id, launch in launched.items():
        by_job[job_id] = start_sh_judge_env(launch, by_job.get(job_id, {}))
    return {
        job_id: JudgeSelectorsRead(
            backend=env["REWARDKIT_JUDGE"],
            model=env.get("REWARDKIT_MODEL"),
            effort=env.get(effort_selector(env["REWARDKIT_JUDGE"]) or ""),
        )
        for job_id, env in by_job.items()
        if "REWARDKIT_JUDGE" in env
    }


def grading_replacement_order() -> tuple[sa.ColumnElement[Any], ...]:
    """The active replacement first; otherwise the most recently finished,
    whatever its outcome (Codex PR 394 r1: a new failure outranks an old success)."""
    priority = sa.case(
        (JobSubmission.status.in_(GRADING_REPLACEMENT_ACTIVE), 0),
        else_=1,
    )
    return (
        priority.asc(),
        JobSubmission.finished_at.desc().nullslast(),
        JobSubmission.submitted_at.desc(),
        JobSubmission.job_id.desc(),
    )


def grading_replacement_is_active(job: JobSubmission) -> bool:
    """Only a queued or running replacement blocks another regrade; a finished
    one, however it ended, is history (principal, 2026-09-15)."""
    return job.status in GRADING_REPLACEMENT_ACTIVE


def replacement_gradings(*trial_ids: UUID) -> sa.Select[tuple[JobSubmission]]:
    """The regrades that replace *trial_ids*' counted grade, active first, then the
    newest finished; another judge's additional grading is never one of them."""
    return (
        sa.select(JobSubmission)
        .where(
            JobSubmission.retry_of_trial_id == sa.any_(uuid_array(trial_ids)),
            JobSubmission.replaces_grade,
        )
        .order_by(*grading_replacement_order())
    )


async def may_grade(
    session: AsyncSession, trial: Trial, principal: Principal, purpose: str
) -> bool:
    """Its owner regrades a run; anyone who can read the run adds a judge to it
    (principal, 2026-10-23: "anyone can add a judge")."""
    if trial.submitted_by == principal.user_id:
        return True
    if purpose != ADDITIONAL_GRADING:
        return False
    # The trial's own rule, so a private trial of a public run stays its owner's.
    readable = sa.exists().where(
        Trial.trial_id == trial.trial_id, trial_readable_to(principal)
    )
    return bool(await session.scalar(sa.select(readable)))


async def run_scored(session: AsyncSession, root: Trial) -> bool:
    """Whether the run *root* stands for is scored: its counted grade, the root's own
    or a replacing regrade's, is complete and its agent finished."""
    regrade = sa.orm.aliased(JobSubmission)
    counted = (
        sa.select(Trial.trial_id)
        .join(regrade, regrade.job_id == Trial.job_id)
        .where(
            sa.or_(
                Trial.trial_id == root.trial_id,
                sa.and_(
                    regrade.retry_of_trial_id == root.trial_id,
                    regrade.replaces_grade,
                    regrade.status == RunStatus.SUCCEEDED,
                ),
            ),
            regrade.purged_at.is_(None),
            authoritative_trial(Trial),
            scored_attempt(Trial),
        )
        .exists()
    )
    return bool(await session.scalar(sa.select(counted)))


def shipped_regrade_root(bundle_root: Path, job_id: UUID) -> Path:
    """Where a regrade's trial is rebuilt from the bucket; the worker removes it
    with the wrapper at the terminal ack."""
    return bundle_root.parent / "regrade-sources" / f"{job_id}-shipped"


async def _shipped_trial_dir(
    job: JobSubmission,
    source: JobSubmission,
    trial: Trial,
    *,
    storage: ObjectStorage | None,
    bundle_root: Path,
) -> Path:
    """Rebuild this one trial from its run's bucket tree (`source_output_tree`): a
    local run's shipped tree (457) or a remote run's retained `cas:` output."""
    if (bad_path := _trial_name_refusal(trial.trial_name)) is not None:
        raise JobSubmissionRefused(bad_path)
    tree = source_output_tree(source)
    if storage is None or tree is None:
        raise JobSubmissionRefused("grading retry source outputs are unavailable")
    ship_digest, archived_by = tree
    root = shipped_regrade_root(bundle_root, job.job_id)
    trial_dir = root / LOCAL_JOBS_SUBDIR / str(archived_by) / trial.trial_name
    # Always rebuilt: a tree left by a claim killed mid-materialise is half built.
    if root.exists():
        await asyncio.to_thread(shutil.rmtree, root)
    root.mkdir(parents=True)
    try:
        await storage.materialise_dir(
            ship_digest, root, select=trial_subtree(archived_by, trial.trial_name)
        )
    except (OSError, ValueError, LayerManifestError) as exc:
        raise JobSubmissionRefused(
            "grading retry source outputs are temporarily unavailable"
        ) from exc
    if not trial_dir.is_dir():
        raise JobSubmissionRefused("grading retry source outputs are unavailable")
    return trial_dir


async def prepare_grading_retry(
    session: AsyncSession,
    job: JobSubmission,
    *,
    bundle_root: Path,
    storage: ObjectStorage | None = None,
) -> None:
    """Verify and expose one source trial to Harbor's native regrade job.
    A CAS-sourced (remote) regrade needs no local wrapper."""
    if job.retry_of_trial_id is None or is_cas_regrade_config(job.harbor_job_config):
        return
    trial = await session.get(Trial, job.retry_of_trial_id)
    if trial is None or trial.job_id is None:
        raise JobSubmissionRefused("grading retry source trial is unavailable")
    source = await session.get(JobSubmission, trial.job_id)
    if source is None:
        raise JobSubmissionRefused("grading retry source outputs are unavailable")
    # The bucket is the record: rebuild the trial from its shipped tree, never
    # from a run folder some host still holds (457 ships it, then removes it).
    trial_dir = await _shipped_trial_dir(
        job, source, trial, storage=storage, bundle_root=bundle_root
    )
    try:
        evidence_digest = await asyncio.to_thread(bounded_tree_digest, trial_dir)
    except OSError as exc:
        raise JobSubmissionRefused(
            "grading retry source outputs are temporarily unavailable"
        ) from exc
    except LayerManifestError as exc:
        if "exceeds" in str(exc):
            raise JobSubmissionRefused(GRADING_OUTPUTS_TOO_LARGE) from exc
        raise JobSubmissionRefused("grading retry source evidence is invalid") from exc
    if evidence_digest != job.source_evidence_digest:
        raise JobSubmissionRefused("grading retry source evidence changed")
    wrapper = bundle_root.parent / "regrade-sources" / str(job.job_id)
    wrapper.mkdir(parents=True, exist_ok=True)
    link = wrapper / trial.trial_name
    if link.is_symlink():
        if link.resolve() != trial_dir.resolve():
            link.unlink()
    elif link.exists():
        raise JobSubmissionRefused("grading retry source wrapper is occupied")
    if not link.is_symlink():
        link.symlink_to(trial_dir.resolve(), target_is_directory=True)
    config = strip_lane_reservation(deepcopy(job.harbor_job_config))
    config["source_jobs"] = [
        {"action": "regrade", "type": "local", "path": str(wrapper)}
    ]
    job.harbor_job_config = config
    await session.flush()


async def _hold_route_admission(
    session: AsyncSession, credential: UserCredential, admitted_ref: str
) -> None:
    """Hold the key's admission lock to enqueue, refusing one edited since admission."""
    await lock_credential_admission_scope(
        session, credential_id=credential.credential_id, shared=True
    )
    await session.refresh(credential)
    if (
        credential_health(credential) not in RUNNABLE_HEALTH
        or credential.secret_ref != admitted_ref
    ):
        raise JobSubmissionRefused(
            f"{provider_display_name(credential.provider)} "
            "credential became unusable before enqueue"
        )


async def _abandon_prepared_route(
    gateway: ModelGateway | None, route: ModelRoute | None
) -> None:
    if gateway is None or route is None:
        return
    await gateway.finish_run(
        route,
        ObservedModelUsage(
            route_id=route.route_id,
            usage_id=f"abandoned:{route.route_id}",
            disposition=UsageDisposition.ABANDONED_BEFORE_ENQUEUE,
            target_ordinal=None,
            trial_id=None,
            n_input_tokens=0,
            n_cache_tokens=0,
            n_output_tokens=0,
        ),
    )


def _model_route_row(route: ModelRoute) -> JobModelRoute:
    return JobModelRoute(
        route_id=route.route_id,
        gateway_kind=route.gateway_kind,
        provider=route.provider,
        credential_id=route.credential_id,
        credential_source=route.credential_source,
        endpoint=route.endpoint,
        api_key_env=route.runtime.api_key_env,
        base_url_env=route.runtime.base_url_env,
        catalog_observed_at=route.catalog_observed_at,
        fresh_until=route.fresh_until,
        total_estimated_usd=route.total_estimated_usd,
        targets=[
            JobModelTarget(
                ordinal=target.ordinal,
                harness_name=target.harness,
                provider_model_id=target.provider_model_id,
                harbor_model_name=target.harbor_model_name,
                input_usd_per_token=target.price.input_usd_per_token
                if target.price
                else None,
                output_usd_per_token=target.price.output_usd_per_token
                if target.price
                else None,
                request_usd=target.price.request_usd if target.price else None,
                image_usd=target.price.image_usd if target.price else None,
                web_search_usd=target.price.web_search_usd if target.price else None,
                internal_reasoning_usd=target.price.internal_reasoning_usd
                if target.price
                else None,
                input_cache_read_usd_per_token=(
                    target.price.input_cache_read_usd_per_token
                    if target.price
                    else None
                ),
                input_cache_write_usd_per_token=(
                    target.price.input_cache_write_usd_per_token
                    if target.price
                    else None
                ),
                price_observed_at=target.price.observed_at if target.price else None,
                currency=target.price.currency if target.price else "USD",
                token_unit=target.price.token_unit if target.price else "token",
                request_unit=target.price.request_unit if target.price else "request",
                image_unit=target.price.image_unit if target.price else "image",
            )
            for target in route.targets
        ],
    )


def _listed_names(catalog: ModelCatalog, *, by_id: bool) -> set[str]:
    """The names a launch may give *catalog*'s models: Harbor's, which it runs as sent,
    and with *by_id* the list's own ids, for a caller that looks the row up."""
    names = {model.harbor_model_name for model in catalog.models}
    return names | {m.provider_model_id for m in catalog.models} if by_id else names


async def validate_models_for_selected_credential(
    session: AsyncSession,
    *,
    models: Sequence[str] | None,
    selected: Mapping[CredentialRole, UserCredential],
    catalogs: Sequence[CredentialModelCatalog],
    service: ModelCatalogService | None = None,
    agents: Sequence[str] = (),
    harness_versions: Mapping[str, str] | None = None,
    admission: ModelAdmission | None = None,
    by_id: bool = False,
) -> dict[str, ModelCatalog]:
    """Fail closed when an explicit model cannot follow its bound credential; a stored
    list is read at the agent's version, by id too with *by_id*. Returns catalogs."""
    if not models:
        return {}
    admission = admission or ModelAdmission()
    credential = selected.get(CredentialRole.AGENT)
    if credential is None:
        raise JobSubmissionRefused("models require one exact runnable agent credential")
    if credential.kind is CredentialKind.API_PROXY:
        catalog = proxy_catalog(credential)
        row = proxy_provider(credential)
        if set(models) - _listed_names(catalog, by_id=by_id) or any(
            not harness_admits_model(agent, model)
            for agent in agents
            for model in models
        ):
            raise JobSubmissionRefused("models not allowed for this API proxy")
        return {
            row.id: catalog,
            **{
                cli.id: catalog
                for name in agents
                if (cli := provider_for_harness(name)) is not None
            },
        }
    static = next(
        (
            item
            for item in catalogs
            if item.provider is credential.provider and item.kind is credential.kind
        ),
        None,
    )
    # Every model is assigned to every agent (`task_job_config`), so each agent
    # must admit all of them; no union across agents (Devin, PR 262).
    served_cache: dict[str, ModelCatalog] = {}
    # The enumeration credential is the roster's choice (an API key, never the
    # launch subscription), so submit and roster read the same list (PR 262).
    held = (
        await list_credentials(session, user_id=credential.user_id)
        if service is not None
        else []
    )
    # A credentialless agent (nop, oracle) consumes no model; it has no catalog
    # to admit against and must not inherit its sibling's rows (Codex, PR 262).
    requirements = dict(
        zip(agents, credential_requirements_for_agents(agents), strict=True)
    )
    for agent in agents or ("",):
        if agent and requirements.get(agent) is None:
            continue
        rows = _catalog_rows_for(service, agent, credential) if service else ()
        # The live catalog is authoritative; the static list is only a fallback
        # when no provider row serves this agent (Devin, PR 262).
        allowed: set[str] = set()
        if not rows and static is not None:
            allowed = set(static.choices)
        unavailable: dict[str, CatalogUnavailableReason] = {}
        for row in rows:
            assert service is not None
            if row.catalog_source is CatalogSource.USER_LISTED:
                served_cache[row.id] = await _listed_for_admission(
                    session,
                    row,
                    credential,
                    version=(harness_versions or {}).get(agent),
                )
            elif row.id not in served_cache:
                # One rule with the roster: `enumeration_credential` (192).
                chosen = enumeration_credential(row, held, selected=credential)
                ref = credential_ref(chosen) if chosen is not None else None
                # A stored public list is read as this request's snapshot of its row.
                served_cache[row.id] = await admission.catalog(
                    session,
                    service,
                    row.id,
                    credential=ref,
                    freshness=(
                        FreshnessRequirement.ADMISSION_FRESH
                        if row.id in service.stored_provider_ids()
                        else FreshnessRequirement.DISPLAY_ALLOW_STALE
                    ),
                )
                if rejected_elsewhere(
                    served_cache[row.id], credential
                ) or borrowed_catalog(row, served_cache[row.id], credential):
                    # The rejected key is not the one launching (Codex, 391 r3),
                    # and another credential's list is not this one's (2026-09-30).
                    served_cache[row.id] = await selected_account_catalog(
                        session, service, row, credential
                    )
            served = served_cache[row.id]
            if served.freshness is CatalogFreshness.UNAVAILABLE and served.reason:
                unavailable[row.id] = served.reason
            allowed |= _listed_names(served, by_id=by_id)
            # Earlier runs stored agy's tier-suffixed slugs; their base still vouches.
            allowed |= {
                name
                for model in served.models
                for name in row.legacy_model_names(model)
            }
        if not rows and static is None:
            raise JobSubmissionRefused(
                "no model catalog is configured for credential "
                f"{credential.credential_id} ({credential.provider.value}/"
                f"{credential.kind.value})" + (f" and agent {agent}" if agent else "")
            )
        disallowed = sorted(set(models) - allowed)
        if disallowed:
            # A dead catalog is the actual story, not "models not allowed"
            # (Devin, PR 103) — name it so the caller retries, not re-picks.
            dead = [f"{name} catalog {why.value}" for name, why in unavailable.items()]
            detail = f" ({'; '.join(dead)})" if dead else ""
            message = (
                "models not allowed for credential "
                f"{credential.credential_id} ({credential.provider.value}/"
                f"{credential.kind.value})"
                + (f" with agent {agent}" if agent else "")
                + ": "
                + ", ".join(disallowed)
                + detail
            )
            if unavailable:
                # Review, shown invalid: "another list may be fresh": a job's role reads
                # one list, and a launch shows this text, with every reason in it.
                raise ModelListUnread(message, next(iter(unavailable.values())))
            raise JobSubmissionRefused(message)
    return served_cache


def _public_stored_ids(catalogs: ModelCatalogService) -> tuple[str, ...]:
    """The stored lists a launch reads as rows: public ones, never a platform key's."""
    return tuple(
        pid
        for pid in catalogs.stored_provider_ids()
        if catalogs.providers[pid].catalog_public
    )


def _borrowed_price_is_missing(price: ModelPrice | None, *, can_be_held: bool) -> bool:
    """Apply the own-key refresh rule to the selected public quote."""
    return (
        can_be_held
        or price is None
        or not cheaperinference_price_is_fresh(price.observed_at)
    )


class ModelAdmission:
    """One request's model checks: a launch's jobs share their models, credentials,
    agents and versions, so the stored lists are read once, not once per job."""

    def __init__(self) -> None:
        """Start with no checks run; each distinct input is checked on first use."""
        self._served: dict[tuple[Any, ...], dict[str, ModelCatalog]] = {}
        self._selected: dict[tuple[Any, ...], dict[CredentialRole, UserCredential]] = {}
        self._stored: dict[str, list[UserCredential]] = {}
        self._digests: dict[tuple[tuple[str, str], ...], dict[str, str]] = {}
        self._public: dict[str, ModelCatalog] = {}
        self._own_key_public: ModelCatalog | None = None
        self._own_key_listings: dict[tuple[str, ModelCredentialRef], ModelCatalog] = {}
        self._own_key_unreadable: set[UUID] = set()
        self.can_be_held = False

    async def prime(
        self,
        session: AsyncSession,
        catalogs: ModelCatalogService | None,
        *,
        services: Services | None = None,
        user_id: str | None = None,
        runs: Sequence[JobSubmitRequest | RunGroupLaunchRequest] = (),
        can_be_held: bool = False,
        before_own_key_read: Callable[[], Awaitable[bool]] | None = None,
    ) -> ModelAdmission:
        """Check launch eligibility before a cold refresh or own-key listing."""
        # Review (PR 2570: an import cycle) does not hold: platform_catalogs imports
        # this module through live_changes, so this method imports it at call time,
        # as `run_group_lanes` and `run_group_retries` do. Breaking the cycle would
        # move the `platform_models` notify.
        from ge_api.services.platform_catalogs import (
            admission_snapshot,
            refresh_stored_catalog,
        )

        self.can_be_held = can_be_held
        if catalogs is None:
            return self
        if before_own_key_read is not None:
            check = before_own_key_read
            checked: bool | None = None

            async def checked_own_key_read() -> bool:
                """Share one preflight result across public and account lookups."""
                nonlocal checked
                if checked is None:
                    checked = await check()
                return checked

            before_own_key_read = checked_own_key_read
        # Pass services, user_id and runs together for launch pricing. Public-only
        # priming takes just the session and catalog service.
        # Review (pre-push, 0297b35e67): eligible launches prime every stored list,
        # whatever their provider. Fetching must precede the first write. An outage
        # costs an eligible submit one fetch within the gateway's 5 s deadline.
        # Backoff would need a failure time on the row (Code rule 13).
        for provider_id in _public_stored_ids(catalogs):
            snapshot = await admission_snapshot(session, provider_id)
            had_snapshot = snapshot is not None
            if snapshot is None:
                if before_own_key_read is not None and not await before_own_key_read():
                    return self
                snapshot, _ = await refresh_stored_catalog(
                    session, catalogs, provider_id
                )
            if (
                provider_id == OPENROUTER_PROVIDER_ID
                and services is not None
                and services.settings.cheaperinference_byok_enabled
                and services.gateway_route_lifecycle is not None
                and user_id is not None
                and await self._prime_own_key_listings(
                    session,
                    catalogs,
                    snapshot if had_snapshot else None,
                    user_id,
                    runs,
                    gateway_id=services.gateway_route_lifecycle.gateway_id,
                    can_be_held=can_be_held,
                    before_own_key_read=before_own_key_read,
                )
            ):
                # An own-key price miss preserves the request's public eligibility
                # and options snapshot, even when the refreshed list adds a model.
                self._own_key_public, _ = await refresh_stored_catalog(
                    session, catalogs, provider_id
                )
            self._public[provider_id] = snapshot
        return self

    async def _prime_own_key_listings(
        self,
        session: AsyncSession,
        catalogs: ModelCatalogService,
        snapshot: ModelCatalog | None,
        user_id: str,
        runs: Sequence[JobSubmitRequest | RunGroupLaunchRequest],
        *,
        gateway_id: str,
        can_be_held: bool,
        before_own_key_read: Callable[[], Awaitable[bool]] | None,
    ) -> bool:
        """Read each selected account once and report a public price miss."""
        refresh_own_key_price = False
        for run in runs:
            if run.credential_id is None or run.gateway != "litellm":
                continue
            credential = await session.get(UserCredential, run.credential_id)
            if (
                credential is None
                or credential.user_id != user_id
                or credential.kind is not CredentialKind.API_KEY
                or credential_health(credential) not in RUNNABLE_HEALTH
            ):
                continue
            targets = [
                ModelTarget(target.harness, target.provider_model_id)
                for target in run.targets or ()
            ]
            row = _byok_launch_row(targets, credential.provider, via_gateway=True)
            named = {target.provider_model_id for target in targets} or set(
                run.models or ()
            )
            if row is None or row.upstream is None or len(named) != 1:
                continue
            model = own_key_model(row, next(iter(named)))
            if model is None:
                continue
            model_id = model.removeprefix(f"{row.harbor_model_prefix}/")
            missing_public_price = (
                snapshot is not None
                and not refresh_own_key_price
                and row.upstream.openrouter_namespace is not None
                and _borrowed_price_is_missing(
                    catalogs.openrouter_price_for(row.id, model_id, snapshot),
                    can_be_held=can_be_held,
                )
            )
            ref = credential_ref(credential)
            key = (row.id, ref)
            if key not in self._own_key_listings:
                if before_own_key_read is not None:
                    if not await before_own_key_read():
                        return False
                    before_own_key_read = None
                if isinstance(run, JobSubmitRequest):
                    active = await _active_subject_job(
                        session,
                        submitted_by=user_id,
                        task_id=run.task_id,
                        revision_id=run.expected_revision_id,
                    )
                    route = active.gateway_route if active is not None else None
                    if route is not None and _can_reuse_own_key_quote(
                        route, credential, gateway_id=gateway_id, model=model
                    ):
                        # Prime a missing public price in case this job ends
                        # before the lock. A successful refresh serves later
                        # replays from storage. With a fresh price, main and this
                        # path each list once under the lock for a successor.
                        if missing_public_price:
                            refresh_own_key_price = True
                        continue
                # Preflight has only read rows. Release the connection before I/O.
                await session.commit()
                self._own_key_listings[key] = await catalogs.own_key_listing(
                    row.id,
                    credential=ref,
                    freshness=FreshnessRequirement.ADMISSION_FRESH,
                )
            if missing_public_price and catalogs.own_key_price_needs_openrouter(
                row.id, self._own_key_listings[key], model_id
            ):
                refresh_own_key_price = True
        return refresh_own_key_price

    def own_key_listing(
        self, provider_id: str, ref: ModelCredentialRef
    ) -> ModelCatalog | None:
        """Reuse the listing for children admitted on the same credential."""
        return self._own_key_listings.get((provider_id, ref))

    def keep_own_key_listing(
        self, provider_id: str, ref: ModelCredentialRef, listing: ModelCatalog
    ) -> None:
        """Keep a listing pricing read, so option admission does not list it again."""
        self._own_key_listings.setdefault((provider_id, ref), listing)

    def own_key_unreadable(self, credential_id: UUID) -> bool:
        """Whether this admission already failed to list *credential_id*'s models."""
        return credential_id in self._own_key_unreadable

    def keep_own_key_unreadable(self, credential_id: UUID) -> None:
        """Remember a failed listing, so a batch's later slots do not wait on it."""
        self._own_key_unreadable.add(credential_id)

    async def own_key_public_catalog(
        self, session: AsyncSession, catalogs: ModelCatalogService
    ) -> ModelCatalog:
        """Read the public evidence selected for own-key pricing by this admission."""
        if self._own_key_public is not None:
            return self._own_key_public
        return await self.catalog(session, catalogs, OPENROUTER_PROVIDER_ID)

    async def catalog(
        self,
        session: AsyncSession,
        catalogs: ModelCatalogService,
        provider_id: str,
        *,
        credential: ModelCredentialRef | None = None,
        freshness: FreshnessRequirement = FreshnessRequirement.ADMISSION_FRESH,
    ) -> ModelCatalog:
        """A stored public list as primed, else its row, else fetched live once and not
        stored (a display read after a failed fetch takes the row at any age)."""
        from ge_api.services.platform_catalogs import admission_snapshot

        if provider_id not in _public_stored_ids(catalogs):
            return await catalogs.catalog(
                provider_id, credential=credential, freshness=freshness
            )
        # Review (PR 2570: the live fetch holds a connection) does not hold: plugin runs
        # and Harbor checks reach here unprimed, their transaction already open from
        # earlier reads. On a miss each check fetches once inside it, as main did at
        # b853bed68b, and a separate session would take a second connection.
        if provider_id not in self._public:
            self._public[provider_id] = await admission_snapshot(
                session, provider_id
            ) or await catalogs.catalog(
                provider_id, freshness=FreshnessRequirement.ADMISSION_FRESH
            )
        # Review (PR 2570: re-check the day limit partway through; a row read per child
        # job) does not hold: one request's jobs admit against the one list it read, as
        # they share their models, and main also read the display row once per job.
        snapshot = self._public[provider_id]
        if freshness is FreshnessRequirement.DISPLAY_ALLOW_STALE and (
            snapshot.freshness is CatalogFreshness.UNAVAILABLE or not snapshot.models
        ):
            # This reads the stored row and makes no live request, so the frozen
            # reasoning default keeps its row at any age, as before ticket 37. Review
            # (c1eed801bb, b8b4217785: this read goes live) does not hold: each API
            # service reads its row; the CLI's has none and asks again, as on a failure.
            return await catalogs.catalog(provider_id, freshness=freshness)
        return snapshot

    async def digests(
        self, session: AsyncSession, harness_versions: Mapping[str, str]
    ) -> dict[str, str]:
        """`release_digests`, read once per distinct set of pinned versions."""
        key = tuple(sorted(harness_versions.items()))
        if key not in self._digests:
            self._digests[key] = await release_digests(session, harness_versions)
        return dict(self._digests[key])

    async def stored(
        self, session: AsyncSession, *, user_id: str
    ) -> list[UserCredential]:
        """`list_credentials`, read once per user, for the exact-target pick."""
        if user_id not in self._stored:
            self._stored[user_id] = await list_credentials(session, user_id=user_id)
        return list(self._stored[user_id])

    async def select(
        self,
        session: AsyncSession,
        *,
        user_id: str,
        agents: Sequence[str],
        agent_credential_id: UUID | None = None,
        judge_credential_id: UUID | None = None,
        task_default_judge: bool = False,
    ) -> dict[CredentialRole, UserCredential]:
        """`select_credentials_for_job`, run once per distinct input, so a launch
        that names no credential lists the stored ones once, not once per job."""
        key = (
            user_id,
            tuple(agents),
            agent_credential_id,
            judge_credential_id,
            task_default_judge,
        )
        if key not in self._selected:
            self._selected[key] = await select_credentials_for_job(
                session,
                user_id=user_id,
                agents=agents,
                agent_credential_id=agent_credential_id,
                judge_credential_id=judge_credential_id,
                task_default_judge=task_default_judge,
            )
        return dict(self._selected[key])

    async def __call__(
        self,
        session: AsyncSession,
        *,
        models: Sequence[str] | None,
        selected: Mapping[CredentialRole, UserCredential],
        catalogs: Sequence[CredentialModelCatalog],
        service: ModelCatalogService | None = None,
        agents: Sequence[str] = (),
        harness_versions: Mapping[str, str] | None = None,
        by_id: bool = False,
    ) -> dict[str, ModelCatalog]:
        """`validate_models_for_selected_credential`, run once per distinct input."""
        key = (
            tuple(models or ()),
            tuple(
                sorted((role.value, c.credential_id) for role, c in selected.items())
            ),
            tuple(agents),
            tuple(sorted((harness_versions or {}).items())),
            by_id,
        )
        if key not in self._served:
            self._served[key] = await validate_models_for_selected_credential(
                session,
                models=models,
                selected=selected,
                catalogs=catalogs,
                service=service,
                agents=agents,
                harness_versions=harness_versions,
                admission=self,
                by_id=by_id,
            )
        return dict(self._served[key])


async def _listed_for_admission(
    session: AsyncSession,
    row: ModelProvider,
    credential: UserCredential,
    *,
    version: str | None,
) -> ModelCatalog:
    """The launching credential's group's stored list at `version`; a missing or failed
    list is refused naming the CLI, version and credential, and no listing is queued."""
    try:
        catalog = await user_listed_catalog(session, row, credential, version=version)
    except ListingVersionRefused as exc:
        raise JobSubmissionRefused(str(exc)) from exc
    if catalog.freshness is CatalogFreshness.FRESH:
        return catalog
    what = f"{catalog.endpoint} models for credential {credential.label!r}"
    if catalog.reason is CatalogUnavailableReason.LISTING:
        raise ModelListUnread(
            f"{what} are being listed on the main VM; retry shortly", catalog.reason
        )
    reason = catalog.reason.value if catalog.reason is not None else "unavailable"
    raise ModelListUnread(f"{what} are unavailable ({reason})", catalog.reason)


def endpoint_option_kwargs(
    agent: str, options: Mapping[str, Any], model: CatalogModel | None
) -> dict[str, str | int | bool]:
    """Check an explicit pick against the listing for its owned deployment."""
    if model is None or model.provider is None:
        raise JobSubmissionRefused(_MISSING_ENDPOINT_MODEL)
    return launch_option_kwargs(
        None,
        agent=agent,
        agent_options=options,
        gateway_provider=model.provider,
        catalog_models=(model,),
    )


async def gateway_option_models(
    catalogs: ModelCatalogService | None,
    agent: str,
    gateway_model: str,
    *,
    session: AsyncSession,
    model_effort: str | None = None,
    admission: ModelAdmission | None = None,
    credential: ModelCredentialRef | None = None,
) -> tuple[CatalogModel, ...]:
    """The routed model's fresh catalog rows a gateway route admits launch options
    against; an own-key route with no fresh public list reads its *credential*'s."""
    gateway_provider, _, _ = gateway_model.partition("/")
    try:
        gateway_options = user_facing_launch_options(agent)
    except LaunchOptionRefused as exc:
        raise JobSubmissionRefused(str(exc)) from exc
    except (ImportError, ValueError) as exc:
        raise JobSubmissionRefused(
            f"launch options are unavailable for {agent}"
        ) from exc
    if (
        not any(
            gateway_provider in option.gateway_providers for option in gateway_options
        )
        or catalogs is None
        or model_effort is not None
    ):
        raise JobSubmissionRefused("this gateway route does not accept launch options")
    admission = admission or ModelAdmission()
    gateway_catalog = await admission.catalog(session, catalogs, gateway_provider)
    if (
        credential is not None
        and gateway_catalog.freshness is not CatalogFreshness.FRESH
    ):
        # Reuse the listing that priced this route (`admit_own_key_price`).
        gateway_catalog = admission.own_key_listing(
            gateway_provider, credential
        ) or await catalogs.own_key_listing(
            gateway_provider,
            credential=credential,
            freshness=FreshnessRequirement.ADMISSION_FRESH,
        )
    if gateway_catalog.freshness is not CatalogFreshness.FRESH:
        raise JobSubmissionRefused(
            "Gateway capabilities are unavailable; refresh the model catalog"
        )
    served = tuple(
        model
        for model in gateway_catalog.models
        if model.harbor_model_name == gateway_model and model.available
    )
    if not served:
        raise JobSubmissionRefused("the selected gateway model is no longer offered")
    return served


class LaunchOptionAdmission(StrEnum):
    """How `launch_option_kwargs` admits a catalog-bound option's value."""

    #: The submit path: `catalog_models` (possibly empty for a runtime-default
    #: model) narrows a bound option; no rows refuse a passthrough option.
    CURRENT = "current"
    #: An exact target carries no catalog rows here, so a bound option is refused.
    EXACT_TARGET = "exact_target"
    #: Harbor Checks re-admits a saved native pick already validated when saved.
    SAVED_PICK = "saved_pick"


def launch_option_kwargs(
    row: ModelProvider | None,
    *,
    agent: str,
    agent_options: Mapping[str, Any],
    model_effort: str | None = None,
    admission: LaunchOptionAdmission = LaunchOptionAdmission.CURRENT,
    catalog_models: Sequence[CatalogModel] = (),
    gateway_provider: str | None = None,
) -> dict[str, str | int | bool]:
    """Harbor ``agents[].kwargs`` admitted against the agent's declared launch
    options; ``model_effort`` aliases the row's effort kwarg for one release."""
    if admission is not LaunchOptionAdmission.CURRENT and catalog_models:
        raise ValueError("only the current-catalog admission carries catalog_models")
    options: dict[str, Any] = dict(agent_options)
    if agent == TEAM_AGENT_NAME:
        if model_effort is not None:
            raise JobSubmissionRefused(f"{agent} does not accept a model effort")
        try:
            return admit_team_agent_kwargs(options)
        except ValueError as exc:
            raise JobSubmissionRefused(str(exc)) from exc
    if model_effort is not None:
        if row is None or row.effort_agent_kwarg is None:
            raise JobSubmissionRefused(f"{agent} does not accept a model effort")
        if options.get(row.effort_agent_kwarg, model_effort) != model_effort:
            raise JobSubmissionRefused("model_effort disagrees with agent_options")
        options[row.effort_agent_kwarg] = model_effort
    if not options:
        return {}
    catalog_choices: Mapping[str, Sequence[Scalar]] | None = None
    if catalog_models:
        # Every fanned-out model must offer a bound value; no entries means none.
        catalog_choices = catalog_choices_for(catalog_models)
    elif admission is LaunchOptionAdmission.EXACT_TARGET:
        # An exact target carries no catalog row here: a bound option has no
        # measured catalog values to admit against, so it is refused (PR 387 r3).
        catalog_choices = {CATALOG_EFFORTS: [], CATALOG_CONTEXT_WINDOWS: []}
    try:
        if (
            catalog_choices is None
            and admission is LaunchOptionAdmission.CURRENT
            and _names_a_passthrough_option(agent, options)
        ):
            # Its only vocabulary is the picked model's catalog values, and no catalog
            # model is in hand.
            catalog_choices = {CATALOG_EFFORTS: [], CATALOG_CONTEXT_WINDOWS: []}
        return admit_launch_options(
            agent,
            options,
            catalog_choices=catalog_choices,
            gateway_provider=gateway_provider,
        )
    except LaunchOptionRefused as exc:
        raise JobSubmissionRefused(str(exc)) from exc
    except (ImportError, ValueError) as exc:
        # A Harbor import or descriptor failure is a refusal, not a 500.
        raise JobSubmissionRefused(
            f"launch options are unavailable for {agent}"
        ) from exc


def _names_a_passthrough_option(agent: str, options: Mapping[str, Any]) -> bool:
    """Whether `options` sets a catalog-bound option that has no static vocabulary."""
    return any(
        option.name in options and option.catalog_field and not option.choices
        for option in user_facing_launch_options(agent)
    )


def _effort_option(
    agent: str, gateway_provider: str | None = None
) -> LaunchOption | None:
    """The launch option naming `agent`'s level on this route; None when its CLI
    cannot be told one there, which leaves nothing to choose."""
    # Only a class the roster loaded is asked, so a failed Harbor factory is retried at
    # the roster's bounded rate. Review finding shown invalid: a failed factory import
    # returned None here before this bound too, and no custom agent declares a level, so
    # skipping fallback rows changes no refusal (PR 1779).
    loaded = next(
        (row for row in native_agent_definitions() if row.name == agent), None
    )
    if loaded is None or loaded.error is not None or loaded.discovery_fallback:
        return None
    try:
        return effort_option(agent, gateway_provider)
    except (ImportError, ValueError):
        return None


def _how_to_name_a_level(alone: bool) -> str:
    """What a refusal for a missing level tells the caller; launch options fit one agent
    and one model, so a wider launch has to be split before it can name one."""
    if alone:
        return "pick one of the levels it lists"
    return "a level applies to one agent and one model per job, so split the launch"


def _refuse_a_level_beside_a_kept_default(
    agents: Sequence[str], agent_kwargs: Mapping[str, object]
) -> None:
    """A launch keeping a round's default effort sends no level, or it would store one
    and miss the round it replays."""
    for agent in agents:
        if reasoning_effort_kwarg(agent) in agent_kwargs:
            raise JobSubmissionRefused(
                f"{agent} keeps the round's default effort, so it names no level"
            )


def _refuse_a_tiered_model_without_effort(
    catalogs: ModelCatalogService | None,
    served_by_provider: Mapping[str, ModelCatalog],
    agents: Sequence[str],
    models: Sequence[str],
    agent_kwargs: Mapping[str, object],
) -> None:
    """A CLI that lists levels, or a model listed with tiers, runs only at a level the
    launch names, whichever credential it uses; leaving it to the CLI is refused."""
    if catalogs is None:
        return
    for agent in agents:
        row = catalogs.provider_for_harness(agent)
        served = served_by_provider.get(row.id) if row is not None else None
        needing = sorted(
            model.harbor_model_name
            for model in (served.models if served is not None else ())
            if model.efforts and model.harbor_model_name in models
        )
        if needing and row is not None and row.effort_required and len(models) > 1:
            # Launch options fit one model, so a matrix names each tier in its slug
            slugs = ", ".join(f"{name}-<tier>" for name in needing)
            raise JobSubmissionRefused(
                f"{agent} takes a reasoning effort for one model per job; "
                f"for several, name each tier in the slug ({slugs})"
            )
        option = _effort_option(agent)
        if option is None or option.name in agent_kwargs:
            continue
        # A CLI's own list of levels fits any model; a bound one only a model's tiers.
        if option.catalog_field is None or needing:
            named = f" for {', '.join(needing)}" if needing else ""
            # submit_task_job's options check takes a level only for one agent with at
            # most one model (one exact target is one of each), whatever the CLI's list.
            advice = _how_to_name_a_level(len(agents) == 1 and len(models) <= 1)
            raise EffortUnnamed(f"{agent} needs a reasoning effort{named}; {advice}")


def _direct_target_without_effort(
    route: ModelRoute, agent_kwargs: Mapping[str, object]
) -> ModelRouteTarget | None:
    """The first direct target whose CLI could take a tier its model lists, when the
    launch named no level; the route's own fresh catalog supplied those tiers."""
    for target in route.targets:
        option = _effort_option(target.harness, "openrouter")
        if option is None or option.name in agent_kwargs:
            continue
        if takes_a_tier(option, target.efforts):
            return target
    return None


async def _refuse_a_gateway_tier_without_effort(
    catalogs: ModelCatalogService | None,
    agents: Sequence[str],
    gateway_model: str,
    agent_kwargs: Mapping[str, object],
    *,
    session: AsyncSession,
    admission: ModelAdmission,
) -> None:
    """The same rule on a gateway route whose CLI can pass a level; the route's catalog,
    read once on first need, says whether the model lists tiers the CLI can take."""
    if catalogs is None:
        return
    provider, _, _ = gateway_model.partition("/")
    catalog: ModelCatalog | None = None
    for agent in agents:
        option = _effort_option(agent, provider)
        if option is None or option.name in agent_kwargs:
            continue
        if catalog is None:
            catalog = await admission.catalog(session, catalogs, provider)
        # A stale catalog cannot say the model lists tiers, so it refuses nothing.
        if catalog.freshness is not CatalogFreshness.FRESH:
            continue
        if any(
            takes_a_tier(option, model.efforts)
            for model in catalog.models
            if model.harbor_model_name == gateway_model and model.available
        ):
            # A gateway job names one exact model (its intent refuses more), so the
            # options check turns on the agents alone.
            raise JobSubmissionRefused(
                f"{agent} needs a reasoning effort for {gateway_model}; "
                f"{_how_to_name_a_level(len(agents) == 1)}"
            )


def _catalog_rows_for(
    service: ModelCatalogService, agent: str, credential: UserCredential
) -> tuple[ModelProvider, ...]:
    """The provider rows whose catalogs vouch for `agent` under this credential:
    its harness row, else the harness-less credential-path rows (191)."""
    row = service.provider_for_harness(agent)
    if row is not None and row.credential_provider is credential.provider:
        return (row,)
    return tuple(
        candidate
        for candidate in service.providers_for(ModelSurface.RUN)
        if candidate.harness is None
        and candidate.credential_provider is credential.provider
        and credential.kind in candidate.credential_kinds
    )


async def active_task_job(
    session: AsyncSession, *, submitted_by: str | None, task_id: UUID
) -> JobSubmission | None:
    """Resolve one active ordinary run for an exact task."""
    active = list(
        await session.scalars(
            sa.select(JobSubmission)
            .where(
                JobSubmission.kind == HARBOR_RUN_KIND,
                JobSubmission.submitted_by == submitted_by,
                JobSubmission.task_id == task_id,
                ~sa.exists().where(
                    RunGroupAttemptExecution.job_id == JobSubmission.job_id
                ),
                # Another judge's grading counts for nothing, so it blocks nothing.
                JobSubmission.replaces_grade,
                JobSubmission.status.in_((RunStatus.PENDING, RunStatus.RUNNING)),
            )
            .order_by(JobSubmission.submitted_at.desc(), JobSubmission.job_id.desc())
            .limit(2)
        )
    )
    if len(active) > 1:
        raise ActiveJobInvariantError(
            "multiple active jobs exist for this principal and task"
        )
    return active[0] if active else None


async def active_draft_job(
    session: AsyncSession, *, submitted_by: str | None, revision_id: UUID
) -> JobSubmission | None:
    """Resolve one active ordinary run for an exact authoring revision."""
    active = list(
        await session.scalars(
            sa.select(JobSubmission)
            .join(DraftRevisionRun, DraftRevisionRun.job_id == JobSubmission.job_id)
            .where(
                JobSubmission.kind == HARBOR_RUN_KIND,
                JobSubmission.submitted_by == submitted_by,
                DraftRevisionRun.revision_id == revision_id,
                JobSubmission.status.in_((RunStatus.PENDING, RunStatus.RUNNING)),
            )
            .order_by(JobSubmission.submitted_at.desc(), JobSubmission.job_id.desc())
            .limit(2)
        )
    )
    if len(active) > 1:
        raise ActiveJobInvariantError(
            "multiple active jobs exist for this principal and draft revision"
        )
    return active[0] if active else None


async def _active_subject_job(
    session: AsyncSession,
    *,
    submitted_by: str | None,
    task_id: UUID | None,
    revision_id: UUID | None,
) -> JobSubmission | None:
    """Read the caller's active standalone launch for the requested task or draft."""
    if task_id is not None:
        return await active_task_job(
            session, submitted_by=submitted_by, task_id=task_id
        )
    return await active_draft_job(
        session, submitted_by=submitted_by, revision_id=cast(UUID, revision_id)
    )


async def _lock_submission_scope(
    session: AsyncSession, *, submitted_by: str | None, task_id: UUID
) -> None:
    """Serialize one principal/task launch intent for this transaction."""
    scope = json.dumps(
        ["platform-run", submitted_by, str(task_id)], separators=(",", ":")
    )
    await session.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
        {"scope": scope},
    )


def _fanout_config(
    config: Mapping[str, Any],
    *,
    gateway_model: str | None = None,
    upstream_model: str | None = None,
) -> dict[str, Any]:
    """Normalize derived gateway details out of duplicate-request intent.
    `n_concurrent_trials` is a lane reservation the worker stamps at claim
    time (415 finding 3), not routing intent a duplicate POST restates."""
    normalized = {
        key: value
        for key, value in config.items()
        if key
        not in (
            "gateway_channel",
            "gateway_compaction",
            "n_concurrent_trials",
            CREDENTIAL_RUN_SECONDS_CONFIG_KEY,
            # Follows from the contract in `team_execution`, which is compared.
            TEAM_OPERATOR_CONFIG_KEY,
        )
    }
    if gateway_model is None or upstream_model is None:
        return normalized
    agents = normalized.get("agents")
    if not isinstance(agents, list):
        return normalized
    normalized["agents"] = [
        {
            **agent,
            "model_name": upstream_model,
        }
        if isinstance(agent, dict)
        and isinstance(agent.get("model_name"), str)
        and (
            agent["model_name"] == gateway_model
            or agent["model_name"].endswith(f"/{gateway_model}")
        )
        else agent
        for agent in agents
    ]
    return normalized


def _frozen_harness_versions(config: Mapping[str, Any]) -> dict[str, str]:
    """Harness -> release pinned in a stored job config's ``agents[].kwargs``."""
    frozen: dict[str, str] = {}
    for entry in config.get("agents") or []:
        pinned = pinned_version(str(entry.get("name")), entry.get("kwargs"))
        if pinned is not None:
            frozen[entry["name"]] = pinned
    return frozen


def _sandbox_matches(active: JobSubmission, requested: dict[str, Any]) -> bool:
    """Whether a replay's sandbox is the active job's; while it waits on a publish, the
    replay may add image references the job lacks but not change one it froze."""
    stored = dict(active.environment_kwargs or {})
    wanted = dict(requested)
    if active.wait_reason == "image_publish":
        frozen = stored.pop("images", {})
        added = wanted.pop("images", {})
        if any(added.get(ref) != digest for ref, digest in frozen.items()):
            return False
    return stored == wanted


def _incompatible_active_fields(
    active: JobSubmission,
    *,
    config: dict[str, Any],
    environment: str,
    estimated_usd: float,
    max_attempts: int,
    litellm_key: str | None,
    bindings: dict[CredentialRole, UUID],
    env_rows: list[Any],
    model_route: ModelRoute | None,
    gateway_route_identity: tuple[object, ...] | None = None,
    gateway_secret_ref: str | None = None,
    gateway_route_fanout: tuple[str, str] | None = None,
    environment_kwargs: dict[str, Any] | None = None,
    active_team_lineup: tuple[Any, ...] | None = None,
    team_lineup: tuple[Any, ...] | None = None,
) -> list[str]:
    """The intent fields on which a replay differs from *active*; empty when none."""
    fields: list[str] = []
    active_gateway_fanout = (
        (active.gateway_route.model, active.gateway_route.upstream_model)
        if active.gateway_route is not None
        and active.gateway_route.upstream_model is not None
        else None
    )
    active_fanout = _fanout_config(
        active.harbor_job_config,
        gateway_model=(active_gateway_fanout or (None, None))[0],
        upstream_model=(active_gateway_fanout or (None, None))[1],
    )
    fresh_fanout = _fanout_config(
        config,
        gateway_model=(gateway_route_fanout or (None, None))[0],
        upstream_model=(gateway_route_fanout or (None, None))[1],
    )
    # Campaign replays return their group before job submission; standalone
    # active-job comparisons do not need a special case for held pledges.
    if active_fanout != fresh_fanout:
        fields.append("agents/models/task fanout")
    if active_team_lineup != team_lineup:
        fields.append("team lineup")
    if active.environment != environment:
        fields.append("environment")
    if not _sandbox_matches(
        active,
        stored_sandbox_kwargs(environment, environment_kwargs),
    ):
        fields.append("sandbox")
    own_key = active.gateway_route is not None and active.gateway_route.is_byok
    estimate_changed = (
        not same_stored_estimate(active.estimated_usd, estimated_usd)
        if own_key
        else active.estimated_usd != estimated_usd
    )
    if estimate_changed and (active.model_route is None or model_route is None):
        fields.append("estimated_usd")
    if active.max_attempts != max_attempts:
        fields.append("max_attempts")
    if active.litellm_key != litellm_key:
        fields.append("litellm_key")
    active_gateway_identity = (
        (
            active.gateway_route.gateway_id,
            active.gateway_route.entry_model,
            active.gateway_route.judge_model,
            active.gateway_route.model_quantization,
            active.gateway_route.judge_model_quantization,
            active.gateway_route.credential_id,
            active.gateway_route.upstream_model,
            active.gateway_route.model_sampling or None,
            active.gateway_route.judge_model_sampling or None,
            _compacting_window(
                active.gateway_route.model_context_length,
                active.gateway_route.compaction,
            ),
            active.gateway_route.judge_model_context_length,
            configuration_settings(active.gateway_route.model_load_settings),
            tuple(sorted(active.harbor_job_config.get("gateway_compaction") or ())),
        )
        if active.gateway_route is not None
        else None
    )
    if active_gateway_identity != gateway_route_identity:
        fields.append("gateway_route")
    # An edited key cannot launch a pending route; an activated one runs on the key
    # it registered, and routes before 466 carry None.
    route = active.gateway_route
    admitted = route and route.token_id is None and route.credential_secret_ref
    if admitted and gateway_secret_ref is not None and admitted != gateway_secret_ref:
        fields.append("gateway_key")
    active_bindings = {row.role: row.credential_id for row in active.credentials}
    if active_bindings != bindings:
        fields.append("credential_ids")
    active_env = {row.name: row.value for row in active.env}
    requested_env = {row.name: row.value for row in env_rows}
    if active_env != requested_env:
        fields.append("env")
    active_route = active.model_route
    if (active_route is None) != (model_route is None):
        fields.append("model_route")
    elif active_route is not None and model_route is not None:
        # A duplicate request is the caller's stable intent, not a request to
        # replace an already-active job with a newly observed catalog snapshot.
        # Price, freshness, endpoint, and derived estimate are immutable facts of
        # the active route, but they are not fields the caller chose.
        active_identity = (
            active_route.gateway_kind,
            active_route.provider,
            active_route.credential_id,
            active_route.credential_source,
            tuple(
                (
                    target.ordinal,
                    target.harness_name,
                    target.provider_model_id,
                    target.harbor_model_name,
                )
                for target in active_route.targets
            ),
        )
        requested_identity = (
            model_route.gateway_kind,
            model_route.provider,
            model_route.credential_id,
            model_route.credential_source,
            tuple(
                (
                    target.ordinal,
                    target.harness,
                    target.provider_model_id,
                    target.harbor_model_name,
                )
                for target in model_route.targets
            ),
        )
        if active_identity != requested_identity:
            fields.append("model_route")
    return fields


def estimate_task_job_usd(
    *,
    agents: list[str],
    models: list[str] | None,
    n_attempts: int,
    tokens_per_trial: int,
    usd_per_million_tokens: float,
) -> float:
    """Return a transparent estimate from Harbor's actual fan-out.

    We do not yet have task/model history (ticket 110), so every trial uses one
    blended token count and rate. It is crude, but unlike a caller-chosen zero
    it scales with the work Harbor will create: agents x models x attempts.
    """
    model_count = len(models) if models else 1
    metered_agent_count = sum(agent not in ZERO_COST_NATIVE_AGENTS for agent in agents)
    trial_count = metered_agent_count * model_count * n_attempts
    return round(
        trial_count * tokens_per_trial * usd_per_million_tokens / 1_000_000,
        6,
    )


async def request_job_cancellation(session: AsyncSession, job: JobSubmission) -> None:
    """Record cancellation intent without stealing cleanup from the worker.

    The worker then signals and proves shutdown, destroys materialised
    credential files, and acknowledges the lease for both pending and launched
    work. Marking it cancelled here would make that cleanup unreachable after
    an API crash.
    """
    if job.status in (RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED):
        return
    # Commit intent as the entire API-side operation. A recovering worker sees
    # the request and cannot reclaim it into ordinary launchable work.
    job.cancel_requested_at = job.cancel_requested_at or datetime.now(UTC)
    await session.commit()
    # Runner signalling belongs exclusively to the worker cancellation lane.
    # Keeping it out of the request path makes acceptance bounded by one short
    # database transaction and avoids tying an HTTP connection to local PID or
    # filesystem latency. The durable marker is the worker's wake-up signal.


def task_job_config(
    task: Task | DraftRunSubject,
    *,
    agents: list[str],
    models: list[str] | None = None,
    targets: Sequence[ModelTarget] | None = None,
    n_attempts: int = 1,
    direct_proxy: bool = False,
    gateway_channel: GatewayChannel | None = None,
    gateway_compaction: Mapping[str, CompactionSetting] | None = None,
    agent_kwargs: Mapping[str, Any] | None = None,
    harness_versions: Mapping[str, str] | None = None,
    release_digests: Mapping[str, str] | None = None,
    continuation: ContinuationPlan | None = None,
    model_sampling: SamplingValues | None = None,
    skill_overlay: Mapping[str, Any] | None = None,
    team_environment_kwargs: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The Harbor `JobConfig` for one task, as a plain dict.

    Mirrors `gate_job_config` down to the omissions: `job_name` and `jobs_dir`
    are absent because `LocalHarborRunner` pins both, and setting them here
    would be a second place the output path is decided.

    **The model is a field on the agent, not a fan-out list beside it.**
    `JobConfig` has `agents`, `datasets` and `tasks` and no `models`
    (`harbor/models/job/config.py`), so a top-level `models` key is *ignored* --
    pydantic drops unknown fields rather than rejecting them, which means
    asking for a model this way is a no-op that reports success. Ticket 015
    found it the expensive way: a run submitted with `--model claude-sonnet-5`
    came back with `agent_info.model_info = null`, having quietly used whatever
    the agent's CLI defaults to. The model lives on `AgentConfig.model_name`,
    and agents x models is expanded here into one agent entry per pair --
    exactly what Harbor's own CLI does with `-a` and `-m`
    (`harbor/cli/jobs.py`, `if model_names is not None`). Fanning out is still
    Harbor's: what we hand it is the matrix, not a loop.

    Models are omitted entirely when empty rather than sent as `null` per
    agent. `nop` and `oracle` drive no model at all.

    The path is the materialised one, which does not exist yet. That is
    deliberate: it is a pure function of the archive digest, so the config is
    complete at enqueue time and the worker rebuilds the bytes at claim time.

    `gateway_channel` (233b): the route this submit proved, frozen beside `agents`

    so a runner never re-derives it; Harbor drops the unknown key.

    `gateway_compaction`: each agent's own compaction setting by agent name, frozen
    the same way; the launch fills its blanks for that agent's entry only.
    """
    entries = _agent_entries(agents, models, targets, direct_proxy=direct_proxy)
    if agent_kwargs:
        # `agents[].kwargs` is Harbor's own shape; the runner keeps it beside
        # the admitted route (agent model effort, 2026-09-14).
        for entry in entries:
            entry["kwargs"] = dict(agent_kwargs)
    for entry in entries:
        mapped = continuation.kwargs.get(entry["name"]) if continuation else None
        if mapped:
            entry.setdefault("kwargs", {}).update(mapped)
        # An agent that sends its own sampling is handed the run's instead.
        sampling = run_sampling_kwargs(entry["name"], model_sampling)
        if sampling:
            entry.setdefault("kwargs", {}).update(sampling)
        version = (harness_versions or {}).get(entry["name"])
        release = harness_release(entry["name"])
        if version is not None and release is not None:
            # Harbor's installer reads the pinned CLI release from its own kwarg.
            entry.setdefault("kwargs", {})[release.version_kwarg] = version
            digests = (release_digests or {}).get(entry["name"])
            if release.digests_kwarg is not None and digests is not None:
                entry["kwargs"][release.digests_kwarg] = digests
    if skill_overlay is not None:
        # Harbor injects each folder in place of the image's skill of that name.
        for entry in entries:
            entry["skills"] = overlay_skills(skill_overlay)
    config: dict[str, Any] = {
        "n_attempts": n_attempts,
        "agents": entries,
        "tasks": [{"path": task_reference(task.archive_digest or "")}],
    }
    if skill_overlay is not None:
        config[SKILL_OVERLAY_CONFIG_KEY] = dict(skill_overlay)
    if gateway_channel is not None:
        config["gateway_channel"] = gateway_channel.as_mapping()
    if gateway_compaction:
        config["gateway_compaction"] = {
            name: setting.as_mapping() for name, setting in gateway_compaction.items()
        }
    if continuation is not None and (record := continuation.record()) is not None:
        config[CONTINUATION_CONFIG_KEY] = record
    if team_environment_kwargs:
        config["environment"] = {"kwargs": dict(team_environment_kwargs)}
    return config


async def hosted_team_images(
    storage: ObjectStorage,
    task: Task | DraftRunSubject,
    team: TeamExecutionDescriptor,
    selected: dict[str, str],
    *,
    trusted_runtime: bool = False,
) -> dict[str, str]:
    """Check the frozen Batch images for a hosted attempt without submitting it."""
    from ge_api.services.bundles import team_bundle_images
    from ge_api.services.run_admission import source_build_admitted

    require_stored_archive(task)
    assert task.archive_digest is not None
    if not source_build_admitted(task.state, trusted_runtime):
        raise JobSubmissionRefused(
            "hosted team source build requires an admitted version"
        )
    try:
        return await team_bundle_images(storage, task.archive_digest, team, selected)
    except ImageSourceError as exc:
        raise JobSubmissionRefused(f"hosted team source image approval: {exc}") from exc


def source_build_environment(
    environment: str, environment_kwargs: dict[str, Any] | None
) -> dict[str, Any] | None:
    """The config `environment` that carries a docker job's source-built images, which
    `JobSubmission.environment_kwargs` reads back; None on every other lane."""
    source_images = (environment_kwargs or {}).get("source_build_images")
    if environment == "docker" and source_images is not None:
        return {"type": "docker", "kwargs": {"source_build_images": source_images}}
    return None


def sandbox_columns(environment_kwargs: dict[str, Any] | None) -> dict[str, Any]:
    """The `job_submissions.sandbox_*` columns for one admitted sandbox shape, which
    `JobSubmission.environment_kwargs` turns back into the lane's kwargs."""
    kwargs = environment_kwargs or {}
    resources = kwargs.get("resources") or {}
    return {
        "sandbox_project_id": kwargs.get("project_id"),
        "sandbox_region": kwargs.get("region"),
        "sandbox_machine_type": kwargs.get("machine_type"),
        "sandbox_provisioning_model": kwargs.get("provisioning_model"),
        "sandbox_vcpus": resources.get("vcpus"),
        "sandbox_memory_mib": resources.get("memory_mib"),
        "sandbox_disk_gib": resources.get("disk_gib") or kwargs.get("disk_gb"),
        "sandbox_images": [
            JobSandboxImage(reference=reference, registry_reference=registry)
            for reference, registry in sorted((kwargs.get("images") or {}).items())
        ],
        "sandbox_gpus": JobSandboxGpu.rows(kwargs.get("gpus")),
        "sandbox_graded_in_place": bool(kwargs.get(GRADED_IN_PLACE)),
    }


def stored_sandbox_kwargs(
    environment: str, environment_kwargs: dict[str, Any] | None
) -> dict[str, Any]:
    """*environment_kwargs* as a row stores and rebuilds them, so a replay compares
    what was persisted (an empty `images` map is stored as no rows)."""
    row = JobSubmission(
        environment=environment,
        harbor_job_config={"environment": {"kwargs": environment_kwargs or {}}},
        **sandbox_columns(environment_kwargs),
    )
    return row.environment_kwargs


def launch_judge_env(
    env: dict[str, str] | None, *, judge_credential_id: UUID | None, gateway_on: bool
) -> dict[str, str] | None:
    """A launch's env with its judge's default effort and saved-key route, refused when
    that route needs a gateway this deployment does not run."""
    env = _judge_key_through_gateway(
        with_default_judge_effort(env),
        judge_credential_id=judge_credential_id,
        gateway_on=gateway_on,
    )
    # Only the switch: `freeze_judge_route` refuses an own-key judge at launch when
    # there is no gateway.
    if own_key_judge_row((env or {}).get("REWARDKIT_JUDGE", "")) and not gateway_on:
        raise JobSubmissionRefused(OWN_KEY_JUDGE_REFUSAL)
    return env


async def require_judge_keys(
    session: AsyncSession,
    subjects: Sequence[Task | DraftRunSubject],
    submitted_by: str,
    judge_selector: str | None,
    judge_key: UserCredential | None,
) -> None:
    """Refuse a judge key any subject may not expose or that cannot serve its judge."""
    if (
        subjects
        and judge_key is not None
        and is_raw_judge_credential(judge_key, judge_selector)
    ):
        admitted = await subjects_admit_raw_judge(session, subjects, submitted_by)
        if not all(admitted) and (
            refusal := raw_judge_credential_refusal(
                judge_key, judge_selector, admitted=False
            )
        ):
            raise JobSubmissionRefused(refusal)
    if own_key_judge_row(judge_selector or ""):
        # Refused here, so a wrong key does not wait for the launch to fail.
        refusal = (
            f"REWARDKIT_JUDGE={judge_selector} needs a judge credential"
            if judge_key is None
            else _judge_credential_refusal(judge_selector, judge_key)
        )
        if refusal is not None:
            raise JobSubmissionRefused(refusal)


async def require_judge_key(
    session: AsyncSession,
    subject: Task | DraftRunSubject,
    submitted_by: str,
    judge_selector: str | None,
    judge_key: UserCredential | None,
    *,
    raw_judge_admitted: Callable[[], Awaitable[bool]] | None = None,
) -> None:
    """Refuse a judge key this subject may not expose or that cannot serve its judge."""
    if judge_key is not None and is_raw_judge_credential(judge_key, judge_selector):
        admitted = (
            await raw_judge_admitted()
            if raw_judge_admitted is not None
            else await _subject_admits_raw_judge(session, subject, submitted_by)
        )
        if refusal := raw_judge_credential_refusal(
            judge_key, judge_selector, admitted=admitted
        ):
            raise JobSubmissionRefused(refusal)
    if own_key_judge_row(judge_selector or ""):
        # Refused here, so a wrong key does not wait for the launch to fail.
        refusal = (
            f"REWARDKIT_JUDGE={judge_selector} needs a judge credential"
            if judge_key is None
            else _judge_credential_refusal(judge_selector, judge_key)
        )
        if refusal is not None:
            raise JobSubmissionRefused(refusal)


def submission_hold(
    environment: str, *, image_publish_workflow_id: str | None, preflight_pending: bool
) -> dict[str, str | None]:
    """The wait a new job starts under, and the message shown while it holds."""
    return {
        "wait_reason": (
            "image_publish"
            if image_publish_workflow_id is not None
            else "sandbox_preflight"
            if preflight_pending
            else "runner_image"
            if environment in RUNNER_IMAGE_LANES
            else None
        ),
        "last_error": (
            f"waiting for image publish {image_publish_workflow_id}"
            if image_publish_workflow_id is not None
            else None
        ),
    }


async def _named_judge_credential(
    session: AsyncSession,
    *,
    credential_id: UUID,
    user_id: str,
    task_default_judge: bool,
) -> UserCredential:
    """The judge credential a route names by id, refused by the same check
    role selection uses, so no path admits one a judge cannot run on."""
    try:
        return await assert_usable_for_run(
            session,
            credential_id=credential_id,
            user_id=user_id,
            role=CredentialRole.JUDGE,
            task_default_judge=task_default_judge,
        )
    except CredentialUnusable as exc:
        raise JobSubmissionRefused(str(exc)) from exc


async def submit_task_job(
    session: AsyncSession,
    task: Task | DraftRunSubject,
    *,
    meter: CostMeter,
    model_catalogs: Sequence[CredentialModelCatalog],
    agents: list[str],
    models: list[str] | None = None,
    targets: Sequence[ModelTarget] | None = None,
    model_gateway: ModelGateway | None = None,
    catalogs: ModelCatalogService | None = None,
    n_attempts: int = 1,
    submitted_by: str | None = None,
    organization_id: UUID | None = None,
    estimated_usd: float | None = None,
    estimated_tokens_per_trial: int = DEFAULT_JOB_ESTIMATED_TOKENS_PER_TRIAL,
    blended_usd_per_million_tokens: float = (
        DEFAULT_JOB_BLENDED_USD_PER_MILLION_TOKENS
    ),
    environment: str = "docker",
    environment_kwargs: dict[str, Any] | None = None,
    max_attempts: int = 3,
    litellm_key: str | None = None,
    platform_gateway: GatewayRouteLifecycle | None = None,
    gateway_lifecycle: GatewayRouteLifecycle | None = None,
    harness_registry: HarnessRegistryView | None = None,
    credential_id: UUID | None = None,
    judge_credential_id: UUID | None = None,
    credential_preflight: CredentialPreflight | None = None,
    model_admission: ModelAdmission | None = None,
    env: dict[str, str] | None = None,
    run_group_id: UUID | None = None,
    cheaperinference_byok_enabled: bool = False,
    model_effort: str | None = None,
    # Replay a round recorded at the CLI's default without an effort level.
    keeps_default_effort: bool = False,
    agent_options: Mapping[str, Any] | None = None,
    image_publish_workflow_id: str | None = None,
    image_publish_plan: ImagePublishPlan | None = None,
    sandbox_preflight_pending: bool = False,
    harness_versions: Mapping[str, str] | None = None,
    picked_harnesses: Collection[str] | None = None,
    may_spend_owner_keys: bool,
    # Only the task decides whether to continue until budget.
    task_continuation: TaskContinuation | None = None,
    compaction: Mapping[str, bool] | None = None,
    skill_overlay: Mapping[str, Any] | None = None,
    team: TeamLaunchConfig | None = None,
    start_sh: Mapping[str, Any] | None = None,
    flush: bool = True,
    # True when its group already ran the prepaid gate once for every child.
    balance_checked: bool = False,
    # Optional lazy batch lookup when a group validates many tasks together.
    raw_judge_admitted: Callable[[], Awaitable[bool]] | None = None,
) -> JobSubmission:
    """Queue one Harbor run against one stored task version.
    Start a planned image publish after replay and spend checks."""
    require_stored_archive(task)
    normalized_targets = tuple(targets or ())
    if normalized_targets and (agents or models):
        raise JobSubmissionRefused(
            "exact targets cannot be combined with agents or models"
        )
    if normalized_targets and estimated_usd is not None:
        raise JobSubmissionRefused(
            "exact targets use the server price snapshot estimate"
        )
    selection: ModelSelection | None = None
    if normalized_targets:
        try:
            selection = ModelSelection(
                targets=normalized_targets,
                attempts=n_attempts,
                token_bound=estimated_tokens_per_trial,
            )
        except ValueError as exc:
            raise JobSubmissionRefused(str(exc)) from exc
        normalized_targets = selection.targets
    # Review 2026-11-10: defaulting before the own-key rewrite is safe; every rewrite
    # keeps its row and level selector, and the stored row is checked after it. Regrades
    # and added judges get the default in `regrade_env`, and a run group's env snapshot
    # is read from these child jobs.
    env = launch_judge_env(
        env,
        judge_credential_id=judge_credential_id,
        gateway_on=cheaperinference_byok_enabled,
    )
    require_launch_judge(
        task,
        requires_judge=(
            isinstance(task_continuation, TaskContinuation)
            and task_continuation.requires_judge
        ),
        env=env,
        judge_credential_id=judge_credential_id,
        graded_in_place=bool(
            start_sh is not None and (environment_kwargs or {}).get(GRADED_IN_PLACE)
        ),
    )
    judge_selector = (env or {}).get("REWARDKIT_JUDGE")
    task_default_judge = names_no_judge_selector(env)
    named_aliases = {
        value
        for value in (
            *(target.provider_model_id for target in normalized_targets),
            *(models or ()),
            (judge_selector or "").removeprefix("openai/"),
        )
        if is_self_hosted_alias(value)
    }
    self_hosted_facts = (
        await owned_alias_facts(
            session,
            user_id=submitted_by,
            aliases=named_aliases,
            hold_sampling=True,
        )
        if submitted_by is not None and named_aliases
        else {}
    )
    job_id = uuid4()
    gateway_intent = None
    selected_key = (
        await session.get(UserCredential, credential_id)
        if credential_id is not None
        else None
    )
    key_provider = selected_key.provider if selected_key is not None else None
    redirected = False
    if (
        platform_gateway is None
        and gateway_lifecycle is not None
        and cheaperinference_byok_enabled
        and harness_registry is not None
        and catalogs is not None
        and submitted_by is not None
        and (
            redirect_model := _own_key_gateway_model(
                normalized_targets,
                selected_key,
                harness_registry,
                submitted_by=submitted_by,
                model_effort=model_effort,
                agent_options=agent_options,
            )
        )
        and await _gateway_lists_the_options(
            session,
            catalogs,
            {target.harness for target in normalized_targets},
            redirect_model,
            agent_options,
            model_admission,
        )
    ):
        # 1610: only the gateway records which provider served a CLI's calls.
        platform_gateway = gateway_lifecycle
        redirected = True
    proxy_targets: tuple[ModelTarget, ...] = ()
    if selected_key is not None and selected_key.kind is CredentialKind.API_PROXY:
        # Older cards sent the proxy as an exact gateway target.
        platform_gateway = None
        if normalized_targets:
            agents = list(
                dict.fromkeys(target.harness for target in normalized_targets)
            )
            models = list(
                dict.fromkeys(target.provider_model_id for target in normalized_targets)
            )
            proxy_targets, normalized_targets = normalized_targets, ()
        byok_row = None
    else:
        byok_row = _byok_launch_row(
            normalized_targets, key_provider, via_gateway=platform_gateway is not None
        )
    byok_selected = credential_id is not None and byok_row is not None
    if byok_selected and not cheaperinference_byok_enabled:
        assert byok_row is not None
        raise JobSubmissionRefused(
            f"{provider_display_name(byok_row.credential_provider)} "
            "user-funded routing is not enabled"
        )
    replay_active: JobSubmission | None = None
    admission = model_admission or ModelAdmission()
    if (
        byok_selected
        and cheaperinference_byok_enabled
        and run_group_id is None
        and submitted_by is not None
    ):
        replay_active = await _active_subject_job(
            session,
            submitted_by=submitted_by,
            task_id=task.task_id,
            revision_id=getattr(task, "draft_revision_id", None),
        )
    if (
        byok_selected
        and cheaperinference_byok_enabled
        and platform_gateway is not None
        and harness_registry is not None
        and catalogs is not None
        and submitted_by is not None
        and credential_id is not None
    ):
        try:
            gateway_intent = await _litellm_byok_intent(
                session,
                platform_gateway,
                harness_registry,
                catalogs,
                job_id=job_id,
                submitted_by=submitted_by,
                credential_id=credential_id,
                targets=normalized_targets,
                agents=agents,
                models=models,
                self_hosted=self_hosted_facts,
                judge_selector=judge_selector,
                judge_credential_id=judge_credential_id,
                admission=model_admission,
                replay_route=(
                    replay_active.gateway_route if replay_active is not None else None
                ),
                agent_options=agent_options,
            )
        except JobSubmissionRefused:
            if not redirected:
                raise
    if redirected and gateway_intent is not None and submitted_by is not None:
        # Kept in this module: the redirect's facts are registry data
        # (provider_support.py) and its sibling launch routes already submit from
        # here, so a split would scatter one launch decision across files.
        redirect_agents = list(dict.fromkeys(t.harness for t in normalized_targets))
        _base_usd, redirect_usd, _judge_usd = _launch_estimate_usd(
            gateway_intent,
            agents=redirect_agents,
            models=models,
            caller_estimated_usd=estimated_usd,
            n_attempts=n_attempts,
            tokens_per_trial=estimated_tokens_per_trial,
            blended_usd_per_million_tokens=blended_usd_per_million_tokens,
            trial_count=n_attempts * len(normalized_targets),
            judge_selector=judge_selector,
        )
        direct_replay = (
            replay_active is not None and replay_active.gateway_route is None
        )
        gateway_replay = (
            replay_active is not None and replay_active.gateway_route is not None
        )
        if (
            direct_replay
            or gateway_intent.judge_model is not None
            or not (
                gateway_replay
                or (
                    await meter.check_ceiling(
                        user_id=submitted_by, estimated_usd=redirect_usd
                    )
                ).allowed
            )
        ):
            # Direct when a direct job replays, a gateway judge's refusal must stand
            # (TM-26), or the own-key quote including the request fee fails.
            gateway_intent = None
    if redirected and gateway_intent is None:
        # The redirect adds no refusal: what the own-key route would refuse runs direct.
        platform_gateway = None
        byok_row = _byok_launch_row(normalized_targets, key_provider, via_gateway=False)
        byok_selected = credential_id is not None and byok_row is not None
    if gateway_intent is None:
        gateway_intent = _platform_gateway_intent(
            platform_gateway,
            registry=harness_registry,
            targets=normalized_targets,
            agents=agents,
            models=models,
            submitted_by=submitted_by,
            credential_id=credential_id,
            litellm_key=litellm_key,
            self_hosted=self_hosted_facts,
            judge_selector=judge_selector,
            judge_credential_id=judge_credential_id,
            agent_options=agent_options,
        )
    if (
        not may_spend_owner_keys
        and gateway_intent is not None
        and spends_owner_keys(
            gateway_intent.credential_id is not None,
            gateway_intent.deployment_alias or gateway_intent.plan.gateway_model,
            gateway_intent.judge_model,
        )
    ):
        raise JobSubmissionRefused(OWNER_KEYS_SPEND_REFUSAL)
    if gateway_intent is not None:
        # After the spend check: only a launch that may use the route reads its catalog.
        gateway_intent = await _with_catalog_facts(
            gateway_intent, catalogs, session=session, admission=admission
        )
        if not _is_team_agents(agents):
            gateway_intent = _with_compaction(
                gateway_intent,
                _gateway_harnesses(agents, normalized_targets, agent_options),
                compaction,
            )
    gateway_model = gateway_intent.plan.gateway_model if gateway_intent else None
    effective_agents = (
        list(dict.fromkeys(target.harness for target in normalized_targets))
        if normalized_targets
        else agents
    )
    launch_targets = proxy_targets or normalized_targets
    credential_run_seconds = _declared_run_seconds(
        task_continuation,
        _lead_waves(n_attempts, launch_targets, effective_agents, models),
    )
    if not effective_agents:
        raise JobSubmissionRefused("a job needs at least one agent to run")
    if normalized_targets and (
        submitted_by is None or (platform_gateway is None and model_gateway is None)
    ):
        raise JobSubmissionRefused(
            "exact model targets require a submitter and model gateway"
        )
    trial_count = n_attempts * (len(launch_targets) or len(effective_agents))
    base_estimated_usd, estimated_usd, additional_estimated_usd = _launch_estimate_usd(
        gateway_intent,
        agents=effective_agents,
        models=models,
        proxy_targets=proxy_targets,
        caller_estimated_usd=estimated_usd,
        n_attempts=n_attempts,
        tokens_per_trial=estimated_tokens_per_trial,
        blended_usd_per_million_tokens=blended_usd_per_million_tokens,
        trial_count=trial_count,
        judge_selector=judge_selector,
    )
    if _is_team_agents(effective_agents):
        per_trial_budget = (
            team.budget_usd
            if team is not None and team.budget_usd is not None
            else DEFAULT_TEAM_BUDGET_USD
        )
        # Review finding (count the models too) shown invalid: a team launch runs one
        # model; the gateway intent refuses a second, and off the gateway no credential
        # maps to `team-agent`, so any named model is refused.
        team_budget_total = per_trial_budget * trial_count
        base_estimated_usd = max(base_estimated_usd, team_budget_total)
        estimated_usd = max(estimated_usd, team_budget_total + additional_estimated_usd)
    bindings: dict[CredentialRole, UUID] = {}
    selected: dict[CredentialRole, UserCredential] = {}
    if submitted_by is None and (credential_id or judge_credential_id):
        # Silently dropping it was the invisible BYO-to-platform downgrade the
        # worker's own guard exists to stop -- and dropping it here meant that
        # guard could never fire, because the binding never reached the row.
        # A credential is scoped to a user, so this is unresolvable rather than
        # unprivileged.
        raise JobSubmissionRefused(
            "a job naming a credential must name a submitter to scope it to"
        )
    try:
        env_rows = build_job_env(env)
    except JobEnvRefused as exc:
        raise JobSubmissionRefused(str(exc)) from exc

    if submitted_by is not None:
        if normalized_targets and platform_gateway is None:
            if credential_id is not None:
                credential = await read_credential(
                    session, credential_id=credential_id, user_id=submitted_by
                )
                candidates = [credential]
            else:
                stored = (
                    await model_admission.stored(session, user_id=submitted_by)
                    if model_admission is not None
                    else await list_credentials(session, user_id=submitted_by)
                )
                candidates = [
                    credential
                    for credential in stored
                    if credential.provider is CredentialProvider.OPENROUTER
                ]
            runnable = [
                credential
                for credential in candidates
                if credential.provider is CredentialProvider.OPENROUTER
                and credential_health(credential) in RUNNABLE_HEALTH
            ]
            if len(runnable) != 1:
                raise JobSubmissionRefused(
                    "exact OpenRouter targets require one exact runnable "
                    "OpenRouter credential"
                )
            selected[CredentialRole.AGENT] = runnable[0]
            if judge_credential_id is not None:
                selected[CredentialRole.JUDGE] = await _named_judge_credential(
                    session,
                    credential_id=judge_credential_id,
                    user_id=submitted_by,
                    task_default_judge=task_default_judge,
                )
        elif gateway_model is None:
            select = (
                model_admission.select
                if model_admission is not None
                else select_credentials_for_job
            )
            selected = await select(
                session,
                user_id=submitted_by,
                agents=effective_agents,
                agent_credential_id=credential_id,
                judge_credential_id=judge_credential_id,
                task_default_judge=task_default_judge,
            )
        elif judge_credential_id is not None:
            selected[CredentialRole.JUDGE] = await _named_judge_credential(
                session,
                credential_id=judge_credential_id,
                user_id=submitted_by,
                task_default_judge=task_default_judge,
            )
        bindings = {role: c.credential_id for role, c in selected.items()}
        await require_judge_key(
            session,
            task,
            submitted_by,
            judge_selector,
            selected.get(CredentialRole.JUDGE),
            raw_judge_admitted=raw_judge_admitted,
        )
        if credential_preflight is not None:
            # Probe what selection picked, not only what the caller named (166).
            await credential_preflight(
                list(bindings.values()),
                run_seconds=credential_run_seconds,
            )
    served_by_provider: dict[str, ModelCatalog] = {}
    if gateway_model is None:
        served_by_provider = await admission(
            session,
            models=models,
            selected=selected,
            catalogs=model_catalogs,
            service=catalogs,
            agents=effective_agents,
            harness_versions=harness_versions,
        )
    agent_kwargs: dict[str, str | int | bool] = {}
    has_options = model_effort is not None or bool(agent_options)
    if (
        has_options
        and len(normalized_targets) != 1
        and (len(effective_agents) != 1 or len(models or []) > 1)
    ):
        raise JobSubmissionRefused(
            "launch options apply to one agent with at most one model, "
            "or one exact target"
        )
    if (
        agent_options
        and model_effort is None
        and gateway_intent is not None
        and gateway_intent.endpoint_model is not None
        and effective_agents[0] != TEAM_AGENT_NAME
    ):
        agent_kwargs = endpoint_option_kwargs(
            effective_agents[0], agent_options, gateway_intent.endpoint_model
        )
    elif has_options:
        option_row = (
            catalogs.provider_for_harness(effective_agents[0])
            if catalogs is not None
            else None
        )
        served_row = (
            served_by_provider.get(option_row.id) if option_row is not None else None
        )
        served_models = served_row.models if served_row is not None else ()
        gateway_provider = None
        # Review finding (require the inner CLI's effort) shown invalid: `team-agent`
        # admits no effort option, so there is no level a team launch could name.
        if gateway_model is not None and effective_agents[0] != TEAM_AGENT_NAME:
            gateway_provider, _, _ = gateway_model.partition("/")
            own_key = (
                gateway_intent.credential_id
                if gateway_intent is not None and submitted_by is not None
                else None
            )
            served_models = await gateway_option_models(
                catalogs,
                effective_agents[0],
                gateway_model,
                session=session,
                model_effort=model_effort,
                admission=admission,
                credential=credential_ref(
                    await read_credential(
                        session, credential_id=own_key, user_id=submitted_by
                    )
                )
                if own_key is not None and submitted_by is not None
                else None,
            )
        agent_kwargs = launch_option_kwargs(
            option_row,
            agent=effective_agents[0],
            agent_options=agent_options or {},
            model_effort=model_effort,
            catalog_models=[
                model
                for model in served_models
                if gateway_provider is not None
                or model.harbor_model_name in (models or ())
            ],
            gateway_provider=gateway_provider,
            admission=(
                LaunchOptionAdmission.EXACT_TARGET
                if normalized_targets and gateway_model is None
                else LaunchOptionAdmission.CURRENT
            ),
        )

    # Review finding shown invalid: any API caller may set the flag, as the owner chose
    # (2026-11-11 rules box): only old default rounds need it, the launcher never sends
    # it, and a run naming no level is what the round it fills ran.
    if keeps_default_effort:
        _refuse_a_level_beside_a_kept_default(effective_agents, agent_kwargs)
    elif gateway_model is None:
        _refuse_a_tiered_model_without_effort(
            catalogs, served_by_provider, effective_agents, models or (), agent_kwargs
        )
    else:
        await _refuse_a_gateway_tier_without_effort(
            catalogs,
            effective_agents,
            gateway_model,
            agent_kwargs,
            session=session,
            admission=admission,
        )

    prepared_route: ModelRoute | None = None
    route_admission: tuple[UserCredential, str] | None = None
    if normalized_targets and platform_gateway is None:
        route_credential = selected.get(CredentialRole.AGENT)
        if route_credential is None:
            raise JobSubmissionRefused(
                "exact model targets require one exact runnable agent credential"
            )
        assert submitted_by is not None and model_gateway is not None
        assert selection is not None
        admitted_ref = route_credential.secret_ref
        try:
            ceiling = await meter.ceiling_for(submitted_by)
            spent_usd = await meter.total_spend(user_id=submitted_by)
            prepared_route = await model_gateway.prepare_run(
                selection,
                ModelCredentialRef(
                    credential_id=route_credential.credential_id,
                    owner_id=route_credential.user_id,
                    provider=route_credential.provider,
                    kind=route_credential.kind,
                    secret_ref=route_credential.secret_ref,
                    health=credential_health(route_credential),
                    source=credential_source_for(route_credential.kind),
                ),
                ceiling,
                spent_usd=spent_usd,
            )
        except ValueError as exc:
            raise JobSubmissionRefused(str(exc)) from exc
        await session.refresh(route_credential)
        if (
            credential_health(route_credential) not in RUNNABLE_HEALTH
            or route_credential.provider is not prepared_route.provider
            or route_credential.secret_ref != admitted_ref
        ):
            await _abandon_prepared_route(model_gateway, prepared_route)
            raise JobSubmissionRefused(
                "OpenRouter credential became unusable during route preparation"
            )
        missing_level = (
            None
            if keeps_default_effort
            else _direct_target_without_effort(prepared_route, agent_kwargs)
        )
        if missing_level is not None:
            await _abandon_prepared_route(model_gateway, prepared_route)
            several = "" if len(prepared_route.targets) == 1 else ", one target per job"
            raise JobSubmissionRefused(
                f"{missing_level.harness} needs a reasoning effort for "
                f"{missing_level.harbor_model_name}; a direct OpenRouter target "
                f"cannot carry one, so launch it through the gateway{several}"
            )
        route_admission = (route_credential, admitted_ref)
        normalized_targets = tuple(
            ModelTarget(target.harness, target.provider_model_id)
            for target in prepared_route.targets
        )
        estimated_usd = float(prepared_route.total_estimated_usd)

    draft_revision_id = getattr(task, "draft_revision_id", None)
    subject_id = task.task_id or draft_revision_id
    assert subject_id is not None
    if draft_revision_id is not None and submitted_by is None:
        await _abandon_prepared_route(model_gateway, prepared_route)
        raise JobSubmissionRefused("draft runs require an authenticated owner")
    try:
        if run_group_id is None:
            await _lock_submission_scope(
                session, submitted_by=submitted_by, task_id=subject_id
            )
        # Only priced routes hold admission to enqueue. A native job resolves its key
        # at launch by design, so an edit while it is queued has the same effect as one
        # before enqueue; a lock here would only move that moment.
        if route_admission is not None:
            await _hold_route_admission(session, *route_admission)
        if byok_selected and credential_id is not None:
            await lock_credential_admission_scope(
                session, credential_id=credential_id, shared=True
            )
            route_credential = await read_credential(
                session,
                credential_id=credential_id,
                user_id=cast(str, submitted_by),
            )
            await session.refresh(route_credential)
            if (
                credential_gateway_provider(route_credential) is None
                or credential_health(route_credential) not in RUNNABLE_HEALTH
                or (
                    gateway_intent is not None
                    and gateway_intent.credential_secret_ref is not None
                    and route_credential.secret_ref
                    != gateway_intent.credential_secret_ref
                )
            ):
                raise JobSubmissionRefused(
                    f"{provider_display_name(route_credential.provider)} "
                    "credential became unusable before enqueue"
                )
        if draft_revision_id is not None:
            assert submitted_by is not None
            draft_subject = cast(DraftRunSubject, task)
            await _lock_current_draft_revision(
                session,
                draft_id=draft_subject.draft_id,
                revision_id=draft_revision_id,
                submitted_by=submitted_by,
            )
    except BaseException:
        await _abandon_prepared_route(model_gateway, prepared_route)
        raise
    active = None
    if run_group_id is None:
        active = await _active_subject_job(
            session,
            submitted_by=submitted_by,
            task_id=task.task_id,
            revision_id=draft_revision_id,
        )
    if (
        (replay_active.job_id if replay_active is not None else None)
        != (active.job_id if active is not None else None)
        and byok_selected
        and platform_gateway is not None
        and harness_registry is not None
        and catalogs is not None
        and submitted_by is not None
        and credential_id is not None
    ):
        # The optimistic replay lookup ran before the submission lock. If that
        # job terminalized while we waited, its permanent deployment alias can
        # never identify this new job. Rehydrate from the active row observed
        # under the lock, or mint a fresh job-scoped intent when none remains.
        gateway_intent = await _litellm_byok_intent(
            session,
            platform_gateway,
            harness_registry,
            catalogs,
            job_id=job_id,
            submitted_by=submitted_by,
            credential_id=credential_id,
            targets=normalized_targets,
            agents=agents,
            models=models,
            self_hosted=self_hosted_facts,
            judge_selector=judge_selector,
            judge_credential_id=judge_credential_id,
            admission=model_admission,
            replay_route=active.gateway_route if active is not None else None,
            agent_options=agent_options,
        )
        assert gateway_intent is not None
        gateway_model = gateway_intent.plan.gateway_model
        estimated_usd = (
            _with_user_gateway_budget(
                base_estimated_usd,
                gateway_intent,
                estimated_tokens_per_trial=estimated_tokens_per_trial,
                trial_count=trial_count,
            )
            + additional_estimated_usd
        )
    if active is not None and picked_harnesses is not None:
        # A replay's unpicked default is the release its active job froze.
        harness_versions = {
            **_frozen_harness_versions(active.harbor_job_config),
            **{
                h: v
                for h, v in (harness_versions or {}).items()
                if h in picked_harnesses
            },
        }
    try:
        read_digests = (
            model_admission.digests if model_admission is not None else release_digests
        )
        digests = await read_digests(session, harness_versions or {})
    except HarnessVersionRefused as exc:
        raise JobSubmissionRefused(str(exc)) from exc
    launched_agents = effective_agents if gateway_model is not None else agents
    is_team_launch = _is_team_agents(launched_agents)
    config = task_job_config(
        task,
        agents=launched_agents,
        models=[gateway_intent.plan.harbor_model] if gateway_intent else models,
        targets=None
        if gateway_model is not None
        else proxy_targets or normalized_targets,
        direct_proxy=bool(proxy_targets),
        n_attempts=n_attempts,
        gateway_channel=gateway_intent.plan.channel if gateway_intent else None,
        # Frozen only for an agent the route applies compaction to; off sends nothing.
        gateway_compaction=(
            {}
            if is_team_launch
            else {
                harness: setting
                for harness in (gateway_intent.compaction if gateway_intent else ())
                if (setting := compaction_setting_for(harness)) is not None
            }
        ),
        agent_kwargs=agent_kwargs,
        model_sampling=gateway_intent.model_sampling if gateway_intent else None,
        harness_versions=harness_versions,
        release_digests=digests,
        continuation=plan_continuation(
            task_continuation,
            [target.harness for target in proxy_targets or normalized_targets]
            or launched_agents,
        ),
        skill_overlay=skill_overlay,
        team_environment_kwargs=(
            team.as_env_kwargs() if team is not None and is_team_launch else None
        ),
    )
    # Review finding declined: Harbor's JobConfig ignores extra fields; the worker
    # reads this submit-time duration before passing the config to either runner.
    config[CREDENTIAL_RUN_SECONDS_CONFIG_KEY] = credential_run_seconds
    if start_sh is not None:
        config[START_SH_KEY] = dict(start_sh)
    if (
        model_admission is not None
        and model_admission.can_be_held
        and gateway_intent is not None
        and gateway_intent.credential_id is not None
    ):
        config[OWN_KEY_BUDGET_CONFIG_KEY] = {
            "base_estimated_usd": base_estimated_usd,
            "estimated_tokens": estimated_tokens_per_trial * trial_count,
            "additional_estimated_usd": additional_estimated_usd,
            "trial_count": trial_count,
        }
    if (
        source := source_build_environment(environment, environment_kwargs)
    ) is not None:
        existing_env = config.get("environment")
        if isinstance(existing_env, dict) and isinstance(
            existing_env.get("kwargs"), dict
        ):
            config["environment"] = {
                **existing_env,
                **source,
                "kwargs": {**existing_env["kwargs"], **source["kwargs"]},
            }
        else:
            config["environment"] = source
    if active is not None:
        active_team_lineup = None
        if runs_team(active.harbor_job_config):
            # Lazy: that module imports this one. A team job is never this launch's.
            from ge_api.services.team_submission import _active_lineup

            active_team_lineup = await _active_lineup(session, active.job_id, {})
        incompatible = _incompatible_active_fields(
            active,
            config=config,
            environment=environment,
            estimated_usd=estimated_usd,
            max_attempts=max_attempts,
            litellm_key=litellm_key,
            bindings=bindings,
            env_rows=env_rows,
            model_route=prepared_route,
            gateway_route_identity=(
                gateway_intent.identity if gateway_intent is not None else None
            ),
            gateway_secret_ref=(
                gateway_intent.credential_secret_ref
                if gateway_intent is not None
                else None
            ),
            gateway_route_fanout=(
                (gateway_intent.plan.gateway_model, gateway_intent.upstream_model)
                if gateway_intent is not None
                and gateway_intent.upstream_model is not None
                else None
            ),
            environment_kwargs=environment_kwargs,
            active_team_lineup=active_team_lineup,
        )
        if prepared_route is not None:
            # Release the transaction-scoped advisory lock before adapter cleanup;
            # a future gateway may do external cleanup behind ``finish_run``.
            await session.commit()
            await _abandon_prepared_route(model_gateway, prepared_route)
        if incompatible:
            raise JobSubmissionRefused(
                "active job has incompatible intent: " + ", ".join(incompatible)
            )
        await _save_legacy_replay_price(session, active, gateway_intent)
        return active

    if gateway_intent is not None and not math.isfinite(estimated_usd):
        raise JobSubmissionRefused("estimated spend must be finite")
    if prepared_route is None:
        await enforce_ceiling(meter, user_id=submitted_by, estimated_usd=estimated_usd)
    try:
        if not balance_checked:
            organization_id = await admit_launch(
                session, user_id=submitted_by, organization_id=organization_id
            )
        if image_publish_plan is not None:
            image_publish_workflow_id = await image_publish_plan.start()
    except BaseException:
        if prepared_route is not None:
            # As a failed insert below: roll back before the gateway cleanup.
            await session.rollback()
            await _abandon_prepared_route(model_gateway, prepared_route)
        raise

    route_row = _model_route_row(prepared_route) if prepared_route is not None else None

    job = JobSubmission(
        job_id=job_id,
        # Built before the insert so one flush persists the job and everything
        # hanging off it, and nothing lazy-loads a collection afterwards.
        credentials=[
            JobCredential(role=role, credential_id=bound)
            for role, bound in bindings.items()
        ],
        env=env_rows,
        model_route=route_row,
        gateway_route=(
            gateway_intent.route_row(job_id=job_id)
            if gateway_intent is not None
            else None
        ),
        kind=HARBOR_RUN_KIND,
        submitted_by=submitted_by,
        organization_id=organization_id,
        task_id=task.task_id,
        status=RunStatus.PENDING,
        environment=environment,
        **sandbox_columns(environment_kwargs),
        harbor_job_config=config,
        estimated_usd=estimated_usd,
        judge_estimated_usd=additional_estimated_usd,
        litellm_key=litellm_key,
        max_attempts=max_attempts,
        **submission_hold(
            environment,
            image_publish_workflow_id=image_publish_workflow_id,
            preflight_pending=sandbox_preflight_pending,
        ),
    )
    session.add(job)
    # A fan-out defers this flush. A priced route flushes so a failed insert rolls back
    # before cleanup, and a draft run does because nothing orders its row after the job.
    # Review finding shown invalid: an unflushed job loses nothing. Its id is made
    # here, no caller reads a server default before the flush, and RETURNING fills it.
    flush = flush or prepared_route is not None or draft_revision_id is not None
    try:
        if start_sh and start_sh.get("gateway_seats"):
            from ge_api.services.team_submission import freeze_launcher_seats

            await freeze_launcher_seats(
                session,
                job,
                lifecycle=gateway_lifecycle,
                catalogs=catalogs,
                admission=model_admission,
                own_keys=cheaperinference_byok_enabled,
            )
        if flush:
            await session.flush()
    except BaseException:
        # A failed flush leaves PostgreSQL's transaction aborted and its
        # advisory lock held. Roll back before gateway cleanup so no external
        # adapter call runs while a database lock remains held.
        await session.rollback()
        await _abandon_prepared_route(model_gateway, prepared_route)
        raise

    if draft_revision_id is not None:
        try:
            session.add(
                DraftRevisionRun(
                    job_id=job.job_id,
                    revision_id=draft_revision_id,
                    digest=task.digest,
                )
            )
            if flush:
                await session.flush()
        except BaseException:
            await session.rollback()
            await _abandon_prepared_route(model_gateway, prepared_route)
            raise

    logger.info(
        "queued job %s for task %s agents=%s credentials=%s",
        job.job_id,
        task.task_id,
        effective_agents,
        sorted(role.value for role in bindings),
    )
    return job


async def prepare_task_job(
    job: JobSubmission,
    *,
    storage: ObjectStorage,
    bundle_root: Path,
    task_bundle_root: Path | None = None,
) -> list[Path]:
    """Materialise managed tasks for this launch and cache its skills separately."""
    root = Path(bundle_root).resolve()
    materialised: list[Path] = []
    for entry in job.harbor_job_config.get("tasks") or []:
        raw = entry.get("path") if isinstance(entry, dict) else None
        if not isinstance(raw, str) or not raw:
            continue
        digest = managed_task_reference_digest(raw, root)
        if digest is None:
            continue
        materialised.append(
            await materialise_bundle(storage, digest, task_bundle_root or root)
        )
    # Skill overlays sit beside the bundles; `resolve_task_references` names them.
    for digest in skill_reference_digests(job.harbor_job_config):
        materialised.append(await materialise_bundle(storage, digest, root))
    return materialised
