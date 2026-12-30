"""Durable benchmark selection and run-group evidence (Ticket 154).

Outcome counts project normalized statuses; numeric metrics stay Harbor-owned.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Collection, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, TypeIs, cast
from uuid import UUID, uuid4

import sqlalchemy as sa
from pydantic import ValidationError
from sqlalchemy.dialects.postgresql import JSONB, aggregate_order_by, insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api import custom_benchmark_limits
from ge_api.db.base import uuid_array
from ge_api.db.batch_handle_sql import durable_batch_handle
from ge_api.db.session import (
    ask_at_commit,
    wake_dispatcher_on_commit,
)
from ge_api.db.tables import (
    BenchmarkMembershipSnapshot,
    CampaignTask,
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    CustomBenchmark,
    CustomBenchmarkTask,
    Dataset,
    DraftRevision,
    EnvironmentImage,
    Job,
    JobSubmission,
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptInitialJob,
    RunGroupAttemptSlot,
    RunGroupEnv,
    RunGroupJob,
    RunGroupPlacementDecision,
    RunGroupSampleOrdinal,
    RunGroupTarget,
    RunGroupTask,
    RunGroupTaskRevision,
    RunGroupTeamTargetSeat,
    Task,
    TaskDraft,
    TaskEnvironmentImage,
    Trial,
    TrialReward,
    TrialTeamMember,
    UserCredential,
)
from ge_api.schemas import (
    JudgeSelectorsRead,
    RunGroupAttemptsRead,
    RunGroupAutomaticRetryPolicy,
    RunGroupAutomaticRetryPolicyRead,
    RunGroupChildRead,
    RunGroupCohortMemberRead,
    RunGroupCohortRead,
    RunGroupComparisonFingerprintRead,
    RunGroupHarborAggregateRead,
    RunGroupLaunchRequest,
    RunGroupProgressRead,
    RunGroupQuotaPacedRead,
    RunGroupRead,
    RunGroupSeatRead,
    RunGroupStockoutMarkRead,
    RunGroupStockoutRead,
    RunGroupSubmitRequest,
    RunGroupSubsetSelection,
    RunGroupTargetRead,
    RunSkillOverlayRead,
    TrialOutcomeCountsRead,
    UnrecordedReasonCountRead,
    VoidTrialRead,
)
from ge_api.services.benchmark_access import (
    benchmark_evaluation_access,
    launches_as_member,
    organization_group,
    shared_group,
    slot_version_readable,
)
from ge_api.services.custom_benchmarks import (
    CustomBenchmarkConflict,
    CustomBenchmarkNotFound,
    load_launchable,
)
from ge_api.services.evaluation_config import reasoning_effort_kwarg, team_lineup
from ge_api.services.evaluation_config_lineage import (
    MEMBER_FACTS,
    member_seat_config_map,
    package_launch,
    self_hosted_setup,
)
from ge_api.services.group_trial_outcomes import (
    net_of_reruns,
    regraded_no_answers,
    regraded_refusals,
    regraded_unrecorded,
    void_trials_by_job,
)
from ge_api.services.human_review_bindings import (
    executed_review_snapshot,
    launch_review_bindings,
)
from ge_api.services.jobs import DraftRunSubject, judge_selectors_for_jobs
from ge_api.services.lock_order import lock_campaigns
from ge_api.services.owner_trust import start_sh_refusals_for_subjects
from ge_api.services.retained_job_metrics import PARTIAL_TRIAL_COST_KEY
from ge_api.services.retained_metrics import (
    combine_trial_summaries,
    retained_metrics_read,
)
from ge_api.services.run_group_failures import (
    ChildJobState,
    failed_execution,
    failure_trials,
)
from ge_api.services.run_group_lanes import start_sh_lane_refusal, team_lane_refusal
from ge_api.services.run_group_settlement import unsettled_group_ids
from ge_api.services.run_group_visibility import (
    _contributing_trial_ids,
    _group_list_audience,
    _hidden_job_group_ids,
    _hidden_shared_group_ids,
    _hidden_trial_ids,
    group_trial_data_readable_to,
    surviving_regrades,
    withhold_trial_derived_data,
)
from ge_api.services.runs import (
    retained_trial_cost_totals,
    skill_overlay_read,
    slot_agent_index,
)
from ge_api.services.sandbox_stage import (
    SandboxPhase,
    SandboxStage,
    earliest_phase_stage,
    run_group_phase_stage,
)
from ge_api.services.task_storage import task_storage_reachable
from ge_api.services.trial_policy import (
    authoritative_trial,
    complete_grade,
    counted_evidence,
    leaderboard_counted_trial,
    outcome_class,
)
from ge_api.services.visibility import runnable_to, visible_to
from ge_api.services.zone_stockouts import recent_zone_stockouts
from ge_cli_core.human_review import MachineResultRole
from ge_cli_core.models.model_shapes import is_self_hosted_model
from ge_cli_core.team import TEAM_HARNESS
from ge_core.bundle import bundle_entries, skill_reference_digests
from ge_core.comparison_fingerprint import (
    AttemptPolicy,
    BenchmarkIdentity,
    CanonicalValue,
    ComparisonFingerprint,
    ComparisonInputs,
    HarnessIdentity,
    JudgeIdentity,
    ModelIdentity,
    build_comparison_fingerprint,
)
from ge_core.config import RunnerEnvironment
from ge_core.gcp_batch.manifest import BatchPhase
from ge_core.gcp_batch.placement import STOCKOUT_TTL_SECONDS, UNKNOWN_METRIC
from ge_core.gcp_batch.start_sh import START_SH_KEY, literal_start_sh_args
from ge_core.harbor.attempt_outcome import (
    NO_ANSWER,
    REFUSAL,
    SCORE_REASON_KEY,
)
from ge_core.harbor.continuation import split_continuation_kwargs
from ge_core.harbor.harness_releases import harness_release, pinned_version
from ge_core.harbor.launch_options import (
    LaunchOptionRefused,
    provider_row_for_harness,
    spelled_scalar,
)
from ge_core.harbor.provider_support import (
    harness_is_credentialless,
    harness_takes_compaction,
)
from ge_core.harbor.sampling_kwargs import split_sampling_kwargs
from ge_core.harbor.trajectory_metrics import (
    RETAINED_METRICS_KEY,
    combine_summaries,
    complete_metrics,
    metric_number,
    with_recorded_job_cost,
)
from ge_core.layer_manifest import LayerEntry
from ge_core.models.credential import CredentialRole
from ge_core.models.load_settings import configuration_settings
from ge_core.models.market import CredentialSource
from ge_core.ports.identity import Principal
from ge_core.ports.runner import RunStatus
from ge_core.ports.storage import ObjectStorage

# `team_submission` builds its targets on this module's launch types.
if TYPE_CHECKING:
    from ge_api.services.team_submission import TeamTarget

_TERMINAL = {RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED}


class RunGroupRefused(RuntimeError):
    """A valid request that cannot preserve run-group identity."""


class RunGroupNotFound(RuntimeError):
    """A run group or publication the caller cannot see."""


def group_viewer_owns(group: RunGroup, principal: Principal | None) -> bool:
    """Whether *principal* submitted *group*, or is an admin on a shared one."""
    return principal is not None and (
        group.submitted_by == principal.user_id
        or (principal.is_admin and not group.owner_only)
    )


def can_read_run_group(
    group: RunGroup | None, principal: Principal
) -> TypeIs[RunGroup]:
    """A run group exists and its submitter, or an admin, is asking."""
    return group is not None and group_viewer_owns(group, principal)


async def can_see_run_group(
    session: AsyncSession, group: RunGroup, principal: Principal
) -> bool:
    """Whether *principal* may read *group*: its submitter, an admin or a benchmark
    share, the same rule `read_run_group` applies."""
    return group.group_id in await evidence_readable_group_ids(
        session, [group], principal
    )


async def evidence_readable_group_ids(
    session: AsyncSession, groups: Collection[RunGroup], principal: Principal
) -> set[UUID]:
    """Combine owner/operator access with one fresh lookup of benchmark grants."""
    return set(await _evidence_readable_groups(session, groups, principal))


async def _evidence_readable_groups(
    session: AsyncSession,
    groups: Collection[RunGroup],
    principal: Principal,
    *,
    trial_data: bool = False,
) -> dict[UUID, bool | None]:
    """Readable groups; with *trial_data* the grant lookup's own statement also says
    whether *principal* can open each shared group's trials (None: not asked)."""
    readable: dict[UUID, bool | None] = {
        group.group_id: None for group in groups if can_read_run_group(group, principal)
    }
    pending = {group.group_id for group in groups} - readable.keys()
    if pending:
        query = sa.select(RunGroup.group_id).where(
            RunGroup.group_id.in_(pending),
            sa.or_(shared_group(principal), organization_group(principal)),
        )
        if trial_data:
            rows = await session.execute(
                query.add_columns(group_trial_data_readable_to(principal))
            )
            readable.update(rows.tuples().all())
        else:
            readable.update(dict.fromkeys(await session.scalars(query)))
    return readable


class RunGroupCohortIneligible(RuntimeError):
    """A group lacks terminal receipt evidence required for cohort membership."""


@dataclass(frozen=True, slots=True)
class SelectedTask:
    """One member slot of a launch: ordinal, task, and any draft run in its place."""

    ordinal: int
    task: Task
    #: The caller's draft revision that runs in this member's slot, if any.
    draft: DraftRunSubject | None = None
    review_snapshot: dict[str, Any] | None = None
    machine_result_role: MachineResultRole = "task_score"

    @property
    def ran(self) -> Task | DraftRunSubject:
        """What this slot runs: the draft revision when one is mapped, else the task."""
        return self.draft if self.draft is not None else self.task


@dataclass(frozen=True, slots=True)
class TaskSelection:
    """Frozen task-source identity, selected slots and complete private membership."""

    source_digest: str
    tasks: tuple[SelectedTask, ...]
    total_task_count: int
    benchmark_snapshot: tuple[tuple[str, str], ...] | None = None


@dataclass(frozen=True, slots=True)
class PreparedRunGroup:
    group_id: UUID
    tasks: tuple[SelectedTask, ...]
    #: The frozen identity of the task source; None only for a replay.
    source_digest: str | None
    request_digest: str
    replayed: bool
    total_task_count: int
    benchmark_snapshot: tuple[tuple[str, str], ...] | None = None


@dataclass(frozen=True, slots=True)
class ExecutionSnapshot:
    """Resolved execution identity common to every child job."""

    targets: tuple[tuple[str, str | None], ...]
    credentials: tuple[tuple[CredentialRole, UUID], ...]
    env: tuple[tuple[str, str], ...]
    gateway: str | None
    n_attempts: int
    environment: str
    sandbox_project_id: str | None
    sandbox_region: str | None
    sandbox_machine_type: str | None
    sandbox_provisioning_model: str | None
    #: Harbor `agents[].kwargs` shared by every entry (reasoning effort); empty
    #: for historical groups so their fingerprints are unchanged.
    agent_kwargs: tuple[tuple[str, str], ...] = ()
    #: GCP Batch boot disk (415); None for historical groups, never fingerprinted.
    sandbox_disk_gb: int | None = None
    #: (harness, frozen CLI release) per pinned entry; empty for unpinned groups.
    harness_versions: tuple[tuple[str, str], ...] = ()
    #: The route's frozen sampling for the agent's model and a self-hosted judge;
    #: empty when none is set, so groups from before sampling keep their digests.
    model_sampling: tuple[tuple[str, float | int], ...] = ()
    judge_model_sampling: tuple[tuple[str, float | int], ...] = ()
    #: A route under the model's own name also freezes its build: quantization and
    #: load settings. Empty for every earlier route, so those digests are unchanged.
    model_build: tuple[tuple[str, str | int | tuple[str, ...]], ...] = ()
    #: The injected skill overlay's manifest digest; None runs the image's skills.
    skill_overlay: str | None = None
    #: A team group's cohort digest per target, and each lineup's seat key providers;
    #: empty for every other group, so those fingerprints are unchanged.
    lineups: tuple[str, ...] = ()
    seat_providers: tuple[tuple[tuple[str, str], ...], ...] = ()
    #: Each lineup's self-hosted seats and the build each froze; empty with none.
    seat_builds: tuple[dict[str, dict[str, Any]], ...] = ()
    package_digest: str | None = None
    package_graded_in_place: bool | None = None


@dataclass(frozen=True, slots=True)
class RetainedJobProjection:
    """Only the retained metrics needed by a run-group read."""

    group_id: UUID
    task_id: UUID
    job_id: UUID
    cost_usd: float | None
    started_at: datetime | None
    finished_at: datetime | None
    harbor_evals: object
    retained_metrics: dict[str, Any] | None = None
    source_agent_job_id: UUID | None = None
    partial_trial_cost: bool = False


@dataclass(frozen=True, slots=True)
class ChildStateProjection:
    read: RunGroupChildRead
    durably_terminal: bool
    #: #2281: the execution whose `last_error` is `read.error`.
    error_job_id: UUID | None = None

    @property
    def is_durably_terminal(self) -> bool:
        return self.durably_terminal


@dataclass(frozen=True, slots=True)
class AttemptOutcomeCounts:
    scored: int = 0
    void: int = 0
    unscored: int = 0
    #: Attempts the platform classified as failed before scoring (166).
    failed: int = 0
    #: Scored attempts the verifier never judged: no agent output (166).
    no_answer: int = 0
    #: Scored attempts whose model refused the task (199).
    refusal: int = 0


@dataclass(frozen=True, slots=True)
class RunGroupFailFastResult:
    group_id: UUID
    cancelled_job_ids: tuple[UUID, ...]


@dataclass(frozen=True, slots=True)
class AttemptSlotRead:
    slot_id: UUID
    task_id: UUID
    target_ordinal: int
    sample_ordinal: int
    initial_job_id: UUID


def canonical_run_group_digest(value: object) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(payload.encode()).hexdigest()


def _canonical_run_intent(body: RunGroupSubmitRequest) -> dict[str, Any]:
    """Caller intent in the PR 384 digest shape: the effort alias and the generic
    effort option hash alike, and absent keys stay absent for older groups."""
    intent = body.model_dump(mode="json")
    # Review finding (a repeat of a launch that named an organization), left as is: the
    # request model refuses that field before this runs.
    for source in ("dataset_id", "custom_benchmark_id"):
        if intent.get(source) is None:
            intent.pop(source, None)  # the unused source keeps older digests
    run = intent["run"]
    if not body.run.use_active_skill:
        run.pop("use_active_skill", None)
    sandbox = run.get("sandbox")
    if isinstance(sandbox, dict) and sandbox.get("disk_gb") is None:
        sandbox.pop("disk_gb", None)  # 415: an unset disk is not intent
    if body.run.team_lineup is None:
        run.pop("team_lineup", None)  # a launch with no team keeps older digests
    if not body.run.profile_credentials:
        run.pop("profile_credentials", None)
    if body.run.max_concurrency is None:
        run.pop("max_concurrency", None)  # 429: an unset cap keeps older digests
    if not body.run.harness_versions:
        run.pop("harness_versions", None)  # an unpicked version keeps older digests
    if body.run.skill_overlay_id is None:
        run.pop("skill_overlay_id", None)  # the image's own skills keep older digests
    if not body.run.task_drafts:
        run.pop("task_drafts", None)  # committed versions keep older digests
    if not body.run.keeps_default_effort:
        run.pop(
            "keeps_default_effort", None
        )  # a launch naming its level keeps them too
    order = {target.harness for target in body.run.targets or []} | set(body.run.agents)
    # Intent keeps each stated choice of a card that could compact (gateway route, in
    # the order, row has a setting), so a stored `false` replays with its own digest.
    # Review (an old default-on group hashes like an off one; an old explicit `true`,
    # once hashed as nothing, now differs): accepted, as compaction is never scoring
    # and no client sent `true` then (the form sent only `false`, the CLI has no flag).
    stated = {
        harness: chosen
        for harness, chosen in sorted(body.run.compaction.items())
        if body.run.gateway is not None
        and harness in order
        and harness_takes_compaction(harness)
    }
    run.pop("compaction", None)
    if stated:
        run["compaction"] = stated
    options = dict(run.get("agent_options") or {})
    targets = body.run.targets or []
    harness = (
        body.run.agents[0]
        if len(body.run.agents) == 1
        else targets[0].harness
        if len(targets) == 1
        else None
    )
    # Hash by a fixed JSON rule, not by option discovery (Codex, PR 387 r4):
    # "12" and 12, "false" and false are one intent whatever Harbor declares.
    options = {name: spelled_scalar(value) for name, value in options.items()}
    row = provider_row_for_harness(harness) if harness is not None else None
    kwarg = row.effort_agent_kwarg if row is not None else None
    if (
        body.run.gateway is None
        and kwarg in options
        and run.get("model_effort") in (None, options[kwarg])
    ):
        run["model_effort"] = options.pop(kwarg)
    if options:
        run["agent_options"] = options
    else:
        run.pop("agent_options", None)
    if run.get("model_effort") is None:
        run.pop("model_effort", None)
    selection = intent["selection"]
    if selection["mode"] == "subset":
        selection["task_ids"] = sorted(selection["task_ids"])
    return intent


def request_intent_digest(body: RunGroupSubmitRequest) -> str:
    """Hash only caller intent so replay never depends on mutable catalog state."""
    return canonical_run_group_digest(_canonical_run_intent(body))


def _canonical_environment(
    snapshot: ExecutionSnapshot,
    task_images: Sequence[CanonicalValue],
    dataset_images: Sequence[CanonicalValue],
) -> dict[str, CanonicalValue]:
    """The execution-site half of the comparison fingerprint; a named boot disk
    is a key only when set, so pre-415 groups keep their digests."""
    environment: dict[str, CanonicalValue] = {
        "provider": snapshot.environment,
        "project_id": snapshot.sandbox_project_id,
        "region": snapshot.sandbox_region,
        "machine_type": snapshot.sandbox_machine_type,
        "provisioning_model": snapshot.sandbox_provisioning_model,
        "task_images": task_images,
        "dataset_images": dataset_images,
    }
    if snapshot.sandbox_disk_gb is not None:
        environment["disk_gb"] = snapshot.sandbox_disk_gb
    return environment


def _group_comparison_fingerprint(
    prepared: PreparedRunGroup,
    snapshot: ExecutionSnapshot,
    task_set_digest: str,
    credential_providers: Mapping[CredentialRole, str],
    task_images: Sequence[CanonicalValue],
    dataset_images: Sequence[CanonicalValue],
    packages: Mapping[str, str] | None = None,
) -> ComparisonFingerprint:
    """The fingerprint siblings of one comparison share: task set, targets and
    providers."""
    if prepared.source_digest is None:
        raise RunGroupRefused("comparison fingerprint requires a frozen task source")
    targets = [
        {
            "ordinal": ordinal,
            "harness": harness,
            "model": model,
            **({"lineup": snapshot.lineups[ordinal]} if snapshot.lineups else {}),
        }
        for ordinal, (harness, model) in enumerate(snapshot.targets)
    ]
    providers: list[CanonicalValue] = [
        credential_providers.get(
            CredentialRole.AGENT,
            "none" if model is None else model.partition("/")[0],
        )
        for _, model in snapshot.targets
    ]
    if snapshot.seat_providers:
        providers = [dict(seats) for seats in snapshot.seat_providers]
    environment = _canonical_environment(snapshot, task_images, dataset_images)
    task_digests = [
        {"task_digest": row.ran.digest, "archive_digest": row.ran.archive_digest}
        for row in prepared.tasks
    ]
    return build_comparison_fingerprint(
        ComparisonInputs(
            benchmark=BenchmarkIdentity(
                dataset_digest=prepared.source_digest,
                task_set_digest=task_set_digest,
            ),
            model=ModelIdentity(
                provider_id="ge.target-provider-matrix/v1:"
                + canonical_run_group_digest(providers),
                resolved_model_id="ge.target-model-matrix/v1:"
                + canonical_run_group_digest(targets),
            ),
            harness=HarnessIdentity(
                harness_id="ge.harness-matrix/v1:"
                + canonical_run_group_digest(
                    [harness for harness, _ in snapshot.targets]
                ),
                normalized_params={
                    "targets": targets,
                    "environment": environment,
                    "env": dict(snapshot.env),
                    **({"packages": dict(packages)} if packages else {}),
                    **(
                        {"agent_kwargs": dict(snapshot.agent_kwargs)}
                        if snapshot.agent_kwargs
                        else {}
                    ),
                    **(
                        {"harness_versions": dict(snapshot.harness_versions)}
                        if snapshot.harness_versions
                        else {}
                    ),
                    # Runs sampled differently are not one cohort.
                    **(
                        {"model_sampling": dict(snapshot.model_sampling)}
                        if snapshot.model_sampling
                        else {}
                    ),
                    # Nor are runs of another quantization or load settings.
                    **(
                        {"model_build": dict(snapshot.model_build)}
                        if snapshot.model_build
                        else {}
                    ),
                    **(
                        {"seat_builds": list(snapshot.seat_builds)}
                        if any(snapshot.seat_builds)
                        else {}
                    ),
                    # Nor are runs that injected other prompts.
                    **(
                        {"skill_overlay": snapshot.skill_overlay}
                        if snapshot.skill_overlay
                        else {}
                    ),
                },
            ),
            judge=JudgeIdentity(
                provider_id=credential_providers.get(
                    CredentialRole.JUDGE, "ge.task-bundle/v1"
                ),
                resolved_model_id=task_set_digest,
                normalized_config={
                    "tasks": task_digests,
                    **(
                        {"model_sampling": dict(snapshot.judge_model_sampling)}
                        if snapshot.judge_model_sampling
                        else {}
                    ),
                },
            ),
            grader_verifier_digest=canonical_run_group_digest(task_digests),
            environment_capability_tier="ge.environment/v1:"
            + canonical_run_group_digest(environment),
            attempt_policy=AttemptPolicy(
                policy_id="harbor.n_attempts/v1",
                n_attempts=snapshot.n_attempts,
            ),
        )
    )


def _default_retry_spend_ceiling_usd(
    jobs: list[JobSubmission], snapshot: ExecutionSnapshot, max_retries: int
) -> Decimal:
    """194: the automatic ceiling is extra retry spend beyond the launch's own
    attempts, so an omitted one is the launch estimate times `max_retries`."""
    del snapshot  # slots x per-slot cost is the job estimate; no denominator needed
    total = Decimal(0)
    for job in jobs:
        if job.estimated_usd is not None:
            total += Decimal(str(job.estimated_usd))
        elif job.model_route is not None:
            total += job.model_route.total_estimated_usd
    return Decimal(0) if total == 0 else total * Decimal(max_retries)


def _legacy_default_retry_digest(body: RunGroupSubmitRequest) -> str | None:
    if body.run.automatic_retry != RunGroupAutomaticRetryPolicy():
        return None
    intent = _canonical_run_intent(body)
    intent["run"].pop("automatic_retry")
    return canonical_run_group_digest(intent)


def _package_digest(job: JobSubmission, launch: Mapping[str, Any]) -> str:
    """Hash the effective package invocation and its binding references."""
    return canonical_run_group_digest(
        {
            "args": literal_start_sh_args(launch),
            "graded_in_place": job.sandbox_graded_in_place,
            "members": launch.get("members", {}),
            "env": launch.get("env", {}),
            "gateway_seats": launch.get("gateway_seats", {}),
            "judge_credential": next(
                (
                    str(row.credential_id)
                    for row in job.credentials
                    if row.role is CredentialRole.JUDGE
                ),
                None,
            ),
        }
    )


def execution_snapshot(
    job: JobSubmission, *, team: bool = False, package: bool = False
) -> ExecutionSnapshot:
    """Normalize the execution identity that was actually persisted on a job; only a
    *team* caller reads a team job, whose models live on its lineup rows."""
    entries = job.harbor_job_config.get("agents") or []
    native = job.harbor_job_config.get(START_SH_KEY) if package else None
    if package and native is None:
        raise RunGroupRefused("package group child has no package invocation")
    targets = tuple((entry["name"], entry.get("model_name")) for entry in entries)
    if not targets or any(not isinstance(name, str) for name, _ in targets):
        raise RunGroupRefused("child job has no normalized execution targets")
    missing_model = next(
        (
            harness
            for harness, model_name in targets
            if model_name is None
            and not harness_is_credentialless(harness)
            and not ((team or native is not None) and harness == TEAM_HARNESS)
        ),
        None,
    )
    if missing_model is not None:
        raise RunGroupRefused(
            f"model-driven harness {missing_model} resolved without a model"
        )
    attempts = job.harbor_job_config.get("n_attempts")
    if not isinstance(attempts, int) or attempts < 1:
        raise RunGroupRefused("child job has no normalized attempt policy")
    kwargs_by_entry = set()
    versions: dict[str, str] = {}
    for entry in entries:
        # Continuation kwargs vary by task and harness; the job record holds the choice.
        kwargs, _ = split_continuation_kwargs(entry["name"], entry.get("kwargs") or {})
        # Run sampling is written only on an agent that takes it; the route holds it.
        try:
            kwargs, _ = split_sampling_kwargs(entry["name"], kwargs)
        except LaunchOptionRefused as exc:
            raise RunGroupRefused(f"child job sampling is inadmissible: {exc}") from exc
        release = harness_release(entry["name"])
        if release is not None and release.version_kwarg in kwargs:
            pinned = pinned_version(entry["name"], kwargs)
            if pinned is None:
                raise RunGroupRefused(
                    "child job carries an inadmissible harness version"
                )
            versions[entry["name"]] = pinned
            for name in release.pin_kwargs:
                kwargs.pop(name, None)
        kwargs_by_entry.add(tuple(sorted((str(k), str(v)) for k, v in kwargs.items())))
    if len(kwargs_by_entry) != 1:
        raise RunGroupRefused("child job agents carry different kwargs")
    route = job.gateway_route
    return ExecutionSnapshot(
        targets=targets,
        model_sampling=_frozen_sampling(route, "model_sampling"),
        judge_model_sampling=_frozen_sampling(route, "judge_model_sampling"),
        model_build=_frozen_build(route),
        harness_versions=tuple(sorted(versions.items())),
        agent_kwargs=next(iter(kwargs_by_entry)),
        credentials=tuple(
            sorted(
                ((binding.role, binding.credential_id) for binding in job.credentials),
                key=lambda item: item[0].value,
            )
        ),
        env=tuple(sorted((row.name, row.value) for row in job.env)),
        gateway="litellm" if job.gateway_route is not None else None,
        n_attempts=attempts,
        environment=job.environment,
        sandbox_project_id=job.sandbox_project_id,
        sandbox_region=job.sandbox_region,
        sandbox_machine_type=job.sandbox_machine_type,
        sandbox_provisioning_model=job.sandbox_provisioning_model,
        sandbox_disk_gb=job.sandbox_disk_gib,
        skill_overlay=next(iter(skill_reference_digests(job.harbor_job_config)), None),
        package_digest=_package_digest(job, native) if native is not None else None,
        package_graded_in_place=job.sandbox_graded_in_place
        if native is not None
        else None,
    )


def _frozen_sampling(route: object, name: str) -> tuple[tuple[str, float | int], ...]:
    """A gateway route's frozen sampling as sorted pairs; empty with no route
    or none set."""
    return tuple(sorted((getattr(route, name, None) or {}).items()))


def _frozen_build(route: object) -> tuple[tuple[str, str | int | tuple[str, ...]], ...]:
    """The quantization and round-defining load settings a self-hosted route froze
    under its model's name, else empty; the window and compaction are not the build."""
    model = getattr(route, "model", None)
    if not isinstance(model, str) or not is_self_hosted_model(model):
        return ()
    build: dict[str, str | int | tuple[str, ...] | None] = {
        "quantization": getattr(route, "model_quantization", None),
        **configuration_settings(getattr(route, "model_load_settings", None)),
    }
    return tuple(sorted((k, v) for k, v in build.items() if v is not None))


def custom_benchmark_digest(
    benchmark_id: UUID, members: Sequence[tuple[int, Task]]
) -> str:
    """A custom benchmark's frozen identity: its id and exact ordered membership."""
    return custom_benchmark_membership_digest(
        benchmark_id,
        [(ordinal, str(task.task_id), task.digest) for ordinal, task in members],
    )


def custom_benchmark_membership_digest(
    benchmark_id: UUID, members: Sequence[tuple[int, str, str]]
) -> str:
    """Hash an ordered membership record using the launch source identity contract."""
    return canonical_run_group_digest(
        ["ge.custom-benchmark/v1", str(benchmark_id), members]
    )


def selection_runnable(principal: Principal, *, pinned: bool) -> sa.ColumnElement[bool]:
    """Whether a launch may run a selected task: `runnable_to` for a plain launch,
    while a campaign pin's tasks were granted by the join that reads them."""
    return sa.true() if pinned else runnable_to(principal)


async def _member_task_ids(
    session: AsyncSession, principal: Principal, benchmark_id: UUID
) -> set[UUID]:
    """The benchmark's tasks *principal* can open when only membership of its
    organization lets them launch; empty for anyone else."""
    return set(
        await session.scalars(
            sa.select(Task.task_id)
            .join(CustomBenchmarkTask, CustomBenchmarkTask.task_id == Task.task_id)
            .join(
                CustomBenchmark,
                CustomBenchmark.benchmark_id == CustomBenchmarkTask.benchmark_id,
            )
            .where(
                CustomBenchmark.benchmark_id == benchmark_id,
                launches_as_member(principal),
                visible_to(principal),
            )
        )
    )


async def _select_custom_tasks(
    session: AsyncSession,
    principal: Principal,
    benchmark_id: UUID,
    selected_ids: set[UUID] | None,
    pinned_to: UUID | None = None,
    *,
    for_share: bool = True,
) -> TaskSelection:
    """Keep the full membership digest and snapshot, refusing a non-member or unrunnable
    task; an organization member's whole run leaves out the tasks hidden from them."""
    try:
        # Review finding shown invalid: `load_launchable(campaign=...)` refuses a pinned
        # launch on an unpublished benchmark, even an admin's, as
        # `test_an_unpublish_during_a_start_leaves_no_live_campaign[admin-owner]` holds.
        # Authoritative preparation holds this row to commit. All membership writers
        # lock it FOR UPDATE, so the comparison's siblings see one membership.
        await load_launchable(
            session,
            principal,
            benchmark_id,
            campaign=pinned_to is not None,
            for_share=for_share,
        )
    except CustomBenchmarkNotFound as exc:
        raise RunGroupNotFound(str(exc)) from exc
    except CustomBenchmarkConflict as exc:
        raise RunGroupRefused(str(exc)) from exc
    # Reviewed (2026-09-30): "all" is uncapped here as for catalog benchmarks, which
    # already run whole at 12k tasks; spend ceilings and worker limits bound a run,
    # and the principal chose no size cap on a custom benchmark.
    runnable = selection_runnable(principal, pinned=pinned_to is not None)
    if pinned_to is None:
        query = (
            sa.select(CustomBenchmarkTask.ordinal, Task, runnable)
            .join(
                Task,
                sa.and_(
                    Task.task_id == CustomBenchmarkTask.task_id,
                    Task.digest == CustomBenchmarkTask.task_digest,
                ),
            )
            .where(CustomBenchmarkTask.benchmark_id == benchmark_id)
            .order_by(CustomBenchmarkTask.ordinal.asc())
        )
    else:
        # Review finding shown invalid: removing a member leaves a live campaign's
        # pin, by the principal's rule that an edit reaches the next campaign. Its join
        # passed `campaign_readable`, the grant to run them; unpublishing ends the
        # campaign, and the publication check above refuses any launch after it.
        query = (
            sa.select(CampaignTask.ordinal, Task, runnable)
            .join(Task, Task.task_id == CampaignTask.task_id)
            .where(CampaignTask.campaign_id == pinned_to)
            .order_by(CampaignTask.ordinal.asc())
        )
    records = (await session.execute(query)).all()
    members = tuple(SelectedTask(ordinal, task) for ordinal, task, _ in records)
    # Execution rights gate the selection without shrinking the source snapshot.
    runnable_ids = {task.task_id for _, task, runnable in records if runnable}
    if selected_ids is None and pinned_to is None and len(runnable_ids) < len(members):
        selected_ids = await _member_task_ids(session, principal, benchmark_id) or None
    rows = tuple(
        row
        for row in members
        if selected_ids is None or row.task.task_id in selected_ids
    )
    expected = len(selected_ids) if selected_ids is not None else len(members)
    if (
        not rows
        or len(rows) != expected
        or any(row.task.task_id not in runnable_ids for row in rows)
    ):
        raise RunGroupRefused("the exact task selection is not runnable")
    digest = custom_benchmark_digest(
        benchmark_id, [(row.ordinal, row.task) for row in members]
    )
    return TaskSelection(
        source_digest=digest,
        tasks=rows,
        total_task_count=len(members),
        benchmark_snapshot=tuple(
            (str(row.task.task_id), row.task.digest) for row in members
        ),
    )


def snapshot_digest(members: Mapping[str, str]) -> str:
    """Identify task matching rules independently of presentation order."""
    return canonical_run_group_digest(
        ["ge.private-leaderboard/v1", sorted(members.items())]
    )


async def retain_benchmark_snapshot(
    session: AsyncSession,
    benchmark_id: UUID,
    members: Mapping[str, str],
    *,
    source_group_id: UUID | None = None,
    independent_comparison: bool = False,
) -> str:
    """Retain task matching rules and any run-group visibility dependencies."""
    digest = snapshot_digest(members)
    owner = await session.scalar(
        sa.select(CustomBenchmark.owner_id).where(
            CustomBenchmark.benchmark_id == benchmark_id
        )
    )
    await session.execute(
        sa.select(
            sa.func.pg_advisory_xact_lock(
                sa.func.hashtextextended(f"benchmark-snapshots:{owner}", 0)
            )
        )
    )
    existing = await session.get(BenchmarkMembershipSnapshot, (benchmark_id, digest))
    if existing:
        # A source-less selection independently exposes these same task rules.
        # Reusing its digest for a private group cannot make known rules secret;
        # group IDs and private trials remain filtered by their own visibility.
        if source_group_id:
            existing.comparison_source_group_ids = sorted(
                set(existing.comparison_source_group_ids or []) | {source_group_id}
            )
        existing.independent_comparison |= independent_comparison
        await session.flush()
        return digest
    document = [
        {"task_id": task, "task_digest": content}
        for task, content in sorted(members.items())
    ]
    used_bytes, count = (
        await session.execute(
            sa.select(
                sa.func.coalesce(
                    sa.func.sum(BenchmarkMembershipSnapshot.size_bytes), 0
                ),
                sa.func.count(),
            )
            .select_from(BenchmarkMembershipSnapshot)
            .join(CustomBenchmark)
            .where(CustomBenchmark.owner_id == owner)
        )
    ).one()
    incoming = await session.scalar(
        sa.select(
            sa.func.octet_length(sa.cast(sa.literal(document, type_=JSONB), sa.Text))
        )
    )
    if (
        count >= custom_benchmark_limits.BENCHMARK_SNAPSHOT_COUNT_LIMIT
        or used_bytes + incoming > custom_benchmark_limits.BENCHMARK_SNAPSHOT_BYTE_LIMIT
    ):
        raise RunGroupRefused(
            "benchmark snapshot retention limit exceeded; reuse an existing revision "
            "or remove an obsolete benchmark"
        )
    await session.execute(
        insert(BenchmarkMembershipSnapshot)
        .values(
            benchmark_id=benchmark_id,
            digest=digest,
            members=document,
            comparison_source_group_ids=[source_group_id] if source_group_id else None,
            independent_comparison=independent_comparison,
        )
        .on_conflict_do_nothing()
    )
    return digest


async def select_tasks(
    session: AsyncSession,
    principal: Principal,
    body: RunGroupSubmitRequest,
    *,
    campaign_id: UUID | None = None,
    for_share: bool = True,
) -> TaskSelection:
    """Read runnable tasks and snapshot their source, including a campaign's pin.
    A pricing preview uses `for_share=False` before authoritative preparation."""
    selected_ids = (
        set(body.selection.task_ids)
        if isinstance(body.selection, RunGroupSubsetSelection)
        else None
    )
    if body.custom_benchmark_id is not None:
        return await _select_custom_tasks(
            session,
            principal,
            body.custom_benchmark_id,
            selected_ids,
            campaign_id,
            for_share=for_share,
        )
    found = await session.execute(
        sa.select(CanonicalDatasetPublication, Dataset)
        .join(Dataset, Dataset.dataset_id == CanonicalDatasetPublication.dataset_id)
        .where(CanonicalDatasetPublication.dataset_id == body.dataset_id)
    )
    publication_row = found.one_or_none()
    if publication_row is None:
        raise RunGroupNotFound(f"no dataset {body.dataset_id}")
    publication, dataset = publication_row
    query = (
        sa.select(CanonicalDatasetTask.ordinal, Task)
        .join(
            Task,
            sa.and_(
                Task.task_id == CanonicalDatasetTask.task_id,
                Task.digest == CanonicalDatasetTask.task_digest,
            ),
        )
        .where(
            CanonicalDatasetTask.dataset_id == body.dataset_id,
            runnable_to(principal),
        )
        .order_by(CanonicalDatasetTask.ordinal)
    )
    if selected_ids is not None:
        query = query.where(CanonicalDatasetTask.task_id.in_(selected_ids))
    rows = tuple(
        SelectedTask(ordinal, task) for ordinal, task in await session.execute(query)
    )
    expected = len(selected_ids) if selected_ids is not None else dataset.task_count
    if not rows or len(rows) != expected:
        raise RunGroupRefused("the exact task selection is not runnable")
    return TaskSelection(
        source_digest=publication.manifest_digest,
        tasks=rows,
        total_task_count=dataset.task_count,
    )


_INSTRUCTION = re.compile(r"(steps/[^/]+/)?instruction\.md")
_BUILD_FILE = re.compile(
    r"(.*\.)?dockerfile(\..*)?|(docker-)?compose(\..*)?\.ya?ml", re.IGNORECASE
)


def _folded(path: str) -> str:
    """*path* as a case-insensitive, normalizing filesystem (the Mac docker lane) sees
    it, so `Environment/` cannot slip past a check for `environment/`."""
    return unicodedata.normalize("NFC", path).casefold()


def _admission_changes(
    base: Sequence[LayerEntry], draft: Sequence[LayerEntry]
) -> list[str]:
    """Changed paths that could change what images run, judged by folded names alone so
    no parser differs from Docker (rules in okf/datasets/custom-benchmarks.md)."""
    before = {entry.path: entry for entry in base}
    after = {entry.path: entry for entry in draft}
    paths = before.keys() | after.keys()
    builds = [path for path in paths if _BUILD_FILE.fullmatch(PurePosixPath(path).name)]
    # A Compose file, or a build file at the top, may read every folder.
    composed = any(
        "compose" in PurePosixPath(path).name.lower() or "/" not in path
        for path in builds
    )
    folders = {"environment", *(_folded(str(PurePosixPath(p).parent)) for p in builds)}
    protected = {"task.toml", *(_folded(path) for path in builds)}
    return sorted(
        path
        for path in paths
        if before.get(path) != after.get(path)
        and (
            (composed and not _INSTRUCTION.fullmatch(path))
            or _folded(path) in protected
            or any(
                _folded(path).startswith(f"{folder}/") or _folded(path) == folder
                for folder in folders
            )
        )
    )


async def with_task_drafts(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    run: RunGroupLaunchRequest,
    prepared: PreparedRunGroup,
) -> PreparedRunGroup:
    """`prepared` with each mapped member carrying the caller's current draft revision;
    a draft that changes what decides its images is refused before a job exists."""
    selected = {row.task.task_id: row.task for row in prepared.tasks}
    subjects: dict[UUID, DraftRunSubject] = {}
    for task_id, pick in run.task_drafts.items():
        task = selected.get(task_id)
        if task is None:
            raise RunGroupRefused(f"task_drafts names {task_id}, which is not selected")
        # The draft's trials are stamped with this slot's task, so only the task's
        # owner may run a draft in it; another's task keeps only its own results.
        if task.contributor_id != principal.user_id:
            raise RunGroupRefused(f"task {task_id} is not yours to run a draft in")
        draft = await session.scalar(
            sa.select(TaskDraft).where(
                TaskDraft.draft_id == pick.draft_id,
                TaskDraft.contributor_id == principal.user_id,
                TaskDraft.base_task_id == task_id,
            )
        )
        revision = await session.get(DraftRevision, pick.expected_revision_id)
        if draft is None or revision is None or revision.draft_id != draft.draft_id:
            raise RunGroupRefused(f"no draft {pick.draft_id} of task {task_id}")
        if draft.current_revision_id != revision.revision_id:
            raise RunGroupRefused(
                f"draft of task {task_id} changed since it was read; "
                "reload before running"
            )
        if task.archive_digest is None:
            raise RunGroupRefused(f"task {task_id} has no stored bundle to edit")
        with task_storage_reachable(storage):
            task_entries = await bundle_entries(storage, task.archive_digest)
            draft_entries = await bundle_entries(storage, revision.manifest_digest)
        if changed := _admission_changes(task_entries, draft_entries):
            raise RunGroupRefused(
                f"draft of task {task_id} changes {', '.join(changed[:5])}, which "
                "decide the images it runs, so the task's admission does not cover "
                "it; run it as its own task"
            )
        subjects[task_id] = DraftRunSubject(
            task_id=task_id,
            draft_id=draft.draft_id,
            draft_revision_id=revision.revision_id,
            archive_digest=revision.manifest_digest,
            digest=revision.harbor_digest,
            org=draft.org,
            contributor_id=draft.contributor_id,
            forked_from_digest=draft.forked_from_digest,
            base_task_id=draft.base_task_id,
        )
    return replace(
        prepared,
        tasks=tuple(
            replace(row, draft=subjects.get(row.task.task_id)) for row in prepared.tasks
        ),
    )


async def prepare_run_group(
    session: AsyncSession,
    principal: Principal,
    body: RunGroupSubmitRequest,
    *,
    campaign_id: UUID | None = None,
) -> PreparedRunGroup:
    """Freeze selected launch inputs and review contracts for one idempotent group;
    *campaign_id* is the server-set campaign a join launches for."""
    digest = request_intent_digest(body)
    scope = json.dumps(
        ["run-group", principal.user_id, body.idempotency_key], separators=(",", ":")
    )
    await session.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
        {"scope": scope},
    )
    existing = await session.scalar(
        sa.select(RunGroup).where(
            RunGroup.submitted_by == principal.user_id,
            RunGroup.idempotency_key == body.idempotency_key,
        )
    )
    if existing is not None:
        accepted_digests = {digest}
        if (
            existing.retry_max_retries == 0
            and existing.retry_spend_ceiling_usd == 0
            and (legacy_digest := _legacy_default_retry_digest(body)) is not None
        ):
            accepted_digests.add(legacy_digest)
        if existing.request_digest not in accepted_digests:
            raise RunGroupRefused("idempotency key belongs to another run intent")
        return PreparedRunGroup(
            existing.group_id, (), None, existing.request_digest, True, 0
        )

    selection = await select_tasks(session, principal, body, campaign_id=campaign_id)
    review_bindings = await launch_review_bindings(
        session, body.custom_benchmark_id, [row.task for row in selection.tasks]
    )
    selected = tuple(
        replace(
            row,
            review_snapshot=review_bindings[row.task.task_id].snapshot,
            machine_result_role=review_bindings[row.task.task_id].machine_result_role,
        )
        for row in selection.tasks
    )
    if body.run.n_attempts != 1 and any(row.review_snapshot for row in selected):
        raise RunGroupRefused(
            "human preference runs use one attempt per model; "
            "create a new group after revisions"
        )
    return PreparedRunGroup(
        group_id=uuid4(),
        tasks=selected,
        source_digest=selection.source_digest,
        request_digest=digest,
        replayed=False,
        total_task_count=selection.total_task_count,
        benchmark_snapshot=selection.benchmark_snapshot,
    )


def require_team_lane(run: RunGroupLaunchRequest) -> None:
    """Refuse a team launch on a lane that cannot run one, before it writes, prices
    or probes anything."""
    if run.start_sh is not None and (
        refusal := start_sh_lane_refusal(run.sandbox.provider)
    ):
        raise RunGroupRefused(refusal)
    if run.team_lineup is not None and (
        refusal := team_lane_refusal(run.sandbox.provider)
    ):
        raise RunGroupRefused(refusal)


async def require_package_selection(
    session: AsyncSession,
    principal: Principal,
    run: RunGroupLaunchRequest,
    tasks: Sequence[SelectedTask],
) -> None:
    """Check the package selection against the exact tasks and their lineage."""
    if run.start_sh is None:
        return
    if run.start_sh.keys() != {selected.task.task_id for selected in tasks}:
        raise RunGroupRefused("start_sh must name every selected task version exactly")
    refusals = await start_sh_refusals_for_subjects(
        session, [selected.task for selected in tasks], principal.user_id
    )
    for selected, refusal in zip(tasks, refusals, strict=True):
        if refusal is not None:
            task = selected.task
            raise RunGroupRefused(f"task {task.org}/{task.name}: {refusal}")


async def can_price_run_groups(
    session: AsyncSession,
    principal: Principal,
    bodies: Sequence[RunGroupSubmitRequest],
) -> bool:
    """Preview source admission before provider I/O and leave replay to its lock."""
    existing = sa.exists().where(
        RunGroup.submitted_by == principal.user_id,
        RunGroup.idempotency_key.in_([body.idempotency_key for body in bodies]),
    )
    if await session.scalar(sa.select(existing)):
        return False
    for body in bodies:
        require_team_lane(body.run)
    # Comparison arms share the source and selection. Preparation rechecks both.
    selection = await select_tasks(session, principal, bodies[0], for_share=False)
    for body in bodies:
        if body.run.start_sh is not None:
            await require_package_selection(
                session, principal, body.run, selection.tasks
            )
    return True


async def _team_snapshot(
    session: AsyncSession,
    snapshot: ExecutionSnapshot,
    targets: Sequence[TeamTarget],
    n_attempts: int,
) -> ExecutionSnapshot:
    """One team job's snapshot widened to its group: every lineup and every round."""
    # Review finding shown invalid: every key here has a row; the jobs' seat keys were
    # written first, and their foreign key holds each credential until the commit.
    keys = {seat.credential_id for target in targets for seat in target.seats}
    rows = await session.execute(
        sa.select(UserCredential.credential_id, UserCredential.provider).where(
            UserCredential.credential_id.in_(keys - {None})
        )
    )
    providers = {key: provider.value for key, provider in rows.tuples().all()}
    return replace(
        snapshot,
        targets=((TEAM_HARNESS, None),) * len(targets),
        n_attempts=n_attempts,
        harness_versions=tuple(
            sorted(
                {
                    (seat.cli, seat.harness_version)
                    for target in targets
                    for seat in target.seats
                    if seat.harness_version is not None
                }
            )
        ),
        lineups=tuple(target.cohort_digest for target in targets),
        seat_providers=tuple(
            tuple(
                (
                    seat.seat_name,
                    providers[seat.credential_id] if seat.credential_id else "none",
                )
                for seat in target.seats
            )
            for target in targets
        ),
        seat_builds=tuple(
            {
                seat.seat_name: build
                for seat in target.seats
                if (build := self_hosted_setup(seat.binding))
            }
            for target in targets
        ),
    )


async def _comparison_dataset_images(
    session: AsyncSession, task_ids: Sequence[UUID], dataset_id: UUID | None
) -> list[CanonicalValue]:
    """Read registry identities for selected tasks and unlinked publication images."""
    linked_to_any_task = sa.exists(
        sa.select(TaskEnvironmentImage.task_id).where(
            TaskEnvironmentImage.image_id == EnvironmentImage.image_id
        )
    )
    image_ids = sa.union(
        sa.select(TaskEnvironmentImage.image_id).where(
            TaskEnvironmentImage.task_id.in_(task_ids)
        ),
        # Unlinked dataset images belong to a publication; a custom benchmark has none.
        sa.select(EnvironmentImage.image_id).where(
            EnvironmentImage.imported_from_dataset_id == dataset_id,
            sa.literal(dataset_id is not None),
            ~linked_to_any_task,
        ),
    )
    image_rows = tuple(
        await session.scalars(
            sa.select(EnvironmentImage)
            .where(EnvironmentImage.image_id.in_(image_ids))
            .order_by(
                EnvironmentImage.reference,
                EnvironmentImage.resolved_digest,
                EnvironmentImage.image_id,
            )
        )
    )
    if any(row.resolved_digest is None for row in image_rows):
        raise RunGroupRefused(
            "comparison fingerprint requires resolved dataset image identity"
        )
    return [
        {
            "reference": row.reference,
            "digest": row.resolved_digest,
            "source": row.digest_source.value,
        }
        for row in image_rows
        if row.resolved_digest is not None
    ]


async def finalize_run_group(
    session: AsyncSession,
    principal: Principal,
    body: RunGroupSubmitRequest,
    prepared: PreparedRunGroup,
    jobs: list[JobSubmission],
    *,
    comparison_id: UUID | None = None,
    campaign_id: UUID | None = None,
    organization_id: UUID | None = None,
    team_targets: Sequence[TeamTarget] = (),
) -> RunGroup:
    """Persist one group only after every child agrees on resolved identity. A team
    group's jobs come one per slot, ordered by task, target and sample."""
    if prepared.replayed or prepared.source_digest is None:
        raise RunGroupRefused("an existing run group cannot be finalized again")
    if not jobs:
        raise RunGroupRefused("run-group fan-out created no child jobs")
    from ge_api.services.visibility import private_job

    native = body.run.start_sh is not None
    snapshots = tuple(
        execution_snapshot(job, team=bool(team_targets), package=native) for job in jobs
    )
    snapshot = snapshots[0]
    selected_by_id = {row.task.task_id: row for row in prepared.tasks}
    jobs_per_task = (
        (len(team_targets) or 1) * body.run.n_attempts if team_targets or native else 1
    )
    if len(jobs) != len(prepared.tasks) * jobs_per_task:
        raise RunGroupRefused("run-group fan-out did not create every child job")
    common = replace(snapshot, package_digest=None) if native else snapshot
    if any(
        (replace(candidate, package_digest=None) if native else candidate) != common
        for candidate in snapshots[1:]
    ):
        raise RunGroupRefused("child jobs resolved to different execution plans")
    if tuple(job.task_id for job in jobs[::jobs_per_task]) != tuple(selected_by_id):
        raise RunGroupRefused("child jobs do not match the frozen task selection")
    if team_targets:
        snapshot = await _team_snapshot(
            session, snapshot, team_targets, body.run.n_attempts
        )
    packages: dict[str, str] = {}
    if native:
        for job, child in zip(jobs, snapshots, strict=True):
            digest = child.package_digest
            assert digest is not None
            if packages.setdefault(str(job.task_id), digest) != digest:
                raise RunGroupRefused("a package invocation differs between its rounds")
        if tuple(job.task_id for job in jobs) != tuple(
            task_id for task_id in selected_by_id for _ in range(jobs_per_task)
        ):
            raise RunGroupRefused("package jobs do not match the frozen task rounds")
        snapshot = replace(common, n_attempts=body.run.n_attempts)
    slot_keys = [
        (selected, target, sample)
        for selected in prepared.tasks
        for target in range(len(snapshot.targets))
        for sample in range(snapshot.n_attempts)
    ]
    # Every slot of an ordinary task shares its one job; a team slot has its own.
    slots_on_job = len(slot_keys) // len(jobs)
    assignments = [
        (selected, jobs[index // slots_on_job], target, sample)
        for index, (selected, target, sample) in enumerate(slot_keys)
    ]

    task_set_digest = canonical_run_group_digest(
        [prepared.source_digest]
        + [
            [row.ordinal, str(row.task.task_id), row.ran.digest]
            for row in prepared.tasks
        ]
    )
    bindings = dict(snapshot.credentials)
    provider_rows = await session.execute(
        sa.select(UserCredential.credential_id, UserCredential.provider).where(
            UserCredential.credential_id.in_(bindings.values())
        )
    )
    providers_by_id = dict(provider_rows.tuples().all())
    credential_providers = {
        role: providers_by_id[credential_id].value
        for role, credential_id in bindings.items()
    }
    task_images: list[CanonicalValue] = [
        {
            "task_id": str(job.task_id),
            "images": {
                row.reference: row.registry_reference
                for row in sorted(job.sandbox_images, key=lambda image: image.reference)
            },
        }
        for job in jobs[::jobs_per_task]
    ]
    dataset_images = (
        []
        if snapshot.package_graded_in_place
        else await _comparison_dataset_images(
            session, list(selected_by_id), body.dataset_id
        )
    )
    fingerprint = _group_comparison_fingerprint(
        prepared,
        snapshot,
        task_set_digest,
        credential_providers,
        task_images,
        dataset_images,
        packages,
    )
    executed_digests = {str(row.task.task_id): row.ran.digest for row in prepared.tasks}
    group = RunGroup(
        owner_only=any(private_job(job) for job in jobs),
        group_id=prepared.group_id,
        dataset_id=body.dataset_id,
        custom_benchmark_id=body.custom_benchmark_id,
        benchmark_snapshot_digest=(
            await retain_benchmark_snapshot(
                session,
                body.custom_benchmark_id,
                {
                    task: executed_digests.get(task, digest)
                    for task, digest in prepared.benchmark_snapshot
                },
            )
            if prepared.benchmark_snapshot is not None
            and body.custom_benchmark_id is not None
            else None
        ),
        dataset_manifest_digest=prepared.source_digest,
        submitted_by=principal.user_id,
        organization_id=organization_id,
        idempotency_key=body.idempotency_key,
        request_digest=prepared.request_digest,
        task_set_digest=task_set_digest,
        comparison_fingerprint_version=fingerprint.version,
        comparison_fingerprint_digest=fingerprint.digest,
        n_attempts=snapshot.n_attempts,
        max_concurrency=body.run.max_concurrency,
        comparison_id=comparison_id,
        campaign_id=campaign_id,
        selected_task_count=len(prepared.tasks),
        total_task_count=prepared.total_task_count,
        target_count=len(snapshot.targets),
        retry_max_retries=body.run.automatic_retry.max_retries,
        retry_spend_ceiling_usd=(
            body.run.automatic_retry.spend_ceiling_usd
            if body.run.automatic_retry.spend_ceiling_usd is not None
            else _default_retry_spend_ceiling_usd(
                jobs, snapshot, body.run.automatic_retry.max_retries
            )
        ),
        planned_trial_count=(
            len(prepared.tasks) * len(snapshot.targets) * snapshot.n_attempts
        ),
        gateway=snapshot.gateway,
        agent_credential_id=bindings.get(CredentialRole.AGENT),
        judge_credential_id=bindings.get(CredentialRole.JUDGE),
        environment=snapshot.environment,
        sandbox_project_id=snapshot.sandbox_project_id,
        sandbox_region=snapshot.sandbox_region,
        sandbox_machine_type=snapshot.sandbox_machine_type,
        sandbox_provisioning_model=snapshot.sandbox_provisioning_model,
        launch_request=launch_record(body.selection.mode, body.run),
    )
    # A one-target child carries only its own harness's version.
    frozen_versions = {
        harness: version
        for candidate in snapshots
        for harness, version in candidate.harness_versions
    }
    session.add(group)
    session.add_all(
        [
            RunGroupTask(
                group_id=group.group_id,
                ordinal=row.ordinal,
                task_id=row.task.task_id,
                task_digest=row.task.digest,
                archive_digest=row.task.archive_digest,
                review_snapshot=executed_review_snapshot(
                    row.review_snapshot, row.ran.digest
                ),
                machine_result_role=row.machine_result_role,
            )
            for row in prepared.tasks
        ]
        + [
            RunGroupTarget(
                group_id=group.group_id,
                ordinal=ordinal,
                harness=harness,
                model_name=model,
                harness_version=frozen_versions.get(harness),
                lineup_digest=(
                    team_targets[ordinal].lineup_digest if team_targets else None
                ),
            )
            for ordinal, (harness, model) in enumerate(snapshot.targets)
        ]
        + [
            RunGroupEnv(group_id=group.group_id, name=name, value=value)
            for name, value in snapshot.env
        ]
    )
    await session.flush()
    session.add_all(
        RunGroupTeamTargetSeat(
            group_id=group.group_id,
            target_ordinal=ordinal,
            # Each job keeps its own seats' bindings, beside their keys.
            **{k: v for k, v in asdict(seat).items() if k != "binding"},
        )
        for ordinal, target in enumerate(team_targets)
        for seat in target.seats
    )
    session.add_all(
        RunGroupTaskRevision(
            group_id=group.group_id,
            task_id=row.task.task_id,
            draft_id=row.draft.draft_id,
            revision_id=row.draft.draft_revision_id,
            revision_digest=row.draft.digest,
            manifest_digest=row.draft.archive_digest,
        )
        for row in prepared.tasks
        if row.draft is not None
    )
    initial_memberships = [
        RunGroupJob(
            group_id=group.group_id,
            task_id=selected.task.task_id,
            job_id=job.job_id,
        )
        for job in jobs
        for selected in [selected_by_id[cast(UUID, job.task_id)]]
    ]
    sample_ordinals = [
        RunGroupSampleOrdinal(
            group_id=group.group_id,
            sample_ordinal=sample_ordinal,
            n_attempts=snapshot.n_attempts,
        )
        for sample_ordinal in range(snapshot.n_attempts)
    ]
    slots: list[RunGroupAttemptSlot] = []
    initial_jobs: list[RunGroupAttemptInitialJob] = []
    executions: list[RunGroupAttemptExecution] = []
    current_executions: list[RunGroupAttemptCurrentExecution] = []
    for selected, job, target_ordinal, sample_ordinal in assignments:
        slot = RunGroupAttemptSlot(
            slot_id=uuid4(),
            group_id=group.group_id,
            task_id=selected.task.task_id,
            target_ordinal=target_ordinal,
            sample_ordinal=sample_ordinal,
        )
        slots.append(slot)
        initial_jobs.append(
            RunGroupAttemptInitialJob(
                slot_id=slot.slot_id,
                group_id=group.group_id,
                task_id=selected.task.task_id,
                job_id=job.job_id,
            )
        )
        executions.append(
            RunGroupAttemptExecution(
                slot_id=slot.slot_id,
                attempt_number=0,
                group_id=group.group_id,
                task_id=selected.task.task_id,
                job_id=job.job_id,
                predecessor_attempt_number=None,
                predecessor_job_id=None,
                reason_code=None,
                next_attempt_at=None,
            )
        )
        current_executions.append(
            RunGroupAttemptCurrentExecution(
                slot_id=slot.slot_id,
                attempt_number=0,
                job_id=job.job_id,
            )
        )
    session.add_all(initial_memberships)
    session.add_all(sample_ordinals)
    await session.flush()
    session.add_all(slots)
    await session.flush()
    session.add_all(initial_jobs)
    await session.flush()
    session.add_all(executions)
    await session.flush()
    session.add_all(current_executions)
    await session.flush()
    return group


async def read_run_group_attempt_slots(
    session: AsyncSession,
    group_id: UUID,
    principal: Principal,
) -> tuple[AttemptSlotRead, ...]:
    """Read logical slots for an owner, operator or authorized benchmark recipient."""
    group = await session.get(RunGroup, group_id)
    if group is None or group_id not in await evidence_readable_group_ids(
        session, (group,), principal
    ):
        raise RunGroupNotFound(f"no run group {group_id}")
    slots = tuple(
        await session.scalars(
            sa.select(RunGroupAttemptSlot)
            .join(
                RunGroupTask,
                sa.and_(
                    RunGroupTask.group_id == RunGroupAttemptSlot.group_id,
                    RunGroupTask.task_id == RunGroupAttemptSlot.task_id,
                ),
            )
            .where(RunGroupAttemptSlot.group_id == group_id)
            .order_by(
                RunGroupTask.ordinal,
                RunGroupAttemptSlot.target_ordinal,
                RunGroupAttemptSlot.sample_ordinal,
            )
        )
    )
    initial_rows = await session.execute(
        sa.select(
            RunGroupAttemptInitialJob.slot_id,
            RunGroupAttemptInitialJob.job_id,
        )
        .join(
            RunGroupAttemptSlot,
            RunGroupAttemptSlot.slot_id == RunGroupAttemptInitialJob.slot_id,
        )
        .where(RunGroupAttemptSlot.group_id == group_id)
    )
    initial_job_by_slot = dict(initial_rows.tuples().all())
    return tuple(
        AttemptSlotRead(
            slot_id=slot.slot_id,
            task_id=slot.task_id,
            target_ordinal=slot.target_ordinal,
            sample_ordinal=slot.sample_ordinal,
            initial_job_id=initial_job_by_slot[slot.slot_id],
        )
        for slot in slots
    )


async def read_run_group(
    session: AsyncSession, group_id: UUID, principal: Principal
) -> RunGroupRead:
    """Read a group for its owner, an operator or an authorized benchmark recipient."""
    group = await session.get(RunGroup, group_id)
    if group is None:
        raise RunGroupNotFound(f"no run group {group_id}")
    [read] = await _granted_reads(session, (group,), principal)
    return read


async def _granted_reads(
    session: AsyncSession, groups: tuple[RunGroup, ...], principal: Principal
) -> list[RunGroupRead]:
    """Calculate *groups* between two grant lookups: a group either one leaves out gets
    the 404, the first lookup before any calculation, and False at either withholds."""
    unique = {group.group_id: group for group in groups}.values()
    before = await _evidence_readable_groups(
        session, unique, principal, trial_data=True
    )
    _refuse_ungranted(groups, before)
    visible_before = await _trial_data_visibility(
        session, groups, principal=principal, trial_data_visible=before
    )
    reads = await _calculated_reads(session, groups, principal=principal)
    after = await _evidence_readable_groups(session, unique, principal, trial_data=True)
    _refuse_ungranted(groups, after)
    return await _with_trial_access(
        session,
        groups,
        reads,
        principal=principal,
        trial_data_visible=_joint_answer(before, after),
        visible_before=visible_before,
    )


def _refuse_ungranted(
    groups: tuple[RunGroup, ...], readable: Mapping[UUID, bool | None]
) -> None:
    """Raise the 404 for the first of *groups* the grant lookup left out."""
    for group in groups:
        if group.group_id not in readable:
            raise RunGroupNotFound(f"no run group {group.group_id}")


def _joint_answer(
    before: Mapping[UUID, bool | None], after: Mapping[UUID, bool | None]
) -> dict[UUID, bool | None]:
    """Both lookups' answer per group: False at either, True only at both, else None,
    which `_with_trial_access` checks against the trials itself."""
    joint: dict[UUID, bool | None] = {}
    for group_id in before.keys() & after.keys():
        answers = (before[group_id], after[group_id])
        if any(answer is False for answer in answers):
            joint[group_id] = False
        elif all(answer is True for answer in answers):
            joint[group_id] = True
        else:
            joint[group_id] = None
    return joint


class RunGroupForbidden(RuntimeError):
    """The caller may read the group but may not do what it asked with it."""


def launch_record(
    mode: str, run: RunGroupLaunchRequest, rerun_of: UUID | None = None
) -> dict[str, Any]:
    """What a group stores of its launch for Run again: the selection mode and run,
    and for a rerun the run or comparison it reran, which only the server writes."""
    record = {"selection_mode": mode, "run": run.model_dump(mode="json")}
    return record if rerun_of is None else {**record, "rerun_of": str(rerun_of)}


async def read_run_groups(
    session: AsyncSession, group_ids: list[UUID], principal: Principal
) -> list[RunGroupRead]:
    """Several groups in one batched read, in the order asked."""
    found = {
        group.group_id: group
        for group in await session.scalars(
            sa.select(RunGroup).where(RunGroup.group_id.in_(group_ids))
        )
    }
    for group_id in group_ids:
        if group_id not in found:
            raise RunGroupNotFound(f"no run group {group_id}")
    return await _granted_reads(
        session, tuple(found[group_id] for group_id in group_ids), principal
    )


async def comparison_group_count(session: AsyncSession, comparison_id: UUID) -> int:
    """How many run groups one comparison created."""
    return (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(RunGroup)
            .where(RunGroup.comparison_id == comparison_id)
        )
        or 0
    )


async def read_run_group_cohort(
    session: AsyncSession,
    group_id: UUID,
    principal: Principal,
    *,
    limit: int,
    offset: int,
) -> RunGroupCohortRead:
    """Page fully graded comparisons that respect private run ownership."""
    anchor = await session.get(RunGroup, group_id)
    if anchor is None or group_id not in await evidence_readable_group_ids(
        session, (anchor,), principal
    ):
        raise RunGroupNotFound(f"no run group {group_id}")
    if (
        anchor.comparison_fingerprint_version is None
        or anchor.comparison_fingerprint_digest is None
    ):
        raise RunGroupCohortIneligible("run group has no frozen comparison fingerprint")

    current_jobs = (
        sa.select(
            RunGroupAttemptSlot.group_id,
            RunGroupAttemptCurrentExecution.job_id,
            sa.func.count(RunGroupAttemptSlot.slot_id).label("slot_count"),
            sa.func.bool_and(
                sa.or_(
                    JobSubmission.status.in_(_TERMINAL),
                    JobSubmission.terminal_status.in_(_TERMINAL),
                )
            ).label("terminal"),
        )
        .join(
            RunGroupAttemptCurrentExecution,
            RunGroupAttemptCurrentExecution.slot_id == RunGroupAttemptSlot.slot_id,
        )
        .join(
            JobSubmission,
            JobSubmission.job_id == RunGroupAttemptCurrentExecution.job_id,
        )
        .group_by(
            RunGroupAttemptSlot.group_id,
            RunGroupAttemptCurrentExecution.job_id,
        )
        .subquery()
    )
    lineage_jobs = (
        sa.select(
            RunGroupAttemptExecution.group_id,
            RunGroupAttemptExecution.job_id,
            sa.func.count(RunGroupAttemptExecution.slot_id).label("slot_count"),
        )
        .group_by(
            RunGroupAttemptExecution.group_id,
            RunGroupAttemptExecution.job_id,
        )
        .subquery()
    )
    receipts = (
        sa.select(
            Trial.job_id,
            sa.func.count(Trial.trial_id).label("receipt_count"),
            sa.func.bool_and(counted_evidence(Trial)).label("receipt_eligible"),
            # Trials carry no slot, so a job counts its finished, completely graded
            # trials; a retried slot's superseded trial stays in its source job.
            sa.func.count(Trial.trial_id)
            .filter(Trial.finished_at.is_not(None), complete_grade())
            .label("graded_count"),
        )
        .where(Trial.job_id.is_not(None))
        .group_by(Trial.job_id)
        .subquery()
    )
    # The NULL arm pools every account's dataset groups, which `shared_group` never
    # admits; benchmark cohorts keep only groups the viewer's group list still shows.
    readable_member = (
        sa.or_(
            RunGroup.custom_benchmark_id.is_(None),
            benchmark_evaluation_access(principal),
        )
        if can_read_run_group(anchor, principal)
        else benchmark_evaluation_access(principal)
    )
    eligible = (
        sa.select(current_jobs.c.group_id.label("group_id"))
        .join(receipts, receipts.c.job_id == current_jobs.c.job_id)
        .join(
            lineage_jobs,
            sa.and_(
                lineage_jobs.c.group_id == current_jobs.c.group_id,
                lineage_jobs.c.job_id == current_jobs.c.job_id,
            ),
        )
        .join(RunGroup, RunGroup.group_id == current_jobs.c.group_id)
        .where(
            readable_member,
            # A member shows the group finished fully graded, which is trial-derived.
            group_trial_data_readable_to(principal),
            RunGroup.comparison_fingerprint_version
            == anchor.comparison_fingerprint_version,
            RunGroup.comparison_fingerprint_digest
            == anchor.comparison_fingerprint_digest,
            sa.or_(
                RunGroup.owner_only.is_(False),
                RunGroup.submitted_by == principal.user_id,
            ),
        )
        .group_by(current_jobs.c.group_id, RunGroup.planned_trial_count)
        .having(
            sa.func.sum(current_jobs.c.slot_count) == RunGroup.planned_trial_count,
            sa.func.bool_and(current_jobs.c.terminal),
            sa.func.bool_and(receipts.c.receipt_count == lineage_jobs.c.slot_count),
            sa.func.bool_and(receipts.c.receipt_eligible),
            # Every slot the job still serves needs a complete grade.
            sa.func.bool_and(receipts.c.graded_count >= current_jobs.c.slot_count),
        )
        .subquery()
    )
    eligible_groups = (
        sa.select(
            RunGroup.group_id,
            RunGroup.submitted_by,
            RunGroup.created_at,
        )
        .join(eligible, eligible.c.group_id == RunGroup.group_id)
        .cte("eligible_cohort_groups")
    )
    page = (
        sa.select(eligible_groups)
        .order_by(eligible_groups.c.created_at, eligible_groups.c.group_id)
        .limit(limit)
        .offset(offset)
        .cte("cohort_member_page")
    )
    snapshot_row = (
        await session.execute(
            sa.select(
                sa.exists(
                    sa.select(eligible_groups.c.group_id).where(
                        eligible_groups.c.group_id == group_id
                    )
                ).label("anchor_eligible"),
                sa.select(sa.func.count())
                .select_from(eligible_groups)
                .scalar_subquery()
                .label("run_count"),
                sa.select(sa.func.count(sa.distinct(eligible_groups.c.submitted_by)))
                .select_from(eligible_groups)
                .scalar_subquery()
                .label("contributor_count"),
                sa.select(
                    sa.func.array_agg(
                        aggregate_order_by(
                            page.c.group_id,
                            page.c.created_at,
                            page.c.group_id,
                        )
                    )
                )
                .select_from(page)
                .scalar_subquery()
                .label("member_group_ids"),
                sa.select(
                    sa.func.array_agg(
                        aggregate_order_by(
                            page.c.submitted_by,
                            page.c.created_at,
                            page.c.group_id,
                        )
                    )
                )
                .select_from(page)
                .scalar_subquery()
                .label("member_submitters"),
                sa.select(
                    sa.func.array_agg(
                        aggregate_order_by(
                            page.c.created_at,
                            page.c.created_at,
                            page.c.group_id,
                        )
                    )
                )
                .select_from(page)
                .scalar_subquery()
                .label("member_created_ats"),
            )
        )
    ).one()
    (
        anchor_eligible,
        run_count,
        contributor_count,
        member_group_ids,
        member_submitters,
        member_created_ats,
    ) = snapshot_row
    if anchor_eligible is not True:
        raise RunGroupCohortIneligible(
            "Not comparable: every run must finish with a graded result."
        )
    members = [
        RunGroupCohortMemberRead(
            group_id=member_group_id,
            submitted_by=member_submitter,
            created_at=member_created_at,
        )
        for member_group_id, member_submitter, member_created_at in zip(
            member_group_ids or (),
            member_submitters or (),
            member_created_ats or (),
            strict=True,
        )
    ]
    return RunGroupCohortRead(
        comparison_fingerprint=RunGroupComparisonFingerprintRead(
            version=anchor.comparison_fingerprint_version,
            digest=anchor.comparison_fingerprint_digest,
        ),
        contributor_count=contributor_count,
        run_count=run_count,
        limit=limit,
        offset=offset,
        members=members,
    )


def _has_started(job: JobSubmission) -> bool:
    """Its agent container runs, or it has moved on to grading; a Batch trial still
    placing, waiting on quota or booting its agent VM has not."""
    if job.external_ref is None:
        return False
    placed = run_group_phase_stage(job.environment, job.status, job.external_ref)
    if placed is None:
        return False
    phase, stage = placed
    return phase == "grader" or stage is SandboxStage.RUNNING


async def cancel_run_group(
    session: AsyncSession, group_id: UUID, principal: Principal
) -> None:
    """Cancel queued work and let started campaign trials finish grading.
    Outside campaigns, also stop a Batch grader that hasn't started."""
    group = await session.scalar(
        sa.select(RunGroup).where(RunGroup.group_id == group_id).with_for_update()
    )
    if not can_read_run_group(group, principal):
        raise RunGroupNotFound(f"no run group {group_id}")
    await request_group_cancel(
        session, group, cancel_unstarted_graders=group.campaign_id is None
    )
    if group.campaign_id is not None:
        from ge_api.services.campaigns import store_starter_may_end
        from ge_api.services.score_projection import project_before_locks

        # Settle the cancellation's own jobs before the campaign stage, then lock the
        # campaign so the starter's answer is computed from the committed group set.
        await project_before_locks(session)
        await lock_campaigns(session, {group.campaign_id}, ending=True)
        await store_starter_may_end(session, group.campaign_id)
    await session.commit()


async def pause_run_group(
    session: AsyncSession, group_id: UUID, principal: Principal
) -> None:
    """Hold queued trials and retries. Started trials finish and grade."""
    group = await session.scalar(
        sa.select(RunGroup).where(RunGroup.group_id == group_id).with_for_update()
    )
    # Review finding shown invalid: `can_read_run_group` is the owner-or-admin control
    # rule cancel uses, not the share-aware read (`can_see_run_group`); a reader who
    # does not own the group gets 404 (`test_pause_holds_a_group_until_its_owner...`).
    if not can_read_run_group(group, principal):
        raise RunGroupNotFound(f"no run group {group_id}")
    if group.cancel_requested_at is not None:
        raise RunGroupRefused("a cancelled run group cannot be paused")
    # Review finding answered: a paused campaign group keeps its claimed tasks, the
    # owner's decision (2026-11-03); it pins only its own claimed range, and an admin
    # can still end a fired campaign through group cancel.
    # Review finding shown invalid: a paused group holds no more than the same group
    # queued behind a `max_concurrency` of 1, which admission already rules out each
    # pass, so a pause adds no new growth and gets no per-user quota.
    if group.paused_at is None:
        # The run-group summary trigger queues this change in the same commit.
        group.paused_at = datetime.now(UTC)
        wake_dispatcher_on_commit(session.sync_session)
    await session.commit()


async def resume_run_group(
    session: AsyncSession, group_id: UUID, principal: Principal
) -> None:
    """Release paused trials to the dispatcher and admission pass."""
    group = await session.scalar(
        sa.select(RunGroup).where(RunGroup.group_id == group_id).with_for_update()
    )
    if not can_read_run_group(group, principal):
        raise RunGroupNotFound(f"no run group {group_id}")
    if group.paused_at is not None:
        group.paused_at = None
        wake_dispatcher_on_commit(session.sync_session)
    await session.commit()


async def operator_cancel_run_group(
    session: AsyncSession, group_id: UUID, principal: Principal
) -> None:
    """Stop current children and future retries without returning private group data."""
    if not principal.is_admin:
        raise RunGroupForbidden("operator cancellation requires admin")
    group = await session.scalar(
        sa.select(RunGroup).where(RunGroup.group_id == group_id).with_for_update()
    )
    if group is None:
        raise RunGroupNotFound("no run group")
    await request_group_cancel(session, group, include_running=True)
    await session.commit()


async def request_group_cancel(
    session: AsyncSession,
    group: RunGroup,
    *,
    include_running: bool = False,
    cancel_unstarted_graders: bool = False,
) -> None:
    """Record group cancellation; operators may also stop current running children.
    The caller holds the group lock, authorizes the request and commits."""
    # The owner route selects grader cancellation by campaign membership. Only the
    # operator route sets include_running, and campaign end and deletion use defaults.
    await request_groups_cancel(
        session,
        [group],
        include_running=include_running,
        cancel_unstarted_graders=cancel_unstarted_graders,
    )


async def request_groups_cancel(
    session: AsyncSession,
    groups: Sequence[RunGroup],
    *,
    include_running: bool = False,
    cancel_unstarted_graders: bool = False,
) -> None:
    """Cancel the caller's locked groups and register their commit work together."""
    if not groups:
        return
    jobs = await _lock_for_run_end(session, groups)
    # A cancel settles a failed job awaiting retry. Read its group before stamping.
    open_groups = (
        await unsettled_group_ids(session, {gid for gid, _ in jobs}) if jobs else set()
    )
    requested_at = datetime.now(UTC)
    wake_grader = False
    by_id = {group.group_id: group for group in groups}
    for group in groups:
        if group.cancel_requested_at is None:
            group.cancel_requested_at = requested_at
            wake_grader = cancel_unstarted_graders
    unstarted = {
        job.job_id
        for _, job in jobs
        if job.status not in _TERMINAL and not _has_started(job)
    }
    batch_unstarted = {
        job.job_id
        for _, job in jobs
        if job.job_id in unstarted
        and job.environment == RunnerEnvironment.GCPBATCH.value
    }
    if not include_running and batch_unstarted:
        # A worker can publish its grader to the durable handle before external_ref.
        # The grader must still get the worker's started check, never a force stamp.
        grading = await session.scalars(
            sa.select(JobSubmission.job_id).where(
                JobSubmission.job_id == sa.any_(uuid_array(batch_unstarted)),
                durable_batch_handle()["phase"].astext == BatchPhase.GRADER.value,
            )
        )
        unstarted.difference_update(grading)
    for group_id, job in jobs:
        failed = (
            job.status is RunStatus.FAILED or job.terminal_status is RunStatus.FAILED
        )
        # The Batch worker decides whether a grader can still be stopped. Operator
        # cancellation stops running children through the existing per-job path.
        if (
            job.job_id in unstarted
            or failed
            or (include_running and job.status not in _TERMINAL)
        ):
            job.cancel_requested_at = job.cancel_requested_at or requested_at
        elif (
            cancel_unstarted_graders
            and job.environment == RunnerEnvironment.GCPBATCH.value
            and job.status not in _TERMINAL
            and job.terminal_status is None
            and job.cancel_requested_at is None
            and job.batch_grader_cancel_requested_at is None
        ):
            job.batch_grader_cancel_requested_at = by_id[group_id].cancel_requested_at
            wake_grader = True
    if wake_grader:
        wake_dispatcher_on_commit(session.sync_session)
    if open_groups:
        # The commit rechecks each run under lock, including its settled siblings.
        ask_at_commit(session, {job.job_id for gid, job in jobs if gid in open_groups})


async def _lock_for_run_end(
    session: AsyncSession, groups: Sequence[RunGroup]
) -> Sequence[tuple[UUID, JobSubmission]]:
    """Lock current jobs in job ID order after the group rows and before board marks."""
    current = RunGroupAttemptCurrentExecution
    slot = RunGroupAttemptSlot
    pairs = (
        sa.select(slot.group_id, current.job_id)
        .join(current, current.slot_id == slot.slot_id)
        .where(slot.group_id == sa.any_(uuid_array(group.group_id for group in groups)))
        .distinct()
        .subquery()
    )
    locked = await session.execute(
        sa.select(pairs.c.group_id, JobSubmission)
        .options(sa.orm.raiseload("*"))
        .join(JobSubmission, JobSubmission.job_id == pairs.c.job_id)
        .order_by(JobSubmission.job_id)
        .with_for_update(key_share=True, of=JobSubmission)
    )
    return locked.tuples().all()


async def fail_fast_queued_run_group_siblings(
    session: AsyncSession,
    *,
    source_job: JobSubmission,
    root_reason: str,
) -> RunGroupFailFastResult | None:
    """Terminally cancel unstarted siblings after a proven lane failure."""
    group_id = await session.scalar(
        sa.select(RunGroupAttemptExecution.group_id)
        .where(RunGroupAttemptExecution.job_id == source_job.job_id)
        .distinct()
    )
    if group_id is None:
        return None
    siblings = tuple(
        (
            await session.scalars(
                sa.select(JobSubmission)
                .join(
                    RunGroupAttemptCurrentExecution,
                    RunGroupAttemptCurrentExecution.job_id == JobSubmission.job_id,
                )
                .join(
                    RunGroupAttemptSlot,
                    RunGroupAttemptSlot.slot_id
                    == RunGroupAttemptCurrentExecution.slot_id,
                )
                .where(
                    RunGroupAttemptSlot.group_id == group_id,
                    JobSubmission.job_id != source_job.job_id,
                    JobSubmission.status == RunStatus.PENDING,
                    JobSubmission.terminal_status.is_(None),
                    JobSubmission.cancel_requested_at.is_(None),
                )
                .order_by(JobSubmission.job_id)
                .with_for_update(key_share=True)
            )
        ).unique()
    )
    finished_at = datetime.now(UTC)
    for sibling in siblings:
        # Review: the caller is Docker-only and group jobs and retries share its lane;
        # runner-image holds belong to the GCP Batch lane.
        sibling.status = RunStatus.CANCELLED
        sibling.last_error = root_reason
        sibling.finished_at = finished_at
    await session.flush()
    return RunGroupFailFastResult(
        group_id=group_id,
        cancelled_job_ids=tuple(sibling.job_id for sibling in siblings),
    )


def _target_representative_job_subquery(group_ids: tuple[UUID, ...]) -> sa.Subquery:
    """One initial job id per `(group_id, target_ordinal)` so retry children never
    mask another target's launch configuration."""
    # Review finding (filter purged launches) shown invalid: switching the initial
    # job can change the target's launch judge. Effort and funding type are launch
    # labels too. The overlay stays in detail behind group_viewer_owns.
    return (
        sa.select(
            RunGroupAttemptSlot.group_id,
            RunGroupAttemptSlot.target_ordinal,
            sa.func.min(sa.cast(RunGroupAttemptInitialJob.job_id, sa.Text))
            .cast(sa.Uuid)
            .label("job_id"),
        )
        .join(
            RunGroupAttemptInitialJob,
            RunGroupAttemptInitialJob.slot_id == RunGroupAttemptSlot.slot_id,
        )
        .where(RunGroupAttemptSlot.group_id.in_(group_ids))
        .group_by(RunGroupAttemptSlot.group_id, RunGroupAttemptSlot.target_ordinal)
        .subquery()
    )


def _skill_overlays_query(
    group_ids: tuple[UUID, ...],
) -> sa.Select[tuple[UUID, dict[str, Any] | None]]:
    """Select each group's target launch configs ordered by `(group_id, ordinal)`."""
    initial_job = _target_representative_job_subquery(group_ids)
    return (
        sa.select(RunGroupTarget.group_id, JobSubmission.harbor_job_config)
        .outerjoin(
            initial_job,
            sa.and_(
                initial_job.c.group_id == RunGroupTarget.group_id,
                initial_job.c.target_ordinal == RunGroupTarget.ordinal,
            ),
        )
        .outerjoin(JobSubmission, JobSubmission.job_id == initial_job.c.job_id)
        .where(RunGroupTarget.group_id.in_(group_ids))
        .order_by(RunGroupTarget.group_id, RunGroupTarget.ordinal)
    )


def _shown_job(group_id: Any, audit: tuple[UUID, ...]) -> sa.ColumnElement[bool]:
    """A shared projection uses surviving jobs. Direct audit reads include purges."""
    kept = JobSubmission.purged_at.is_(None)
    return sa.or_(kept, group_id.in_(audit)) if audit else kept


async def _package_target_rosters(
    session: AsyncSession,
    targets: set[tuple[UUID, int]],
    *,
    audit: tuple[UUID, ...] = (),
) -> dict[tuple[UUID, int], tuple[str, list[RunGroupSeatRead]]]:
    """Read agreed package lineups from the group's retained completed executions."""
    if not targets:
        return {}
    slot = RunGroupAttemptSlot
    rows = await session.execute(
        sa.select(
            slot.group_id,
            slot.target_ordinal,
            Trial.trial_id,
            *MEMBER_FACTS,
            TrialTeamMember.role,
            TrialTeamMember.labels,
        )
        .select_from(slot)
        .join(
            RunGroupAttemptExecution, RunGroupAttemptExecution.slot_id == slot.slot_id
        )
        .join(Trial, Trial.job_id == RunGroupAttemptExecution.job_id)
        .outerjoin(TrialTeamMember, TrialTeamMember.trial_id == Trial.trial_id)
        .join(JobSubmission, JobSubmission.job_id == Trial.job_id)
        .where(
            sa.tuple_(slot.group_id, slot.target_ordinal).in_(targets),
            _shown_job(slot.group_id, audit),
            Trial.finished_at.is_not(None),
            sa.func.jsonb_typeof(JobSubmission.harbor_job_config[START_SH_KEY])
            == "object",
        )
        .order_by(slot.group_id, slot.target_ordinal, Trial.trial_id)
    )
    by_trial: dict[tuple[UUID, int, UUID], list[Mapping[str, Any]]] = {}
    for row in rows:
        members = by_trial.setdefault(
            (row.group_id, row.target_ordinal, row.trial_id), []
        )
        if row._mapping["seat_name"] is not None:
            members.append(dict(row._mapping))
    by_target: dict[tuple[UUID, int], dict[str, list[RunGroupSeatRead]]] = {}
    missing_lineup: set[tuple[UUID, int]] = set()
    for (group_id, ordinal, _), members in by_trial.items():
        key = (group_id, ordinal)
        lineup = team_lineup(member_seat_config_map(members))
        if lineup is None:
            missing_lineup.add(key)
            continue
        seats, digest = lineup
        target = by_target.setdefault(key, {})
        metadata = {
            member["seat_name"].strip(): {
                "role": member["role"],
                "labels": member["labels"],
            }
            for member in members
        }
        roster = {
            name: RunGroupSeatRead.model_validate(
                {**seat, "seat_name": name, **metadata[name]}
            )
            for name, seat in seats.items()
        }
        if digest not in target:
            target[digest] = list(roster.values())
            continue
        for agreed in target[digest]:
            observed = roster[agreed.seat_name]
            if agreed.role != observed.role:
                agreed.role = None
            if agreed.labels != observed.labels:
                agreed.labels = {}
    return {
        key: next(iter(lineups.items()))
        for key, lineups in by_target.items()
        if key not in missing_lineup and len(lineups) == 1
    }


async def group_skill_overlays(
    session: AsyncSession, group_ids: tuple[UUID, ...]
) -> dict[UUID, RunSkillOverlayRead]:
    """The frozen skill overlay of each group's lowest-ordinal target, if any."""
    if not group_ids:
        return {}
    rows = (await session.execute(_skill_overlays_query(group_ids))).all()
    overlays: dict[UUID, RunSkillOverlayRead] = {}
    seen: set[UUID] = set()
    for group_id, config in rows:
        if group_id in seen:
            continue
        seen.add(group_id)
        if (overlay := skill_overlay_read(config or {})) is not None:
            overlays[group_id] = overlay
    return overlays


async def _run_group_reads(
    session: AsyncSession,
    groups: tuple[RunGroup, ...],
    *,
    principal: Principal | None = None,
) -> list[RunGroupRead]:
    """Batch the requested groups' current state and retained metrics, withheld
    where *principal* (None: the group's shared audience) cannot open the trials."""
    if not groups:
        return []
    before = await _trial_data_visibility(
        session, groups, principal=principal, trial_data_visible=None
    )
    return await _with_trial_access(
        session,
        groups,
        await _calculated_reads(session, groups, principal=principal),
        principal=principal,
        trial_data_visible=None,
        visible_before=before,
    )


async def _calculated_reads(
    session: AsyncSession,
    groups: tuple[RunGroup, ...],
    *,
    principal: Principal | None,
) -> list[RunGroupRead]:
    """Each group's current state and retained metrics before trial access is applied;
    *principal* (None: the group's list audience) sets which newer versions it names."""
    if not groups:
        return []
    group_ids = tuple(group.group_id for group in groups)
    audit = tuple(
        group.group_id for group in groups if group_viewer_owns(group, principal)
    )
    # An execution keeps its slot's task_id though its regrade may grade a newer
    # version, so these reads join trials by job_id; trial-page regrades are not here.
    lineage_jobs = (
        sa.select(
            RunGroupAttemptExecution.group_id,
            RunGroupAttemptExecution.task_id,
            RunGroupAttemptExecution.job_id,
        )
        .join(JobSubmission, JobSubmission.job_id == RunGroupAttemptExecution.job_id)
        .where(
            RunGroupAttemptExecution.group_id.in_(group_ids),
            _shown_job(RunGroupAttemptExecution.group_id, audit),
        )
        .distinct()
        .subquery()
    )
    current_jobs = (
        sa.select(
            RunGroupAttemptSlot.group_id,
            RunGroupAttemptSlot.task_id,
            RunGroupAttemptCurrentExecution.job_id,
        )
        .join(
            RunGroupAttemptCurrentExecution,
            RunGroupAttemptCurrentExecution.slot_id == RunGroupAttemptSlot.slot_id,
        )
        .where(RunGroupAttemptSlot.group_id.in_(group_ids))
        .distinct()
        .subquery()
    )
    lineage_job_slots = (
        sa.select(
            RunGroupAttemptExecution.group_id,
            RunGroupAttemptExecution.task_id,
            RunGroupAttemptExecution.job_id,
            sa.func.count().label("slot_count"),
        )
        .where(RunGroupAttemptExecution.group_id.in_(group_ids))
        .group_by(
            RunGroupAttemptExecution.group_id,
            RunGroupAttemptExecution.task_id,
            RunGroupAttemptExecution.job_id,
        )
        .subquery()
    )
    current_job_slots = (
        sa.select(
            RunGroupAttemptSlot.group_id,
            RunGroupAttemptSlot.task_id,
            RunGroupAttemptCurrentExecution.job_id,
            sa.func.count().label("slot_count"),
        )
        .join(
            RunGroupAttemptCurrentExecution,
            RunGroupAttemptCurrentExecution.slot_id == RunGroupAttemptSlot.slot_id,
        )
        .where(RunGroupAttemptSlot.group_id.in_(group_ids))
        .group_by(
            RunGroupAttemptSlot.group_id,
            RunGroupAttemptSlot.task_id,
            RunGroupAttemptCurrentExecution.job_id,
        )
        .subquery()
    )
    metric_jobs = (
        sa.select(
            current_job_slots.c.group_id,
            current_job_slots.c.task_id,
            current_job_slots.c.job_id,
        )
        .join(
            lineage_job_slots,
            sa.and_(
                lineage_job_slots.c.group_id == current_job_slots.c.group_id,
                lineage_job_slots.c.task_id == current_job_slots.c.task_id,
                lineage_job_slots.c.job_id == current_job_slots.c.job_id,
            ),
        )
        .join(JobSubmission, JobSubmission.job_id == current_job_slots.c.job_id)
        .where(
            _shown_job(current_job_slots.c.group_id, audit),
            sa.or_(
                current_job_slots.c.slot_count == lineage_job_slots.c.slot_count,
                # A succeeded job keeps its trials for the slots it still runs.
                JobSubmission.status == RunStatus.SUCCEEDED,
            ),
        )
        .subquery()
    )
    representative_jobs = (
        sa.select(
            RunGroupJob.group_id,
            RunGroupJob.task_id,
            sa.func.min(sa.cast(RunGroupJob.job_id, sa.Text))
            .cast(sa.Uuid)
            .label("job_id"),
        )
        .join(JobSubmission, JobSubmission.job_id == RunGroupJob.job_id)
        .where(
            RunGroupJob.group_id.in_(group_ids), _shown_job(RunGroupJob.group_id, audit)
        )
        .group_by(RunGroupJob.group_id, RunGroupJob.task_id)
        .subquery()
    )
    # 430: each target reads an initial child job of its own slots -- a retry
    # child carries one target, so a group-wide pick misreads the rest.
    target_representative_job = _target_representative_job_subquery(group_ids)
    target_rows = (
        await session.execute(
            sa.select(
                RunGroupTarget.group_id,
                RunGroupTarget.ordinal.label("target_ordinal"),
                RunGroupTarget.harness,
                RunGroupTarget.model_name,
                RunGroupTarget.harness_version,
                RunGroupTarget.lineup_digest,
                JobSubmission.job_id,
                JobSubmission.harbor_job_config,
                JobSubmission.credential_source,
            )
            .outerjoin(
                target_representative_job,
                sa.and_(
                    target_representative_job.c.group_id == RunGroupTarget.group_id,
                    target_representative_job.c.target_ordinal
                    == RunGroupTarget.ordinal,
                ),
            )
            .outerjoin(
                JobSubmission,
                JobSubmission.job_id == target_representative_job.c.job_id,
            )
            .where(RunGroupTarget.group_id.in_(group_ids))
            .order_by(RunGroupTarget.group_id, RunGroupTarget.ordinal)
        )
    ).all()
    launch_snapshot_by_target: dict[
        tuple[UUID, int], tuple[UUID, dict[str, Any], CredentialSource | None]
    ] = {
        (row.group_id, row.target_ordinal): (
            row.job_id,
            row.harbor_job_config or {},
            row.credential_source,
        )
        for row in target_rows
        if row.job_id is not None
    }
    team_group_ids = {row.group_id for row in target_rows if row.lineup_digest}
    seats_by_target: dict[tuple[UUID, int], list[RunGroupSeatRead]] = {}
    if team_group_ids:
        seat = RunGroupTeamTargetSeat
        for seat_row in await session.scalars(
            sa.select(seat)
            .where(seat.group_id.in_(team_group_ids))
            .order_by(seat.group_id, seat.target_ordinal, seat.seat_name)
        ):
            seats_by_target.setdefault(
                (seat_row.group_id, seat_row.target_ordinal), []
            ).append(RunGroupSeatRead.model_validate(seat_row))
    package_targets = await _package_target_rosters(
        session,
        {
            (row.group_id, row.target_ordinal)
            for row in target_rows
            if row.lineup_digest is None
            and (row.group_id, row.target_ordinal) not in seats_by_target
            and package_launch(row.harbor_job_config or {}) is not None
        },
        audit=audit,
    )
    judge_by_job_id: dict[UUID, JudgeSelectorsRead] = await judge_selectors_for_jobs(
        session, (job_id for job_id, _, _ in launch_snapshot_by_target.values())
    )
    quota_paced_rows = (
        await session.execute(
            sa.select(
                RunGroupPlacementDecision.group_id,
                RunGroupPlacementDecision.quota_paced_metric,
                RunGroupPlacementDecision.quota_paced_headroom,
                RunGroupPlacementDecision.quota_paced_limit,
                RunGroupPlacementDecision.quota_paced_wave_size,
                RunGroupPlacementDecision.quota_paced_group_size,
                RunGroupPlacementDecision.region,
                RunGroupPlacementDecision.machine_type,
            ).where(RunGroupPlacementDecision.group_id.in_(group_ids))
        )
    ).all()
    quota_paced_by_group: dict[UUID, dict[str, Any] | None] = {
        group_id: (
            None
            if group_size is None
            else {
                "metric": metric,
                "headroom": headroom,
                "limit": limit,
                "wave_size": wave_size,
                "group_size": group_size,
            }
        )
        for group_id, metric, headroom, limit, wave_size, group_size, _, _ in (
            quota_paced_rows
        )
    }
    stockout_by_group = await _stockouts_by_group(
        session,
        {row.group_id: (row.region, row.machine_type) for row in quota_paced_rows},
    )
    # A job on another version than its slot's names it only to a reader who can view
    # it; a stored row's reader is its group's list audience, one branch per audience.
    audiences: dict[UUID | None, tuple[Principal | None, list[UUID]]] = {}
    if principal is None:
        for group in groups:
            audience, benchmark_id = _group_list_audience(group)
            audiences.setdefault(benchmark_id, (audience, []))[1].append(group.group_id)
    version_readable = (
        slot_version_readable(principal, JobSubmission.task_id, current_jobs.c.task_id)
        if principal is not None
        else sa.or_(
            *(
                sa.and_(
                    current_jobs.c.group_id.in_(ids),
                    slot_version_readable(
                        audience,
                        JobSubmission.task_id,
                        current_jobs.c.task_id,
                        benchmark_id=benchmark_id,
                    ),
                )
                for benchmark_id, (audience, ids) in audiences.items()
            )
        )
    )
    child_rows = await session.execute(
        sa.select(
            current_jobs.c.group_id,
            current_jobs.c.task_id,
            Task.org,
            Task.name,
            Task.version,
            DraftRevision.sequence,
            sa.func.coalesce(representative_jobs.c.job_id, current_jobs.c.job_id).label(
                "representative_job_id"
            ),
            current_jobs.c.job_id.label("current_job_id"),
            JobSubmission.task_id.label("current_job_task_id"),
            JobSubmission.status,
            JobSubmission.terminal_status,
            JobSubmission.last_error,
            JobSubmission.failure_stage,
            JobSubmission.failure_reason,
            JobSubmission.environment,
            JobSubmission.external_ref,
            JobSubmission.wait_reason,
        )
        .join(JobSubmission, JobSubmission.job_id == current_jobs.c.job_id)
        .join(Task, Task.task_id == current_jobs.c.task_id)
        .outerjoin(
            RunGroupTaskRevision,
            sa.and_(
                RunGroupTaskRevision.group_id == current_jobs.c.group_id,
                RunGroupTaskRevision.task_id == current_jobs.c.task_id,
            ),
        )
        .outerjoin(
            DraftRevision, DraftRevision.revision_id == RunGroupTaskRevision.revision_id
        )
        .outerjoin(
            representative_jobs,
            sa.and_(
                representative_jobs.c.group_id == current_jobs.c.group_id,
                representative_jobs.c.task_id == current_jobs.c.task_id,
            ),
        )
        .join(
            RunGroupTask,
            sa.and_(
                RunGroupTask.group_id == current_jobs.c.group_id,
                RunGroupTask.task_id == current_jobs.c.task_id,
            ),
        )
        .where(_shown_job(current_jobs.c.group_id, audit))
        .order_by(current_jobs.c.group_id, RunGroupTask.ordinal, current_jobs.c.job_id)
    )
    children = child_rows.all()
    # Asked only when a job ran another version than its slot's, so any other read
    # looks grants up once, in its access statement.
    moved = [
        row.current_job_id
        for row in children
        if row.current_job_task_id not in (None, row.task_id)
    ]
    viewable: set[tuple[UUID, UUID, UUID]] = set()
    if moved:
        rows = await session.execute(
            sa.select(
                current_jobs.c.group_id,
                current_jobs.c.task_id,
                current_jobs.c.job_id,
            )
            .join(JobSubmission, JobSubmission.job_id == current_jobs.c.job_id)
            .where(current_jobs.c.job_id.in_(moved), version_readable)
        )
        viewable.update(rows.tuples().all())
    trial_summaries = (
        sa.select(
            Trial.job_id,
            sa.func.jsonb_agg(Trial.harbor_payload[RETAINED_METRICS_KEY]).label(
                "metrics"
            ),
        )
        .where(Trial.job_id.in_(sa.select(lineage_jobs.c.job_id)))
        .group_by(Trial.job_id)
        .subquery()
    )
    retained_jobs = await session.execute(
        _retained_jobs_query(lineage_jobs, metric_jobs, trial_summaries)
    )
    # A standalone grade belongs to no execution. Keep its outcome when its source
    # disappears, without restoring the source job's spend, usage or child id.
    shared_ids = tuple(set(group_ids).difference(audit))
    if shared_ids:
        metric_jobs = sa.union(
            sa.select(metric_jobs), surviving_regrades(shared_ids)
        ).subquery()
    # The real-data plan repeated this aggregate 1,446 times beneath a nested loop.
    # Materialization computes it once before the outcome count consumes it.
    reward_statuses = (
        sa.select(
            TrialReward.trial_id,
            sa.func.bool_or(TrialReward.status == "scored").label("has_scored"),
            sa.func.bool_or(TrialReward.status == "errored").label("has_errored"),
        )
        .join(Trial, Trial.trial_id == TrialReward.trial_id)
        .join(metric_jobs, metric_jobs.c.job_id == Trial.job_id)
        .group_by(TrialReward.trial_id)
        .cte("run_group_reward_statuses")
        .prefix_with("MATERIALIZED")
    )
    trial_outcomes = (
        sa.select(
            metric_jobs.c.group_id,
            metric_jobs.c.task_id,
            metric_jobs.c.job_id,
            outcome_class(
                Trial,
                errored=Trial.trial_id.in_(
                    sa.select(reward_statuses.c.trial_id).where(
                        reward_statuses.c.has_errored
                    )
                ),
                scored=Trial.trial_id.in_(
                    sa.select(reward_statuses.c.trial_id).where(
                        reward_statuses.c.has_scored
                    )
                ),
            ).label("outcome"),
            (Trial.harbor_payload[SCORE_REASON_KEY].astext == NO_ANSWER).label(
                "no_answer"
            ),
            (Trial.harbor_payload[SCORE_REASON_KEY].astext == REFUSAL).label("refusal"),
            Trial.trial_id,
            Trial.evaluation_config_digest.is_(None).label("unrecorded"),
            Trial.evaluation_config_unrecorded.label("unrecorded_reason"),
        )
        .join(Trial, Trial.job_id == metric_jobs.c.job_id)
        .subquery()
    )
    # The leaderboard counts a regrade in place of the trial it replaced (Devin review).
    counted = sa.orm.aliased(Trial)
    unrecorded_outcomes = await session.execute(
        sa.select(
            trial_outcomes.c.group_id,
            trial_outcomes.c.unrecorded_reason,
            sa.func.count(),
        )
        .join(counted, counted.trial_id == trial_outcomes.c.trial_id)
        .where(trial_outcomes.c.unrecorded, leaderboard_counted_trial(counted))
        .group_by(trial_outcomes.c.group_id, trial_outcomes.c.unrecorded_reason)
    )
    unrecorded_by_group: dict[UUID, dict[str | None, int]] = {}
    for group_id, reason, count in unrecorded_outcomes.all():
        unrecorded_by_group.setdefault(group_id, {})[reason] = count
    replaced = (
        await session.execute(
            sa.select(trial_outcomes.c.trial_id, trial_outcomes.c.group_id)
            .join(counted, counted.trial_id == trial_outcomes.c.trial_id)
            .where(~authoritative_trial(counted))
        )
    ).all()
    replaced_group = {trial_id: group_id for trial_id, group_id in replaced}
    regraded = await regraded_unrecorded(session, list(replaced_group))
    for original, reason in regraded.items():
        reasons = unrecorded_by_group.setdefault(replaced_group[original], {})
        reasons[reason] = reasons.get(reason, 0) + 1
    retained_outcomes = await session.execute(
        sa.select(
            trial_outcomes.c.group_id,
            trial_outcomes.c.task_id,
            trial_outcomes.c.job_id,
            sa.func.count().filter(trial_outcomes.c.outcome == "scored"),
            sa.func.count().filter(trial_outcomes.c.outcome == "void"),
            sa.func.count().filter(trial_outcomes.c.outcome == "unscored"),
            sa.func.count().filter(trial_outcomes.c.outcome == "failed"),
            sa.func.count().filter(
                sa.and_(
                    trial_outcomes.c.outcome == "scored",
                    trial_outcomes.c.no_answer.is_(True),
                )
            ),
            sa.func.count().filter(
                sa.and_(
                    trial_outcomes.c.outcome == "scored",
                    trial_outcomes.c.refusal.is_(True),
                )
            ),
        )
        .group_by(
            trial_outcomes.c.group_id,
            trial_outcomes.c.task_id,
            trial_outcomes.c.job_id,
        )
        # A child's void trials join across its jobs in this order (see retained_jobs).
        .order_by(
            trial_outcomes.c.group_id,
            trial_outcomes.c.task_id,
            trial_outcomes.c.job_id,
        )
    )
    by_group: dict[UUID, list[ChildStateProjection]] = {
        group.group_id: [] for group in groups
    }
    targets_by_group: dict[UUID, list[RunGroupTargetRead]] = {
        group.group_id: [] for group in groups
    }
    jobs_by_group: dict[UUID, list[RetainedJobProjection]] = {
        group.group_id: [] for group in groups
    }
    metric_jobs_by_group: dict[UUID, list[RetainedJobProjection]] = {
        group.group_id: [] for group in groups
    }
    attempts_by_group: dict[UUID, AttemptOutcomeCounts] = {
        group.group_id: AttemptOutcomeCounts() for group in groups
    }
    task_outcomes: dict[tuple[UUID, UUID], AttemptOutcomeCounts] = {}
    child_states: dict[tuple[UUID, UUID], tuple[UUID, list[ChildJobState]]] = {}
    child_phase_stages: dict[
        tuple[UUID, UUID], list[tuple[SandboxPhase, SandboxStage] | None]
    ] = {}
    current_job_ids: dict[tuple[UUID, UUID], list[UUID]] = {}
    current_job_tasks: dict[tuple[UUID, UUID], list[UUID | None]] = {}
    execution_phase_stages: dict[UUID, list[tuple[SandboxPhase, SandboxStage]]] = {
        group.group_id: [] for group in groups
    }
    task_labels: dict[tuple[UUID, UUID], tuple[str, int, int | None]] = {}
    for (
        group_id,
        task_id,
        task_org,
        task_name,
        task_version,
        draft_sequence,
        representative_job_id,
        current_job_id,
        current_job_task_id,
        status,
        terminal_status,
        last_error,
        failure_stage,
        failure_reason,
        environment,
        external_ref,
        wait_reason,
    ) in children:
        task_labels[(group_id, task_id)] = (
            f"{task_org}/{task_name}",
            task_version,
            draft_sequence,
        )
        _, statuses = child_states.setdefault(
            (group_id, task_id), (representative_job_id, [])
        )
        statuses.append(
            ChildJobState(
                status,
                terminal_status,
                last_error,
                cast(SandboxPhase | None, failure_stage),
                failure_reason,
            )
        )
        # 428: which VM (agent or grader) `stage` describes, so a run group's
        # progress can tell "grader booting" from "agent booting" apart.
        execution_stage = run_group_phase_stage(
            environment,
            status,
            external_ref,
            preflight_pending=wait_reason == "sandbox_preflight",
            publish_pending=wait_reason == "image_publish",
            runner_pending=wait_reason == "runner_image",
        )
        child_phase_stages.setdefault((group_id, task_id), []).append(execution_stage)
        if execution_stage is not None:
            execution_phase_stages[group_id].append(execution_stage)
        current_job_ids.setdefault((group_id, task_id), []).append(current_job_id)
        current_job_tasks.setdefault((group_id, task_id), []).append(
            current_job_task_id
            if current_job_task_id == task_id
            or (group_id, task_id, current_job_id) in viewable
            else None
        )
    for (group_id, task_id), (representative_job_id, statuses) in child_states.items():
        child_status = _task_child_status([state.status for state in statuses])
        current = current_job_ids[(group_id, task_id)]
        phase_stage = (
            earliest_phase_stage(child_phase_stages[(group_id, task_id)])
            # PENDING carries a stage only for a submit pre-flight hold (427
            # checking_images, 422 publishing); a plain queued job's is None.
            if child_status in (RunStatus.RUNNING, RunStatus.PENDING)
            else None
        )
        # The error, its own stage and reason, and the job they came from: one row.
        failed = (
            failed_execution(statuses, current) if child_status in _TERMINAL else None
        )
        failed_state = failed[0] if failed is not None else None
        error_job_id = failed[1] if failed is not None else None
        by_group[group_id].append(
            ChildStateProjection(
                read=RunGroupChildRead(
                    task_id=task_id,
                    task_name=task_labels[(group_id, task_id)][0],
                    task_version=task_labels[(group_id, task_id)][1],
                    draft_revision_sequence=task_labels[(group_id, task_id)][2],
                    job_id=representative_job_id,
                    # The drill-down opens the execution the status describes (166).
                    current_job_id=current[0] if len(current) == 1 else None,
                    current_job_task_id=(
                        current_job_tasks[(group_id, task_id)][0]
                        if len(current) == 1
                        else None
                    ),
                    status=child_status,
                    stage=phase_stage[1] if phase_stage is not None else None,
                    phase=phase_stage[0] if phase_stage is not None else None,
                    error=(
                        failed_state.last_error if failed_state is not None else None
                    ),
                    failure_stage=(
                        failed_state.failure_stage if failed_state is not None else None
                    ),
                    failure_reason=(
                        failed_state.failure_reason
                        if failed_state is not None
                        else None
                    ),
                ),
                durably_terminal=all(
                    state.status in _TERMINAL or state.terminal_status in _TERMINAL
                    for state in statuses
                ),
                error_job_id=error_job_id,
            )
        )
    overlay_by_group: dict[UUID, RunSkillOverlayRead | None] = {}
    trial_lineup_targets: dict[UUID, set[int]] = {}
    for target in target_rows:
        group_id, ordinal = target.group_id, target.target_ordinal
        harness, model_name = target.harness, target.model_name
        job_id, harbor_job_config, credential_source = launch_snapshot_by_target.get(
            (group_id, ordinal), (None, {}, None)
        )
        # One launch froze one overlay for every child, so any target's config says it.
        overlay_by_group.setdefault(group_id, skill_overlay_read(harbor_job_config))
        lineup_digest = target.lineup_digest
        seat_summary = seats_by_target.get((group_id, ordinal), [])
        if (roster := package_targets.get((group_id, ordinal))) is not None:
            lineup_digest, seat_summary = roster
            trial_lineup_targets.setdefault(group_id, set()).add(
                len(targets_by_group[group_id])
            )
        targets_by_group[group_id].append(
            RunGroupTargetRead(
                harness=harness,
                model_name=model_name,
                harness_version=target.harness_version,
                reasoning_effort=_target_reasoning_effort(
                    harbor_job_config, ordinal, harness
                ),
                model_provider=model_name.partition("/")[0] if model_name else None,
                credential_source=credential_source,
                judge=judge_by_job_id.get(job_id) if job_id is not None else None,
                lineup_digest=lineup_digest,
                seat_summary=seat_summary,
            )
        )
    retained_job_rows = retained_jobs.all()
    retained_costs = await retained_trial_cost_totals(
        session, [row.job_id for row in retained_job_rows if row.cost_usd is None]
    )
    for row in retained_job_rows:
        retained = _retained_job_projection(row, retained_costs)
        jobs_by_group[row.group_id].append(retained)
        if row.is_metric_authority:
            metric_jobs_by_group[row.group_id].append(retained)
    outcome_rows = retained_outcomes.all()
    listed = await void_trials_by_job(session, [row[2] for row in outcome_rows])
    regraded_ids = [
        t.trial_id for trials in listed.values() for t in trials if t.regraded
    ]
    regraded_no_answer = await regraded_no_answers(session, regraded_ids)
    regraded_refusal = await regraded_refusals(session, regraded_ids)
    task_voids: dict[tuple[UUID, UUID], list[VoidTrialRead]] = {}
    for (
        group_id,
        task_id,
        job_id,
        scored,
        void,
        unscored,
        failed,
        no_answer,
        refusal,
    ) in outcome_rows:
        trials = listed.get(job_id, [])
        net = net_of_reruns(
            TrialOutcomeCountsRead(
                scored=scored, void=void, unscored=unscored, failed=failed
            ),
            trials,
        )
        # A regraded trial's new grade lives in a job outside `metric_jobs`.
        no_answer += sum(t.trial_id in regraded_no_answer for t in trials if t.regraded)
        refusal += sum(t.trial_id in regraded_refusal for t in trials if t.regraded)
        counts = AttemptOutcomeCounts(
            net.scored, net.void, net.unscored, net.failed, no_answer, refusal
        )
        attempts_by_group[group_id] = _add_outcomes(attempts_by_group[group_id], counts)
        task_outcomes[(group_id, task_id)] = _add_outcomes(
            task_outcomes.get((group_id, task_id), AttemptOutcomeCounts()), counts
        )
        task_voids.setdefault((group_id, task_id), []).extend(
            trial for trial in trials if not (trial.rerun or trial.regraded)
        )
    # One indexed IN over the error jobs of the children this read already loaded;
    # a list row keeps its stored summary and reaches this only when one is missing.
    failure_trial_ids = await failure_trials(
        session,
        {
            item.error_job_id: item.read.error
            for projections in by_group.values()
            for item in projections
            if item.error_job_id is not None and item.read.error is not None
        },
        first=True,
    )
    for group_id, projections in by_group.items():
        by_group[group_id] = [
            ChildStateProjection(
                read=item.read.model_copy(
                    update={
                        "outcomes": _outcome_counts(
                            task_outcomes.get((group_id, item.read.task_id))
                        ),
                        "void_trials": task_voids.get(
                            (group_id, item.read.task_id), []
                        ),
                        "failure_trial_id": (
                            failure_trial_ids.get(item.error_job_id)
                            if item.error_job_id is not None
                            else None
                        ),
                    }
                ),
                durably_terminal=item.durably_terminal,
                error_job_id=item.error_job_id,
            )
            for item in projections
        ]
    agent_jobs_by_group = {
        group_id: _agent_metric_jobs(jobs) for group_id, jobs in jobs_by_group.items()
    }
    root_failures = {
        group.group_id: next(
            (
                child
                for child in by_group[group.group_id]
                if child.read.status is RunStatus.FAILED
                and child.read.error is not None
            ),
            None,
        )
        for group in groups
    }
    root_error_trials = {
        group_id: failure_trial_ids.get(child.error_job_id)
        for group_id, child in root_failures.items()
        if child is not None and child.error_job_id is not None
    }
    reads = [
        RunGroupRead(
            group_id=group.group_id,
            dataset_id=group.dataset_id,
            custom_benchmark_id=group.custom_benchmark_id,
            dataset_manifest_digest=group.dataset_manifest_digest,
            task_set_digest=group.task_set_digest,
            comparison_fingerprint=(
                RunGroupComparisonFingerprintRead(
                    version=group.comparison_fingerprint_version,
                    digest=group.comparison_fingerprint_digest,
                )
                if group.comparison_fingerprint_version is not None
                and group.comparison_fingerprint_digest is not None
                else None
            ),
            comparison_id=group.comparison_id,
            selected_task_count=group.selected_task_count,
            total_task_count=group.total_task_count,
            target_count=group.target_count,
            n_attempts=group.n_attempts,
            automatic_retry=RunGroupAutomaticRetryPolicyRead(
                max_retries=group.retry_max_retries,
                spend_ceiling_usd=group.retry_spend_ceiling_usd,
            ),
            planned_trial_count=group.planned_trial_count,
            submitted_by=group.submitted_by,
            created_at=group.created_at,
            cancel_requested_at=group.cancel_requested_at,
            paused_at=group.paused_at,
            environment=group.environment,
            trial_data_visible=True,
            max_concurrency=group.max_concurrency,
            root_error=(
                failure.read.error
                if (failure := root_failures[group.group_id]) is not None
                else None
            ),
            root_error_task_id=(
                root_failure.read.task_id
                if (root_failure := root_failures[group.group_id]) is not None
                else None
            ),
            root_error_trial_id=root_error_trials.get(group.group_id),
            targets=targets_by_group[group.group_id],
            skill_overlay=(
                overlay_by_group.get(group.group_id)
                if group_viewer_owns(group, principal)
                else None
            ),
            children=[child.read for child in by_group[group.group_id]],
            progress=_progress(
                [child.read for child in by_group[group.group_id]],
                execution_phase_stages[group.group_id],
            ),
            attempts=_attempts(group, attempts_by_group[group.group_id]),
            leaderboard_unrecorded=UnrecordedReasonCountRead.listed(
                unrecorded_by_group.get(group.group_id, {})
            ),
            elapsed_seconds=_elapsed_seconds(jobs_by_group[group.group_id]),
            cost_usd=_cost_usd(agent_jobs_by_group[group.group_id]),
            retained_metrics=retained_metrics_read(
                combine_summaries(
                    [
                        job.retained_metrics
                        or {
                            "missing_trajectory_inventory": True,
                            "known_cost_usd": job.cost_usd,
                        }
                        for job in agent_jobs_by_group[group.group_id]
                    ]
                )
            ),
            harbor_aggregates=(
                _harbor_aggregates(metric_jobs_by_group[group.group_id])
                if all(child.is_durably_terminal for child in by_group[group.group_id])
                else []
            ),
            quota_paced=_quota_paced(group, quota_paced_by_group.get(group.group_id)),
            stockout=(
                stockout_by_group.get(group.group_id)
                if _has_open_work(by_group[group.group_id])
                else None
            ),
        )
        for group in groups
    ]
    for read in reads:
        read._trial_lineup_targets = frozenset(
            trial_lineup_targets.get(read.group_id, ())
        )
    return reads


async def _with_trial_access(
    session: AsyncSession,
    groups: tuple[RunGroup, ...],
    reads: list[RunGroupRead],
    *,
    principal: Principal | None,
    trial_data_visible: Mapping[UUID, bool | None] | None,
    visible_before: Mapping[UUID, bool] | None = None,
) -> list[RunGroupRead]:
    """Withhold each read's trial-derived values unless its reader can open the trials
    now and in *visible_before*, the check taken before the values, when given."""
    visible = await _trial_data_visibility(
        session, groups, principal=principal, trial_data_visible=trial_data_visible
    )
    for index, (group, read) in enumerate(zip(groups, reads, strict=True)):
        shown = visible[group.group_id] and (visible_before or {}).get(
            group.group_id, True
        )
        reads[index] = read.model_copy(update={"trial_data_visible": shown})
        if not shown:
            # Review finding (withheld targets keep effort and judge) shown invalid: a
            # target's `reasoning_effort` and `judge` are the group's launch request,
            # set before any trial runs and computed from no trial, the same reason a
            # withheld read keeps child task and job ids.
            reads[index] = withhold_trial_derived_data(reads[index])
    return reads


async def _trial_data_visibility(
    session: AsyncSession,
    groups: tuple[RunGroup, ...],
    *,
    principal: Principal | None,
    trial_data_visible: Mapping[UUID, bool | None] | None,
) -> dict[UUID, bool]:
    """Whether each group's reader (None: its shared audience) can open its trials; a
    group missing from *trial_data_visible*, or None there, is checked here."""
    if principal is None:
        hidden_group_ids = await _hidden_shared_group_ids(session, groups)
        return {
            group.group_id: group.owner_only or group.group_id not in hidden_group_ids
            for group in groups
        }

    answered = {
        group_id: visible
        for group_id, visible in (trial_data_visible or {}).items()
        if visible is not None
    }
    checked_group_ids = {
        group.group_id
        for group in groups
        if principal.user_id != group.submitted_by and group.group_id not in answered
    }
    trial_ids_by_group = await _contributing_trial_ids(
        session, tuple(checked_group_ids), include_purged=principal.is_admin
    )
    checked_trial_ids = set().union(
        *(trial_ids_by_group.get(group_id, set()) for group_id in checked_group_ids)
    )
    hidden_trial_ids = await _hidden_trial_ids(session, checked_trial_ids, principal)
    hidden_job_group_ids = await _hidden_job_group_ids(
        session, tuple(checked_group_ids), principal
    )
    visible: dict[UUID, bool] = {}
    for group in groups:
        if principal.user_id == group.submitted_by:
            visible[group.group_id] = True
        elif group.group_id in answered:
            visible[group.group_id] = answered[group.group_id]
        else:
            # Review finding (partial per-reader sums leak) shown invalid:
            # one unreadable source or replacement withholds the whole group;
            # Zero stays shared until T83.
            visible[group.group_id] = (
                group.group_id not in hidden_job_group_ids
                and not bool(
                    hidden_trial_ids.intersection(
                        trial_ids_by_group.get(group.group_id, set())
                    )
                )
            )
    return visible


def _task_child_status(statuses: list[RunStatus]) -> RunStatus:
    for status in (
        RunStatus.RUNNING,
        RunStatus.PENDING,
        RunStatus.FAILED,
        RunStatus.CANCELLED,
        RunStatus.SUCCEEDED,
    ):
        if status in statuses:
            return status
    raise RunGroupRefused("task child has no current execution status")


def _outcome_counts(counts: AttemptOutcomeCounts | None) -> TrialOutcomeCountsRead:
    """A task's outcome tally as the API reads it; empty when it has no trials."""
    counts = counts or AttemptOutcomeCounts()
    return TrialOutcomeCountsRead(
        scored=counts.scored,
        void=counts.void,
        unscored=counts.unscored,
        failed=counts.failed,
    )


def _add_outcomes(
    left: AttemptOutcomeCounts, right: AttemptOutcomeCounts
) -> AttemptOutcomeCounts:
    """The sum of two outcome tallies."""
    return AttemptOutcomeCounts(
        left.scored + right.scored,
        left.void + right.void,
        left.unscored + right.unscored,
        left.failed + right.failed,
        left.no_answer + right.no_answer,
        left.refusal + right.refusal,
    )


def _attempts(group: RunGroup, outcomes: AttemptOutcomeCounts) -> RunGroupAttemptsRead:
    return RunGroupAttemptsRead(
        complete_count=(
            outcomes.scored + outcomes.void + outcomes.unscored + outcomes.failed
        ),
        scored_count=outcomes.scored,
        void_count=outcomes.void,
        unscored_count=outcomes.unscored,
        failed_count=outcomes.failed,
        no_answer_count=outcomes.no_answer,
        refusal_count=outcomes.refusal,
        total_count=group.planned_trial_count,
    )


def _elapsed_seconds(jobs: list[RetainedJobProjection]) -> float | None:
    if not jobs or any(
        row.started_at is None or row.finished_at is None for row in jobs
    ):
        return None
    started = [row.started_at for row in jobs if row.started_at is not None]
    finished = [row.finished_at for row in jobs if row.finished_at is not None]
    return (max(finished) - min(started)).total_seconds()


def _retained_jobs_query(
    lineage_jobs: Any, metric_jobs: Any, trial_summaries: Any
) -> sa.Select[Any]:
    """Select the job cost, retained metrics and partial-cost marker for a group."""
    return (
        sa.select(
            lineage_jobs.c.group_id,
            lineage_jobs.c.task_id,
            lineage_jobs.c.job_id,
            Job.cost_usd,
            JobSubmission.source_agent_job_id,
            Job.harbor_payload[RETAINED_METRICS_KEY].label("retained_metrics"),
            Job.harbor_payload[PARTIAL_TRIAL_COST_KEY]
            .as_boolean()
            .label("partial_trial_cost"),
            trial_summaries.c.metrics.label("trial_summaries"),
            Job.n_total_trials,
            Job.started_at,
            Job.finished_at,
            Job.harbor_payload["stats"]["evals"].label("harbor_evals"),
            sa.tuple_(
                lineage_jobs.c.group_id,
                lineage_jobs.c.task_id,
                lineage_jobs.c.job_id,
            )
            .in_(sa.select(metric_jobs))
            .label("is_metric_authority"),
        )
        .outerjoin(Job, Job.job_id == lineage_jobs.c.job_id)
        .outerjoin(trial_summaries, trial_summaries.c.job_id == lineage_jobs.c.job_id)
        .outerjoin(JobSubmission, JobSubmission.job_id == lineage_jobs.c.job_id)
        # Lists built from these rows are digested into the stored row, so their order
        # cannot follow the query plan.
        .order_by(
            lineage_jobs.c.group_id, lineage_jobs.c.task_id, lineage_jobs.c.job_id
        )
    )


def _retained_job_projection(
    row: Any, retained_costs: Mapping[UUID, float]
) -> RetainedJobProjection:
    """Decode one retained-jobs query row into a run-group projection."""
    return RetainedJobProjection(
        group_id=row.group_id,
        task_id=row.task_id,
        job_id=row.job_id,
        cost_usd=(
            row.cost_usd if row.cost_usd is not None else retained_costs.get(row.job_id)
        ),
        started_at=row.started_at,
        finished_at=row.finished_at,
        harbor_evals=row.harbor_evals,
        retained_metrics=row.retained_metrics
        or combine_trial_summaries(row.trial_summaries or [], row.n_total_trials),
        source_agent_job_id=row.source_agent_job_id,
        partial_trial_cost=row.partial_trial_cost is True,
    )


def _agent_metric_jobs(
    jobs: list[RetainedJobProjection],
) -> list[RetainedJobProjection]:
    """A grader-only retry shares its original agent's cost and usage once."""
    by_agent: dict[UUID, RetainedJobProjection] = {}
    receipts: dict[UUID, list[RetainedJobProjection]] = {}
    for row in jobs:
        source = row.source_agent_job_id or row.job_id
        receipts.setdefault(source, []).append(row)
        previous = by_agent.get(source)
        if previous is None or (
            row.retained_metrics is not None
            and (
                previous.retained_metrics is None
                or (previous.partial_trial_cost and not row.partial_trial_cost)
            )
        ):
            by_agent[source] = row
    combined = []
    for source, row in by_agent.items():
        recorded = _cost_usd(receipts[source])
        summary = row.retained_metrics
        if recorded == 0:
            recorded = (
                metric_number(
                    summary.get("known_cost_usd")
                    if summary.get("recorded_cost_scope") == "job"
                    else complete_metrics(summary).get("total_cost_usd")
                )
                if summary is not None
                else None
            )
        summary = with_recorded_job_cost(summary, recorded)
        if recorded is None and (
            summary is None or metric_number(summary.get("known_cost_usd")) is None
        ):
            partial_cost = max(
                (
                    r.cost_usd
                    for r in receipts[source]
                    if r.partial_trial_cost and r.cost_usd is not None
                ),
                default=None,
            )
            if partial_cost is not None:
                summary = {
                    **(
                        summary
                        or {
                            "total_trajectories": 0,
                            "missing_trajectory_inventory": True,
                        }
                    ),
                    "known_cost_usd": partial_cost,
                }
        combined.append(
            replace(
                row,
                cost_usd=recorded,
                retained_metrics=summary,
                partial_trial_cost=False,
            )
        )
    return combined


def _cost_usd(jobs: list[RetainedJobProjection]) -> float | None:
    """Count complete spend once per agent execution across grading retries."""
    by_agent: dict[UUID, float | None] = {}
    for row in jobs:
        source = row.source_agent_job_id or row.job_id
        cost = None if row.partial_trial_cost else row.cost_usd
        if (
            source not in by_agent
            or by_agent[source] is None
            or (by_agent[source] == 0 and cost is not None and cost > 0)
        ):
            by_agent[source] = cost
    if not by_agent or any(cost is None for cost in by_agent.values()):
        return None
    return sum(cost for cost in by_agent.values() if cost is not None)


def _harbor_aggregates(
    jobs: list[RetainedJobProjection],
) -> list[RunGroupHarborAggregateRead]:
    """Decode retained eval summaries without fetching full Harbor payloads."""
    aggregates: list[RunGroupHarborAggregateRead] = []
    for row in jobs:
        evals = row.harbor_evals
        if not isinstance(evals, Mapping):
            continue
        for eval_name, retained in evals.items():
            if not isinstance(eval_name, str) or not isinstance(retained, Mapping):
                continue
            try:
                aggregate = RunGroupHarborAggregateRead(
                    task_id=row.task_id,
                    job_id=row.job_id,
                    eval_name=eval_name,
                    metrics=retained.get("metrics", []),
                    pass_at_k=retained.get("pass_at_k", {}),
                )
            except ValidationError:
                continue
            aggregates.append(aggregate)
    return aggregates


def _target_reasoning_effort(
    harbor_job_config: dict[str, Any], ordinal: int, harness: str
) -> str | None:
    """The target's own child job's effort kwarg (430); a one-agent child (a retry)
    carries only this target, a matrix child carries every target in order."""
    entries = harbor_job_config.get("agents") or []
    index = slot_agent_index(entries, ordinal, 0)
    if index >= len(entries) or not isinstance(entries[index], dict):
        return None
    entry = entries[index]
    if entry.get("name") != harness:
        return None
    value = (entry.get("kwargs") or {}).get(reasoning_effort_kwarg(harness))
    return str(value) if value is not None else None


def _quota_console_url(project_id: str | None, metric: str) -> str | None:
    """The GCP quotas console filtered to `metric`, when the project is known."""
    if not project_id:
        return None
    return (
        "https://console.cloud.google.com/iam-admin/quotas"
        f"?project={project_id}&metric=compute.googleapis.com%2F{metric}"
    )


def stockout_read(
    machine_type: str,
    region: str,
    marks: Sequence[RunGroupStockoutMarkRead],
    now: datetime,
) -> RunGroupStockoutRead | None:
    """The marks still alive at *now*, reported as observed: the calculator and a stored
    row share this, so a stored read ages its marks out with no write and no timer."""
    ttl = timedelta(seconds=STOCKOUT_TTL_SECONDS)
    live = sorted(
        (mark for mark in marks if mark.observed_at + ttl > now),
        key=lambda mark: mark.zone,
    )
    if not live:
        return None
    seen = [mark.observed_at for mark in live]
    return RunGroupStockoutRead(
        machine_type=machine_type,
        region=region,
        zones=[mark.zone for mark in live],
        last_seen_at=max(seen),
        expires_in_seconds=(min(seen) + ttl - now).total_seconds(),
        marks=live,
    )


async def _stockouts_by_group(
    session: AsyncSession, decided: dict[UUID, tuple[str, str | None]]
) -> dict[UUID, RunGroupStockoutRead]:
    """Recent marks in each decision's region for its shape, reported as observed;
    the API has no placement settings, so it never judges the region full."""
    if not decided:
        return {}
    marks = await recent_zone_stockouts(session)
    if not marks:
        return {}
    # The marks age on the database clock, so their remaining life is measured on it.
    now = (await session.execute(sa.select(sa.func.now()))).scalar_one()
    out: dict[UUID, RunGroupStockoutRead] = {}
    for group_id, (region, machine_type) in decided.items():
        found = [
            RunGroupStockoutMarkRead(zone=zone, observed_at=at)
            for (zone, shape), at in marks.items()
            if shape == machine_type and zone.startswith(f"{region}-")
        ]
        if machine_type is not None and found:
            read = stockout_read(machine_type, region, found, now)
            if read is not None:
                out[group_id] = read
    return out


def _has_open_work(children: list[ChildStateProjection]) -> bool:
    """Whether a child is queued or running; a finished group places nothing more."""
    return any(
        child.read.status in (RunStatus.PENDING, RunStatus.RUNNING)
        for child in children
    )


def _quota_paced(
    group: RunGroup, quota_paced: dict[str, Any] | None
) -> RunGroupQuotaPacedRead | None:
    """The group's placement decision as a wave-pacing badge; None on a full
    fit, or before any decision exists (180)."""
    if quota_paced is None:
        return None
    metric = quota_paced.get("metric")
    return RunGroupQuotaPacedRead(
        metric=metric,
        headroom=quota_paced["headroom"],
        limit=quota_paced["limit"],
        wave_size=quota_paced["wave_size"],
        group_size=quota_paced["group_size"],
        quota_console_url=(
            _quota_console_url(group.sandbox_project_id, metric)
            if metric is not None and metric != UNKNOWN_METRIC
            else None
        ),
    )


def _progress(
    children: list[RunGroupChildRead],
    executions: list[tuple[SandboxPhase, SandboxStage]],
) -> RunGroupProgressRead:
    counts = {status: 0 for status in RunStatus}
    for child in children:
        if child.status is not None:
            counts[child.status] += 1
    terminal_count = sum(counts[status] for status in _TERMINAL)
    live = [child for child in children if child.status is RunStatus.RUNNING]
    stages = [child.stage for child in live]
    # Phase counts are per current execution, so one task can report both VMs.
    agent_stages = [stage for phase, stage in executions if phase == "agent"]
    grader_stages = [stage for phase, stage in executions if phase == "grader"]
    return RunGroupProgressRead(
        queued_count=counts[RunStatus.PENDING],
        running_count=counts[RunStatus.RUNNING],
        placing_count=stages.count(SandboxStage.PLACING),
        acquiring_capacity_count=stages.count(SandboxStage.ACQUIRING_CAPACITY),
        booting_count=stages.count(SandboxStage.BOOTING),
        grading_count=stages.count(SandboxStage.GRADING),
        # 428: the same partition, split by which VM is in that stage.
        agent_placing_count=agent_stages.count(SandboxStage.PLACING),
        agent_acquiring_capacity_count=agent_stages.count(
            SandboxStage.ACQUIRING_CAPACITY
        ),
        agent_booting_count=agent_stages.count(SandboxStage.BOOTING),
        agent_running_count=agent_stages.count(SandboxStage.RUNNING),
        grader_placing_count=grader_stages.count(SandboxStage.PLACING),
        grader_acquiring_capacity_count=grader_stages.count(
            SandboxStage.ACQUIRING_CAPACITY
        ),
        grader_booting_count=grader_stages.count(SandboxStage.BOOTING),
        grader_running_count=grader_stages.count(SandboxStage.GRADING),
        terminal_count=terminal_count,
        succeeded_count=counts[RunStatus.SUCCEEDED],
        failed_count=counts[RunStatus.FAILED],
        cancelled_count=counts[RunStatus.CANCELLED],
    )
