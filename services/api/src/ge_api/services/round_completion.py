"""Replay one benchmark round's exact configuration for the tasks it still misses."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, selectinload

from ge_api.db.base import text_array, uuid_array
from ge_api.db.tables import (
    Campaign,
    CampaignTask,
    CanonicalDatasetTask,
    CustomBenchmark,
    CustomBenchmarkTask,
    JobCredential,
    JobGatewayRoute,
    JobSubmission,
    Task,
    Trial,
    UserCredential,
)
from ge_api.db.tables.harness_releases import HarnessReleaseRow
from ge_api.db.tables.identity import User
from ge_api.db.tables.model_routes import JobModelRoute
from ge_api.db.tables.run_groups import (
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptSlot,
    RunGroupTask,
)
from ge_api.leaderboard_model_schemas import LeaderboardModelPage
from ge_api.performance import measure_stage
from ge_api.schemas import (
    RUN_GROUP_SUBSET_LIMIT,
    BenchmarkLeaderboardPage,
    BenchmarkLeaderboardRow,
    CampaignDatasetRound,
    CampaignModelGroupRound,
    CampaignStandardRound,
    DatasetLeaderboardContributorRead,
    DatasetLeaderboardMissingTaskRead,
    DatasetLeaderboardProgressConfigurationRead,
    DatasetLeaderboardProgressJudgeConfigurationRead,
    DatasetLeaderboardProgressRead,
    DatasetRoundKey,
    HarnessModels,
    JobEnvSelectors,
    ModelTargetRequest,
    RunGroupLaunchRequest,
    RunGroupSubmitRequest,
    RunGroupSubsetSelection,
    SandboxSelection,
)
from ge_api.services.agents import gateway_selection_id
from ge_api.services.analyze_stats import ALL_ROWS
from ge_api.services.benchmark_access import private_group, unapproved_group
from ge_api.services.campaigns import CampaignSource
from ge_api.services.credentials import (
    CREDENTIAL_KIND_LABELS,
    credential_live_for_selection,
)
from ge_api.services.custom_benchmark_leaderboard import benchmark_leaderboard
from ge_api.services.custom_benchmarks import CustomBenchmarkConflict, require_live
from ge_api.services.dataset_leaderboard import (
    community_scope,
    contributor_label,
    dataset_leaderboard,
    eligible_round_trials,
    progress_configuration,
    shown_judge,
)
from ge_api.services.effective_effort import logged_levels, observed_efforts
from ge_api.services.evaluation_config import (
    PROVIDER_DEFAULT,
    is_round_model,
    launch_options,
    reasoning_effort_kwarg,
    same_options,
)
from ge_api.services.group_owners import benchmark_owner
from ge_api.services.harness_releases import freeze_launch_versions
from ge_api.services.jobs import (
    grading_evidence_refusal,
    grading_replacement_is_active,
    replacement_gradings,
)
from ge_api.services.leaderboard_groups import saved_groups
from ge_api.services.leaderboard_model_groups import (
    ModelGroupContext,
    ModelGroupOwner,
    _read_evidence,
    _stored_model_page,
    model_group_context,
    model_group_page,
    setup_families,
)
from ge_api.services.leaderboard_totals import _dataset_queued
from ge_api.services.regrade import (
    latest_task_versions,
    provenance_failure,
    regrade_refusals,
    resolve_regrade_roots,
    source_agent_requests,
    source_job_trial_counts,
    stored_task_toml,
    task_regrade_refusal_reason,
    task_toml_regrade_reasons,
)
from ge_api.services.run_group_membership import group_job_membership
from ge_api.services.run_groups import RunGroupRefused, execution_snapshot
from ge_api.services.run_visibility import HARBOR_RUN_KIND
from ge_api.services.score_state import scores_state
from ge_api.services.skill_overlays import own_overlay_like
from ge_api.services.stored_dataset_rounds import stored_dataset_leaderboard
from ge_api.services.stored_leaderboard import (
    benchmark_read_evidence,
    reads_live,
    stored_leaderboard_page,
)
from ge_api.services.task_access import public_benchmark, visible_to
from ge_api.services.trial_policy import complete_grade
from ge_api.services.visibility import job_evidence_allowed, trial_evidence_allowed
from ge_cli_core.models.job_env import JOB_ENV_SELECTOR_NAMES
from ge_cli_core.models.model_shapes import is_self_hosted_alias
from ge_core.bundle import SKILL_OVERLAY_CONFIG_KEY
from ge_core.config import LIVE_LANES
from ge_core.harbor.continuation import (
    split_continuation_kwargs,
)
from ge_core.harbor.harness_releases import (
    UNKNOWN_VERSION,
    UNPINNED_VERSION,
    bare_version,
    harness_release,
)
from ge_core.harbor.launch_options import MODEL_PROVIDERS, provider_row_for_harness
from ge_core.harbor.regrade_policy import agent_outputs_recorded, source_agent_refusal
from ge_core.models.credential import (
    CredentialKind,
    CredentialProvider,
    CredentialRole,
    subscription_max_concurrency_default,
)
from ge_core.ports.identity import Principal
from ge_core.ports.runner import RunStatus
from ge_core.ports.storage import ObjectStorage

_KEY_PREFIX = "complete-round:"
_TERMINAL = (RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED)


#: The refusal when a panel's round identity no longer names the round it showed.
ROUNDS_CHANGED = (
    "the incomplete rounds changed since this page loaded; refresh and retry"
)


RefusalReason = Literal[
    "launch",
    "configuration",
    "hold",
    "regrade",
    "judge",
    "round",
    "task",
    "source",
    "credential",
]


class RoundCompletionRefused(Exception):
    """A round this caller cannot complete exactly; the message says why."""

    reason: RefusalReason = "round"

    def __init__(self, message: str, *, reason: RefusalReason | None = None) -> None:
        """Keep the refusal message and its fixed logging class."""
        super().__init__(message)
        if reason is not None:
            self.reason = reason


def require_launchable(benchmark: CustomBenchmark, *, can_launch: bool) -> None:
    """Refuse a plan `POST /run-groups` would refuse for this caller: a view-only
    share of an unpublished benchmark, or an archived or deleting one."""
    if not can_launch:
        raise RoundCompletionRefused(
            "you can view this benchmark but not run it; its owner can give you"
            " edit access",
            reason="launch",
        )
    try:
        require_live(benchmark)
    except CustomBenchmarkConflict as exc:
        raise RoundCompletionRefused(str(exc), reason="launch") from exc


class CampaignHoldsRound(RoundCompletionRefused):
    """A live campaign holds the round's remaining tasks; the panel links to it."""

    reason: RefusalReason = "hold"

    def __init__(self, campaign_id: UUID, reason: str) -> None:
        """Keep the holding campaign the panel links to beside the refusal reason."""
        super().__init__(reason)
        self.campaign_id = campaign_id


class JudgeRouteRefused(RoundCompletionRefused):
    """Only the round's judge route stops this caller; another judge would not."""

    reason: RefusalReason = "judge"


@dataclass(frozen=True, slots=True)
class JudgeOverride:
    """A judge chosen to finish a round: its reviewed selectors and credential.
    The judge is not part of a round's identity, so any judge fills the round."""

    env: dict[str, str]
    credential_id: UUID | None


@dataclass(frozen=True, slots=True)
class RoundRegrade:
    """A missing task whose agent finished in this configuration: grade its
    retained output again (`POST /trials/{trial_id}/retry-grading`)."""

    task_id: UUID
    trial_id: UUID


@dataclass(frozen=True, slots=True)
class AgentCredentialChoice:
    """One of the caller's credentials a completion's agent may run on."""

    credential_id: UUID
    label: str
    provider: CredentialProvider
    kind: CredentialKind


@dataclass(frozen=True, slots=True)
class RoundCompletion:
    """The incomplete round, the run-group requests that re-run its missing tasks,
    the tasks whose agent output only needs grading again, and the CLI versions."""

    progress: DatasetLeaderboardProgressRead
    requests: list[RunGroupSubmitRequest]
    regrades: list[RoundRegrade]
    #: The CLI versions this round admits, newest first, and the one planned.
    harness_versions: list[str] = field(default_factory=list)
    harness_version: str | None = None
    #: A live campaign holding some of the round's missing tasks, which this plan skips.
    campaign_id: UUID | None = None
    #: The caller's credentials the agent may run on; the requests name the picked one.
    agent_credentials: list[AgentCredentialChoice] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class TaskSource:
    """Where a completion's runs launch from: a published dataset or a private
    benchmark, exactly one of them, as `RunGroupSubmitRequest` names it."""

    # Review 1444: every constructor (`round_completion`, `private_round_gap`,
    # `model_group_round_gap`) passes exactly one non-null id, so the both-or-neither
    # state never occurs; a check or a union would guard a case nothing builds.
    dataset_id: UUID | None = None
    custom_benchmark_id: UUID | None = None

    def holds(self) -> sa.ColumnElement[bool]:
        """The run groups launched over this source."""
        if self.custom_benchmark_id is not None:
            return RunGroup.custom_benchmark_id == self.custom_benchmark_id
        return RunGroup.dataset_id == self.dataset_id

    def campaigns(self) -> sa.ColumnElement[bool]:
        """The campaigns run on this source."""
        return CampaignSource(self.dataset_id, self.custom_benchmark_id).matches()


@dataclass(frozen=True, slots=True)
class RoundGap:
    """One incomplete round from any leaderboard view: its progress, the current
    tasks it misses, and the stored digests and rules that may fill it."""

    source: TaskSource
    progress: DatasetLeaderboardProgressRead
    missing: list[UUID]
    digests: frozenset[str]
    #: A pooled row's admitted CLI versions per harness; None keeps the round's own.
    admitted: dict[str, list[str]] | None = None
    #: Identity of a private or model-group row, so two owners never share a key.
    row_key: str = ""
    judges: list[dict[str, Any]] = field(default_factory=list)
    credential_sources: list[str] = field(default_factory=list)
    #: A comparison group's model lists per admitted version; a version with none
    #: admits every model, as the group's own membership rule reads it.
    admitted_models: HarnessModels = field(default_factory=dict)
    #: A group's task-version range, so a hold counts only members it could score.
    task_range: tuple[int, int] | None = None
    #: The round's scored tasks as (current task id, trial id, run group id); the
    #: task id is the version a launch would run now.
    covered: tuple[tuple[UUID, UUID, UUID | None], ...] = ()

    def fills(
        self,
        configuration: DatasetLeaderboardProgressConfigurationRead,
        *,
        harness: str,
        version: str,
        provider: str,
        model: str,
        effort: str | None,
    ) -> bool:
        """Whether a campaign locked to this setup fills round `configuration`: an
        admitted CLI release and the round's effort, provider and model."""
        # A campaign stores the identity's provider (`anthropic` in every production
        # row, 2026-11-03), and one model runs under two providers on antigravity-cli.
        pooled = self.admitted
        if version == UNPINNED_VERSION and pooled is None:
            # An unpinned campaign fills an exact round of its harness on any release.
            admitted = harness == configuration.harness
        elif version == UNPINNED_VERSION and pooled is not None:
            # A pooled round still admits the model; any admitted release will do.
            round_model = (configuration.model_provider, configuration.model_name)
            admitted = any(
                _admits_version(
                    pooled, self.admitted_models, harness, listed, round_model
                )
                for listed in pooled.get(harness, ())
            )
        elif self.admitted is None:
            # Review finding shown invalid: a round stored with captured text matches
            # no campaign on purpose; a campaign's trials fill its bare version's round,
            # and `_replay_version` refuses completing this one before any launch.
            admitted = (harness, version) == (
                configuration.harness,
                configuration.harness_version,
            )
        else:
            round_model = (configuration.model_provider, configuration.model_name)
            admitted = _admits_version(
                self.admitted, self.admitted_models, harness, version, round_model
            )
        return (
            admitted
            and (effort or PROVIDER_DEFAULT) == configuration.reasoning_effort
            and provider == configuration.model_provider
            and is_round_model(f"{provider}/{model}", configuration.model_name)
        )

    def tasks(self) -> frozenset[UUID]:
        """Every task in the round: a converted start claims those it does not carry."""
        return frozenset(self.missing) | {task for task, _, _ in self.covered}

    def launches(self, run: dict[str, Any]) -> bool:
        """Whether a launch of `run` fills the round as a completion would: an exact
        row's options and overlay too, a pooled row's admitted version."""
        return _launches_round_model(
            run, self.progress.configuration, self.admitted, self.admitted_models
        )


async def round_completion(
    session: AsyncSession,
    principal: Principal,
    dataset_id: UUID,
    *,
    config_digest: str,
    incomplete_offset: int,
    page_size: int,
    harness_versions_enabled: bool,
    storage: ObjectStorage,
    judge: JudgeOverride | None = None,
    agent_credential_id: UUID | None = None,
    round_key: DatasetRoundKey | None = None,
) -> RoundCompletion:
    """Requests that run every missing task with the round's model configuration, under
    `judge` and the agent credential when given; a mismatch is refused with why."""
    progress, missing = await _round_gap(
        session,
        principal,
        dataset_id,
        incomplete_offset,
        page_size,
        config_digest=config_digest,
        round_key=round_key,
    )
    gap = RoundGap(
        TaskSource(dataset_id=dataset_id),
        progress,
        missing,
        frozenset({progress.configuration.stored_digest}),
    )
    return await complete_gap(
        session,
        principal,
        gap,
        harness_versions_enabled=harness_versions_enabled,
        storage=storage,
        judge=judge,
        agent_credential_id=agent_credential_id,
    )


async def complete_gap(
    session: AsyncSession,
    principal: Principal,
    gap: RoundGap,
    *,
    harness_versions_enabled: bool,
    storage: ObjectStorage,
    judge: JudgeOverride | None = None,
    harness_version: str | None = None,
    agent_credential_id: UUID | None = None,
) -> RoundCompletion:
    """Plan the run groups and regrades that fill `gap` with its model locked, under
    `judge`, the admitted `harness_version` and the agent credential when chosen."""
    progress, missing = gap.progress, gap.missing
    if not harness_versions_enabled:
        raise RoundCompletionRefused(
            "this deployment cannot pin a CLI version, so it cannot match the round",
            reason="configuration",
        )
    in_flight, claimed = await _round_holds(session, principal, gap)
    remaining = [task for task in missing if task not in in_flight]
    if not remaining:
        raise RoundCompletionRefused(
            "a completion of these tasks is still running (run group"
            f" {in_flight[missing[0]]}); it fills the round when it finishes",
            reason="hold",
        )
    remaining = [task for task in remaining if task not in claimed]
    # One live campaign holds a setup, so any missing task it holds names it.
    held_by = next((claimed[task] for task in missing if task in claimed), None)
    if not remaining and held_by is not None:
        raise CampaignHoldsRound(
            held_by, "a campaign holds these tasks; it fills the round when it ends"
        )
    if judge is not None and judge.credential_id is not None:
        # Review 1444: only ownership is checked here; the picker (`JudgeControls`)
        # offers only usable credentials of the judge's provider, and `POST /run-groups`
        # refuses a mismatched pair with its reason, so a crafted pair launches nothing.
        await _caller_credential(session, principal, judge.credential_id)
    regrades, regrading = await _regradable(
        session, principal, gap.digests, remaining, storage, gap.source
    )
    remaining = [task for task in remaining if task not in regrades.keys() | regrading]
    if not remaining and not regrades:
        raise RoundCompletionRefused(
            "these tasks' regrades are still running; they fill the round when done",
            reason="regrade",
        )
    planned_regrades = [RoundRegrade(task, trial) for task, trial in regrades.items()]
    if not remaining:
        # Review finding shown invalid: a regrade trial's outcome carries its own
        # digest, built at ingest from its payload's bare version, so a regrade lands in
        # the bare version's round, never this one; refusing here says that up front.
        version = _replay_version(progress.configuration)
        return RoundCompletion(
            progress, [], planned_regrades, [version], version, campaign_id=held_by
        )
    # Keeping the round's judge replays a run graded by the one most of it was graded by
    # (judges come most-used first), so a convert carries the most; another overrides.
    shown = progress.configuration.judges[:1] if judge is None else None
    job, document, digest = await _source_job(
        session,
        principal,
        gap.digests,
        judges=shown,
        route=progress.configuration.credential_source,
    )
    configuration, choices = await _launch_configuration(
        session, gap, document, digest, harness_version
    )
    agent_credential, agent_choices = await _agent_credential(
        session, principal, configuration.harness, job, agent_credential_id
    )
    run = await _replayed_launch(
        session,
        principal,
        job,
        configuration,
        judge=judge,
        agent_credential_id=agent_credential,
    )
    try:
        await freeze_launch_versions(
            session,
            targets=[target.harness for target in run.targets or ()],
            agents=run.agents,
            requested=run.harness_versions,
            enabled=True,
            refusal=RoundCompletionRefused,
        )
    except RoundCompletionRefused as exc:
        raise RoundCompletionRefused(
            f"{configuration.harness} {_replay_version(configuration)}"
            f" can no longer be launched: {exc}",
            reason="configuration",
        ) from exc
    requests = []
    for start in range(0, len(remaining), RUN_GROUP_SUBSET_LIMIT):
        chunk = remaining[start : start + RUN_GROUP_SUBSET_LIMIT]
        requests.append(
            RunGroupSubmitRequest(
                dataset_id=gap.source.dataset_id,
                custom_benchmark_id=gap.source.custom_benchmark_id,
                selection=RunGroupSubsetSelection(mode="subset", task_ids=chunk),
                idempotency_key=await _completion_key(
                    session, principal, progress.round_number, chunk, run, gap.row_key
                ),
                run=run,
            )
        )
    if gap.admitted is not None:
        progress = progress.model_copy(update={"configuration": configuration})
    return RoundCompletion(
        progress,
        requests,
        planned_regrades,
        choices,
        _replay_version(configuration),
        campaign_id=held_by,
        agent_credentials=[
            AgentCredentialChoice(
                credential.credential_id,
                credential.label,
                credential.provider,
                credential.kind,
            )
            for credential in agent_choices
        ],
    )


async def _launch_configuration(
    session: AsyncSession,
    gap: RoundGap,
    document: dict[str, Any],
    digest: str,
    harness_version: str | None,
) -> tuple[DatasetLeaderboardProgressConfigurationRead, list[str]]:
    """The configuration the completion replays and the CLI versions it may pin: the
    round's own for an exact round, else the source run's under an admitted version."""
    if gap.admitted is None:
        configuration = gap.progress.configuration
        version = _replay_version(configuration)
        if harness_version not in (None, version):
            raise RoundCompletionRefused(
                f"this round keeps its CLI version, {configuration.harness} {version}",
                reason="configuration",
            )
        return configuration, [version]
    harness = document["harness"]
    model = (document["model_provider"], document["model_name"])
    choices = await _newest_first(
        session,
        harness,
        [
            version
            for version in gap.admitted.get(harness, [])
            if _admits_version(
                gap.admitted, gap.admitted_models, harness, version, model
            )
        ],
    )
    chosen = harness_version or document["harness_version"]
    if chosen not in choices:
        raise RoundCompletionRefused(
            f"{harness} {chosen} is not a version this group admits"
            f" ({', '.join(choices) or 'none'})",
            reason="configuration",
        )
    configuration = progress_configuration(
        {**document, "harness_version": chosen},
        digest,
        gap.judges,
        gap.credential_sources,
        levels=logged_levels(
            document["harness"],
            document["model_name"],
            (await observed_efforts(session, [digest])).get(digest, ()),
        ),
    )
    return configuration, choices


async def _newest_first(
    session: AsyncSession, harness: str, versions: list[str]
) -> list[str]:
    """`versions` by their cataloged release date, newest first, then by text."""
    rows = await session.execute(
        sa.select(HarnessReleaseRow.version, HarnessReleaseRow.published_at).where(
            HarnessReleaseRow.harness == harness,
            HarnessReleaseRow.version.in_(versions),
        )
    )
    published = {version: at for version, at in rows.all()}
    # Review 1444: an admitted version with no catalog row sorts last rather than being
    # dropped; production (2026-11-03) has no saved group naming an uncataloged release.
    oldest = datetime.min.replace(tzinfo=UTC)
    return sorted(
        dict.fromkeys(versions),
        key=lambda version: (published.get(version) or oldest, version),
        reverse=True,
    )


async def _regradable(
    session: AsyncSession,
    principal: Principal,
    config_digests: frozenset[str],
    tasks: list[UUID],
    storage: ObjectStorage,
    source: TaskSource,
) -> tuple[dict[UUID, UUID], set[UUID]]:
    """Each task whose agent finished in this configuration under the caller's own run
    but went ungraded, mapped to the newest trial `retry-grading` would take; and the
    tasks whose newest such trial already has a regrade queued or running."""
    if not tasks:
        return {}, set()
    # A private leaderboard counts a trial only through this benchmark's run groups;
    # a public one pools every comparable run, so it needs no scope.
    scoped: tuple[sa.ColumnElement[bool], ...] = ()
    if source.custom_benchmark_id is not None:
        launched = group_job_membership(
            group_ids=sa.select(RunGroup.group_id).where(
                RunGroup.custom_benchmark_id == source.custom_benchmark_id
            )
        )
        scoped = (sa.exists().where(launched.c.job_id == Trial.job_id),)
    rows = await session.execute(
        sa.select(Trial, JobSubmission, Task)
        .join(JobSubmission, JobSubmission.job_id == Trial.job_id)
        .join(Task, Task.task_id == Trial.task_id)
        .where(
            Trial.task_digest == Task.digest,
            Trial.evaluation_config_digest.in_(config_digests),
            Trial.task_id == sa.any_(uuid_array(tasks)),
            Trial.submitted_by == principal.user_id,
            # Harbor records a multi-step trial's agent results per step.
            sa.or_(
                sa.func.jsonb_typeof(Trial.harbor_payload["agent_result"]) == "object",
                sa.func.jsonb_typeof(Trial.harbor_payload["step_results"]) == "array",
            ),
            JobSubmission.purged_at.is_(None),
            JobSubmission.retry_of_trial_id.is_(None),
            ~complete_grade(),
            *scoped,
        )
        .order_by(Trial.task_id, Trial.finished_at.desc().nulls_last())
    )
    matched = list(rows.tuples())
    counts = await source_job_trial_counts(
        session, {job.job_id for _trial, job, _stored in matched}
    )
    found = [
        (trial, job, stored)
        for trial, job, stored in matched
        if trial.task_id is not None
        and agent_outputs_recorded(trial.harbor_payload)
        and (
            (
                job.source_agent_provenance is not None
                and provenance_failure(job.source_agent_provenance) is None
            )
            or source_agent_refusal(
                trial.harbor_payload,
                source_agent_requests(
                    trial.harbor_payload,
                    counts.get(trial.job_id) if trial.job_id is not None else None,
                ),
            )
            is None
        )
    ]
    roots = await resolve_regrade_roots(session, [trial for trial, _, _ in found])
    found = [
        row
        for row in found
        if not roots[row[0].trial_id].cyclic
        and roots[row[0].trial_id].source_failure is None
    ]
    # A regrade grades the latest version, so on an older round it could never fill
    # the task, and the plan would offer it again: those tasks are re-run instead.
    latest = await latest_task_versions(
        session, [stored for _, _, stored in found], principal
    )
    found = [
        row for row in found if row[2].version == latest.get((row[2].org, row[2].name))
    ]
    # One concurrent read per distinct bundle; an unreadable one raises (a 503).
    bundles = {stored.archive_digest: stored for _, _, stored in found}
    texts = dict(
        zip(
            bundles,
            await asyncio.gather(
                *(stored_task_toml(task, storage=storage) for task in bundles.values())
            ),
            strict=True,
        )
    )
    refusals = await regrade_refusals(
        session, [trial.trial_id for trial, _, _ in found]
    )
    candidates: dict[UUID, UUID] = {}
    for trial, job, stored in found:
        task_id = trial.task_id
        if task_id is None or task_id in candidates:
            continue
        # Harbor's own rule (a shared step needs its record), as retry-grading applies.
        reasons = await task_toml_regrade_reasons(
            stored,
            texts[stored.archive_digest],
            trial,
            refusals.get(trial.trial_id, ()),
        )
        if task_regrade_refusal_reason(reasons) is not None:
            continue
        if grading_evidence_refusal(job, trial) is None:
            candidates[task_id] = trial.trial_id
    # One read for every candidate's replacements, newest first per trial.
    newest: dict[UUID, JobSubmission] = {}
    for job in await session.scalars(replacement_gradings(*candidates.values())):
        assert job.retry_of_trial_id is not None
        newest.setdefault(job.retry_of_trial_id, job)
    regrades: dict[UUID, UUID] = {}
    regrading: set[UUID] = set()
    for task, trial_id in candidates.items():
        # `retry-grading` would hand back this job, so nothing new would launch.
        replacement = newest.get(trial_id)
        if replacement is not None and grading_replacement_is_active(replacement):
            regrading.add(task)
        else:
            regrades[task] = trial_id
    return regrades, regrading


async def _caller_credential(
    session: AsyncSession, principal: Principal, credential_id: UUID
) -> None:
    """Refuse a chosen judge credential that is not the caller's own, live one."""
    credential = await session.get(UserCredential, credential_id)
    if (
        credential is None
        or credential.user_id != principal.user_id
        or credential.revoked_at is not None
    ):
        raise RoundCompletionRefused(
            "the chosen judge credential is not one of your live credentials",
            reason="judge",
        )


# Review finding (stored read ignores caller's private/org trials) shown invalid:
# `dataset_leaderboard` scores `community_scope` only, never private/org trials;
# `visible_to(principal)` gates missing tasks only, which `public_task_clause` implies.
async def _stored_round_gap(
    session: AsyncSession,
    dataset_id: UUID,
    incomplete_offset: int,
    page_size: int,
    *,
    config_digest: str,
    round_key: DatasetRoundKey | None,
) -> tuple[DatasetLeaderboardProgressRead, list[UUID]] | None:
    """The settled stored public round and all missing tasks in one snapshot, or None
    when building, updating, stale, marked, queued, or holding a non-public member."""
    board = await stored_dataset_leaderboard(
        session,
        dataset_id,
        limit=1,
        offset=0,
        incomplete_offset=incomplete_offset,
        missing_limit=ALL_ROWS,
        missing_offset=0,
        section="progress",
        require_settled_public=True,
    )
    if (
        board.building
        or board.scores_updating
        or board.scores_stale
        or board.stored_at is None
    ):
        return None
    page = board.nearest_incomplete_round
    if page is None:
        raise RoundCompletionRefused(
            "this round is complete or no longer offered; refresh the leaderboard"
        )
    if page.configuration.digest != config_digest or (
        round_key is not None and page.round_key != round_key
    ):
        raise RoundCompletionRefused(ROUNDS_CHANGED)
    expected = page.task_count - page.covered_task_count
    missing = [task.task_id for task in page.missing_tasks]
    if (
        expected <= 0
        or page.missing_task_total != expected
        or len(missing) != expected
        or len(set(missing)) != len(missing)
    ):
        return None
    progress = page.model_copy(
        update={
            "missing_task_limit": page_size,
            "missing_task_offset": 0,
            "missing_tasks": page.missing_tasks[:page_size],
        }
    )
    return progress, missing


async def _live_round_gap(
    session: AsyncSession,
    principal: Principal,
    dataset_id: UUID,
    incomplete_offset: int,
    page_size: int,
    *,
    config_digest: str,
    round_key: DatasetRoundKey | None,
) -> tuple[DatasetLeaderboardProgressRead, list[UUID]]:
    """The round at this panel position and every task it misses, scored live."""
    missing: list[UUID] = []
    progress: DatasetLeaderboardProgressRead | None = None
    while progress is None or len(missing) < progress.missing_task_total:
        board = await dataset_leaderboard(
            session,
            principal,
            dataset_id,
            limit=1,
            offset=0,
            incomplete_offset=incomplete_offset,
            missing_limit=page_size,
            missing_offset=len(missing),
        )
        page = board.nearest_incomplete_round
        if page is None or (
            progress is not None
            and (
                page.round_key != progress.round_key
                or page.configuration.stored_digest
                != progress.configuration.stored_digest
            )
        ):
            raise RoundCompletionRefused(
                "this round is complete or no longer offered; refresh the leaderboard"
            )
        # Review finding (require round_key) shown invalid:
        # Existing completion and conversion requests use only the digest and offset.
        if page.configuration.digest != config_digest or (
            round_key is not None and page.round_key != round_key
        ):
            raise RoundCompletionRefused(ROUNDS_CHANGED)
        progress = page
        if not page.missing_tasks:
            break
        missing.extend(task.task_id for task in page.missing_tasks)
    assert progress is not None
    if not missing:
        raise RoundCompletionRefused("this round has no missing tasks left")
    return progress, missing


async def _round_gap(
    session: AsyncSession,
    principal: Principal,
    dataset_id: UUID,
    incomplete_offset: int,
    page_size: int,
    *,
    config_digest: str,
    round_key: DatasetRoundKey | None,
) -> tuple[DatasetLeaderboardProgressRead, list[UUID]]:
    """The round at this panel position and every task it misses, from the settled
    stored board when it can answer, else scored live and logged `round_gap`."""
    with measure_stage("completion_stored_page_ms"):
        settled = await _stored_round_gap(
            session,
            dataset_id,
            incomplete_offset,
            page_size,
            config_digest=config_digest,
            round_key=round_key,
        )
    if settled is not None:
        return settled
    reads_live(("dataset", dataset_id), "round_gap")
    with measure_stage("completion_gap_ms"):
        return await _live_round_gap(
            session,
            principal,
            dataset_id,
            incomplete_offset,
            page_size,
            config_digest=config_digest,
            round_key=round_key,
        )


async def convertible_round(
    session: AsyncSession,
    principal: Principal,
    source: TaskSource,
    round_ref: CampaignDatasetRound | CampaignStandardRound | CampaignModelGroupRound,
    *,
    page_size: int,
) -> RoundGap:
    """The round a campaign converts, its `covered` kept to trials every signed-in user
    may see: a Library round's public pool, or a Community round's shared groups."""
    if isinstance(round_ref, CampaignDatasetRound):
        assert source.dataset_id is not None
        progress, missing = await _round_gap(
            session,
            principal,
            source.dataset_id,
            round_ref.incomplete_offset,
            page_size,
            config_digest=round_ref.config_digest,
            round_key=round_ref.round_key,
        )
        key = progress.round_key
        assert key is not None
        digest = progress.configuration.stored_digest
        eligible = eligible_round_trials(
            community_scope(source.dataset_id), include_run_metrics=False
        )
        covered = await session.execute(
            sa.select(eligible.c.task_id, eligible.c.trial_id).where(
                eligible.c.config_digest == digest,
                eligible.c.round_pool == key.round_pool,
                eligible.c.round_number == key.round_number,
            )
        )
        gap = RoundGap(
            source,
            progress,
            missing,
            frozenset({digest}),
            covered=tuple((task_id, trial_id, None) for task_id, trial_id in covered),
        )
        return await _unheld(session, principal, gap)
    benchmark = await session.scalar(
        sa.select(CustomBenchmark).where(
            CustomBenchmark.benchmark_id == source.custom_benchmark_id,
            public_benchmark(),
        )
    )
    if benchmark is None:
        raise RoundCompletionRefused(
            "only a Library or Community benchmark's round can become a campaign"
        )
    if isinstance(round_ref, CampaignModelGroupRound):
        # A model group runs one model on several CLI releases, as a pooled row does;
        # `fills` admits each, and `_carry` keeps only trials of the campaign's release.
        gap = await model_group_round_gap(
            session,
            ModelGroupOwner(benchmark.benchmark_id, principal, benchmark),
            model_group_id=round_ref.model_group_id,
            round_number=round_ref.round_number,
            missing_limit=page_size,
            missing_offset=0,
            live=True,
        )
    else:
        gap = await private_round_gap(
            session,
            principal,
            benchmark,
            configuration_id=round_ref.configuration_id,
            round_number=round_ref.round_number,
            group_id=round_ref.group_id,
            partition_id=round_ref.partition_id,
            missing_limit=page_size,
            missing_offset=0,
            live=True,
        )
    groups = uuid_array({group for _, _, group in gap.covered if group is not None})
    # Only what every signed-in reader sees carries, as `shared_group` shares it; a
    # task whose trials are all withheld is the campaign's to run.
    public = set(
        await session.scalars(
            sa.select(RunGroup.group_id).where(
                RunGroup.group_id == sa.any_(groups),
                RunGroup.custom_benchmark_id == benchmark.benchmark_id,
                ~private_group(),
                ~unapproved_group(),
            )
        )
    )
    kept = tuple(row for row in gap.covered if row[2] in public)
    shown = {task for task, _, _ in kept}
    withheld = {task for task, _, _ in gap.covered} - shown - set(gap.missing)
    return await _unheld(
        session,
        principal,
        replace(gap, covered=kept, missing=[*gap.missing, *sorted(withheld)]),
    )


async def _unheld(
    session: AsyncSession, principal: Principal, gap: RoundGap
) -> RoundGap:
    """`gap`, refused while a live campaign or the caller's running completion holds a
    missing task, since a campaign claims open tasks and would run that one again."""
    in_flight, claimed = await _round_holds(session, principal, gap)
    if held := [task for task in gap.missing if task in claimed]:
        raise CampaignHoldsRound(
            claimed[held[0]],
            "a campaign already holds some of this round's tasks; join it instead",
        )
    if running := [task for task in gap.missing if task in in_flight]:
        raise RoundCompletionRefused(
            f"a completion of {len(running)} of this round's missing tasks is still"
            f" running (run group {in_flight[running[0]]}); convert the round once it"
            " ends",
            reason="hold",
        )
    return gap


def _another_reader(
    benchmark: CustomBenchmark | None, principal: Principal | None
) -> bool:
    """Whether *principal* is not *benchmark*'s owner: their gaps are never folded, and
    `benchmark_read_evidence` logs each `viewer`, which sizes STA-363."""
    # A conversion by such a reader that the stored page does not answer logs `viewer`
    # too, so STA-363's counts include it.
    return benchmark is not None and getattr(principal, "user_id", None) != (
        benchmark.owner_id
    )


# Review (#3447, a change committing between this check and the fold read can offer a
# covered task) shown invalid: it is only not seen yet. One `REPEATABLE READ` snapshot
# would not see it either, and could be staler than these reads (STA-363, 2026-12-04).
async def _fold_answers(
    session: AsyncSession,
    stored: BenchmarkLeaderboardPage | None,
    task_ids: Sequence[UUID],
    dataset_id: UUID | None = None,
) -> bool:
    """Whether folded totals may answer a gap the store did not: its page says neither
    updating nor stale, and no score it counts is queued or failed."""
    if stored is not None and (stored.scores_updating or stored.scores_stale):
        return False
    if dataset_id is not None:
        # A dataset counts returned forks, which queue under their own families.
        queued = _dataset_queued(sa.literal(dataset_id, sa.Uuid))
        return not await session.scalar(sa.select(queued))
    return not any(await scores_state(session, task_ids))


async def _gap_page(
    session: AsyncSession,
    principal: Principal,
    benchmark: CustomBenchmark,
    group_id: UUID | None,
    partition_id: str | None,
    *,
    live: bool = False,
) -> BenchmarkLeaderboardPage:
    """The page `_row_gap` reads, whole: the stored one while it is built and current
    for this reader, else scored from the folded totals, or live with *live*."""
    # A settled stored page this caller may read, with `task_keys` stored, answers; a
    # fold that may lag a score, or a campaign conversion (*live*), scores live.
    # Review (#3447, a conversion should skip the settled page) shown invalid: it read
    # that page before STA-156b too, and a queued score flags it (`_flagged_row`).
    with measure_stage("completion_stored_page_ms"):
        stored = await stored_leaderboard_page(
            session,
            benchmark,
            principal,
            revision=None,
            group_id=group_id,
            partition_id=partition_id,
            sort=(),
            offset=0,
            limit=ALL_ROWS,
        )
        # Review finding (a reader who may read more task versions than the owner can
        # be offered a covered task) shown invalid: the board is built once, as its
        # owner, and completion follows the board shown, so that alone sends no reader
        # to the live build. A reader who sees a run the owner cannot is refused it.
        if (
            stored is not None
            and not (stored.building or stored.scores_updating or stored.scores_stale)
            and stored.task_keys
        ):
            return stored.with_scored(
                [*stored.items, *stored.incomplete], stored.task_keys
            )
    evidence = None
    # Every slot a run launched, not today's members: a saved group keeps dropped tasks.
    # Review (#3447, loading these ids costs memory) shown invalid: one id per task, and
    # `benchmark_leaderboard` loads its member ids for `scores_state` in this request.
    slots = (
        sa.select(RunGroupTask.task_id)
        .join(RunGroup, RunGroup.group_id == RunGroupTask.group_id)
        .where(RunGroup.custom_benchmark_id == benchmark.benchmark_id)
        .distinct()
    )
    with measure_stage("completion_gap_ms"):
        if _another_reader(benchmark, principal) or (
            not live
            and await _fold_answers(session, stored, list(await session.scalars(slots)))
        ):
            evidence = await benchmark_read_evidence(session, benchmark, principal)
        else:
            reads_live(("benchmark", benchmark.benchmark_id), "round_gap")
        return await benchmark_leaderboard(
            session,
            benchmark,
            principal,
            revision=None,
            limit=1,
            offset=0,
            group_id=group_id,
            partition_id=partition_id,
            include_usage=False,
            evidence=evidence,
        )


async def private_round_gap(
    session: AsyncSession,
    principal: Principal,
    benchmark: CustomBenchmark,
    *,
    configuration_id: str,
    round_number: int,
    group_id: UUID | None,
    partition_id: str | None,
    missing_limit: int,
    missing_offset: int,
    live: bool = False,
) -> RoundGap:
    """A private Standard row's next round on the current revision or saved group;
    a group whose next run could never count toward this row is refused."""
    page = await _gap_page(
        session, principal, benchmark, group_id, partition_id, live=live
    )
    group = next(
        (
            group
            for group in saved_groups(
                await benchmark_owner(benchmark).definitions(session)
            )
            if page.group_id is not None and group.group_id == page.group_id
        ),
        None,
    )
    if group is not None and group.run_group_ids is not None:
        raise RoundCompletionRefused(
            "this comparison counts only the runs chosen in its settings,"
            " so a new run would not fill it"
        )
    if group is not None and group.task_versions == "separate":
        raise RoundCompletionRefused(
            "this comparison keeps task versions separate, so a new run forms"
            " its own partition instead of filling this one"
        )
    return await _row_gap(
        session,
        page,
        lambda row: row.configuration_id == configuration_id,
        round_number,
        TaskSource(custom_benchmark_id=benchmark.benchmark_id),
        principal=principal,
        admitted=group.harness_versions if group is not None else None,
        admitted_models=group.harness_models if group is not None else None,
        task_range=(
            (group.task_version_from, group.task_version_to)
            if group is not None
            else None
        ),
        row_key=json.dumps(
            [
                "custom",
                str(benchmark.benchmark_id),
                str(page.group_id),
                page.partition_id,
                configuration_id,
            ]
        ),
        missing_limit=missing_limit,
        missing_offset=missing_offset,
    )


async def _model_gap_page(
    session: AsyncSession, context: ModelGroupContext, *, live: bool = False
) -> LeaderboardModelPage:
    """The model-group page `_row_gap` reads, whole: the stored one while it is built
    and settled for this reader, else scored from the fold, or live with *live*."""
    # Mirror `_gap_page`: a settled stored setup answers; a fold that may lag a score,
    # or a campaign conversion (*live*), scores live.
    task_keys = list(setup_families(context).values())
    key_set = set(task_keys)
    with measure_stage("completion_stored_page_ms"):
        stored = await _stored_model_page(
            session, context, task_keys, limit=ALL_ROWS, offset=0, sort=()
        )
        # Review finding (a concurrent task-list edit can match the old page's task
        # count) shown invalid: a definition edit marks the setup, `answer_from_store`
        # returns Building for a definition mark and sets `scores_updating` for any
        # other mark, so this guard never answers a marked setup from its stored page.
        if (
            stored is not None
            and not (stored.building or stored.scores_updating or stored.scores_stale)
            and all(row.task_count == len(task_keys) for row in stored.items)
            and all(
                e.task_key in key_set
                for row in stored.items
                for e in row.evidence
                if e.task_key
            )
        ):
            rows: list[BenchmarkLeaderboardRow] = list(stored.items)
            return stored.with_scored(rows, task_keys)
    with measure_stage("completion_gap_ms"):
        if _another_reader(context.owner.benchmark, context.owner.principal) or (
            not live
            and await _fold_answers(
                session,
                stored,
                [UUID(task_id) for task_id in task_keys],
                context.owner.owner_id if context.owner.benchmark is None else None,
            )
        ):
            if (folded := await _read_evidence(session, context.owner)) is not None:
                context = replace(context, evidence=folded)
        else:
            kind = "dataset" if context.owner.benchmark is None else "benchmark"
            reads_live((kind, context.owner.owner_id), "round_gap")
        return await model_group_page(
            session, context, limit=1, include_usage=False, use_prepared=False
        )


async def model_group_round_gap(
    session: AsyncSession,
    owner: ModelGroupOwner,
    *,
    model_group_id: UUID,
    round_number: int,
    missing_limit: int,
    missing_offset: int,
    live: bool = False,
) -> RoundGap:
    """A model group's next round, on a private benchmark or a dataset audience,
    under the group's admitted CLI versions and task versions."""
    context = await model_group_context(session, owner)
    group = next((g for g in context.groups if g.group_id == model_group_id), None)
    if group is None:
        raise RoundCompletionRefused(
            "this model group was removed; refresh the leaderboard"
        )
    page = await _model_gap_page(session, context, live=live)
    return await _row_gap(
        session,
        page,
        lambda row: getattr(row, "model_group_id", None) == model_group_id,
        round_number,
        (
            TaskSource(custom_benchmark_id=owner.owner_id)
            if owner.benchmark is not None
            else TaskSource(dataset_id=owner.owner_id)
        ),
        principal=owner.principal,
        admitted=group.harness_versions,
        task_range=(group.task_version_from, group.task_version_to),
        row_key=json.dumps(
            ["model-group", str(owner.owner_id), owner.kind, str(model_group_id)]
        ),
        missing_limit=missing_limit,
        missing_offset=missing_offset,
    )


@dataclass(frozen=True, slots=True)
class _CurrentTask:
    """The task a launch runs now for one scored task key."""

    task_id: UUID
    name: str
    version: int


async def _row_gap(
    session: AsyncSession,
    page: BenchmarkLeaderboardPage,
    matches: Callable[[BenchmarkLeaderboardRow], bool],
    round_number: int,
    source: TaskSource,
    *,
    principal: Principal | None,
    admitted: dict[str, list[str]] | None,
    task_range: tuple[int, int] | None,
    row_key: str,
    missing_limit: int,
    missing_offset: int,
    admitted_models: HarnessModels | None = None,
) -> RoundGap:
    """The matching row's next round on a whole `page`, offered only while it is partly
    covered and every missing task has a current task that can count."""
    row = next((row for row in page.scored_rows if matches(row)), None)
    in_round = (
        [e for e in row.evidence if e.round_number == round_number]
        if row is not None and row.completed_rounds + 1 == round_number
        else []
    )
    covered = {e.task_key for e in in_round}
    missing_keys = [key for key in page.task_keys if key not in covered]
    if not in_round or not missing_keys:
        raise RoundCompletionRefused(
            "this round is complete or no longer offered; refresh the leaderboard"
        )
    current, names = await _current_tasks(
        session, source, page.task_keys, principal=principal, task_range=task_range
    )
    # A member of the benchmark's organization may not read every task in it. A board
    # of exact versions counts no other version of one they cannot read.
    hidden = {key for key in missing_keys if names.get(key, key) is None}
    absent = [key for key in missing_keys if key not in current]
    if hidden and (not page.ignore_task_versions or hidden.intersection(absent)):
        raise RoundCompletionRefused(
            "this round has a task you cannot open, so you cannot fill it",
            reason="task",
        )
    if absent:
        raise RoundCompletionRefused(
            f"{', '.join(names.get(key) or key for key in absent)} is no longer in this"
            " benchmark, so the round cannot be filled",
            reason="task",
        )
    missing = [current[key] for key in missing_keys]
    if task_range is not None:
        low, high = task_range
        if outside := [t for t in missing if not low <= t.version <= high]:
            raise RoundCompletionRefused(
                f"{', '.join(f'{t.name} v{t.version}' for t in outside)} is outside"
                f" this group's task versions v{low}–v{high}, so a run could never"
                " count; widen the group's task versions first",
                reason="task",
            )
    stats = await _round_trials(session, [e.trial_id for e in in_round])
    progress = DatasetLeaderboardProgressRead(
        configuration=progress_configuration(
            stats.document,
            stats.digest,
            stats.judges,
            stats.credential_sources,
            levels=logged_levels(
                stats.document["harness"],
                stats.document["model_name"],
                (await observed_efforts(session, [stats.digest])).get(stats.digest, ()),
            ),
        ),
        contributors=stats.contributors,
        round_number=round_number,
        covered_task_count=len(covered),
        older_version_task_count=sum(
            1
            for e in in_round
            if e.task_key in current
            and e.task_version is not None
            and e.task_version < current[e.task_key].version
        ),
        task_count=len(page.task_keys),
        latest_completed_at=stats.latest,
        score_so_far=sum(e.score for e in in_round) / len(in_round),
        missing_task_total=len(missing),
        missing_task_limit=missing_limit,
        missing_task_offset=missing_offset,
        missing_tasks=[
            DatasetLeaderboardMissingTaskRead(
                task_id=task.task_id, name=task.name, task_version=task.version
            )
            for task in missing[missing_offset : missing_offset + missing_limit]
        ],
    )
    return RoundGap(
        source,
        progress,
        [task.task_id for task in missing],
        frozenset(e.configuration_id for e in row.evidence if e.configuration_id)
        if row is not None
        else frozenset(),
        admitted,
        row_key,
        stats.judges,
        stats.credential_sources,
        admitted_models or {},
        task_range,
        tuple(
            (current[e.task_key].task_id, e.trial_id, e.group_id)
            for e in in_round
            if e.task_key is not None and e.task_key in current
        ),
    )


async def _current_tasks(
    session: AsyncSession,
    source: TaskSource,
    keys: list[str],
    *,
    principal: Principal | None,
    task_range: tuple[int, int] | None = None,
) -> tuple[dict[str, _CurrentTask], dict[str, str | None]]:
    """Each scored task key's current task in `source` (the same task, else its family's
    newest member, preferring one in `task_range`), and its name, None when hidden."""
    # Review 1444: keys are task ids under Any version too; `comparison_members` puts
    # `*["org","name"]` in each value and keys a family by its first task id. An
    # Any-version private round plans with 200 (checked on worktree code, 2026-11-03).
    scored = (
        await session.execute(
            # One array bind: a benchmark may hold more tasks than asyncpg binds.
            sa.select(Task, visible_to(principal)).where(
                Task.task_id == sa.any_(uuid_array(UUID(key) for key in keys))
            )
        )
    ).all()
    keyed = {str(task.task_id): task for task, _ in scored}
    families = {(task.org, task.name) for task in keyed.values()}
    if source.custom_benchmark_id is not None:
        members = sa.select(Task, Task.name).join(
            CustomBenchmarkTask,
            sa.and_(
                CustomBenchmarkTask.task_id == Task.task_id,
                CustomBenchmarkTask.benchmark_id == source.custom_benchmark_id,
            ),
        )
    else:
        members = sa.select(Task, CanonicalDatasetTask.harbor_name).join(
            CanonicalDatasetTask,
            sa.and_(
                CanonicalDatasetTask.task_id == Task.task_id,
                CanonicalDatasetTask.task_digest == Task.digest,
                CanonicalDatasetTask.dataset_id == source.dataset_id,
            ),
        )
    rows = (
        await session.execute(
            # A share reader sees a member only as the page lists it to them. Review
            # 1444: a public model-group audience needs no `public_task_clause` here, as
            # every dataset member is an imported public task (0 of 182,309 are not).
            members.where(
                Task.org == sa.any_(text_array({org for org, _ in families})),
                Task.name == sa.any_(text_array({name for _, name in families})),
                visible_to(principal),
            )
        )
    ).all()
    rows = [row for row in rows if (row[0].org, row[0].name) in families]
    # A benchmark may hold several versions of one family; the group's range picks.
    by_family: dict[tuple[str, str], list[tuple[Task, str]]] = {}
    for task, name in sorted(rows, key=lambda row: row[0].version, reverse=True):
        by_family.setdefault((task.org, task.name), []).append((task, name))
    current = {}
    for key, task in keyed.items():
        family = by_family.get((task.org, task.name), [])
        inside = [
            row
            for row in family
            if task_range is None or task_range[0] <= row[0].version <= task_range[1]
        ]
        same = [row for row in inside or family if row[0].task_id == task.task_id]
        if hit := (same or inside or family)[:1]:
            member, name = hit[0]
            current[key] = _CurrentTask(member.task_id, name, member.version)
    return current, {str(t.task_id): t.name if read else None for t, read in scored}


@dataclass(frozen=True, slots=True)
class _RoundTrials:
    """What a round's covered trials say about it: its newest configuration, its
    judges and routes, its contributors, and when it last finished."""

    document: dict[str, Any]
    digest: str
    judges: list[dict[str, Any]]
    credential_sources: list[str]
    contributors: list[DatasetLeaderboardContributorRead]
    latest: datetime


async def _round_trials(session: AsyncSession, trial_ids: list[UUID]) -> _RoundTrials:
    """Read the round's covered trials once, newest first."""
    finished = sa.func.coalesce(Trial.finished_at, Trial.started_at)
    rows = (
        await session.execute(
            sa.select(
                Trial.evaluation_config,
                Trial.evaluation_config_digest,
                Trial.credential_source,
                finished,
                Trial.submitted_by,
                User.display_name,
            )
            .outerjoin(User, User.user_id == Trial.submitted_by)
            .where(Trial.trial_id == sa.any_(uuid_array(trial_ids)))
            .order_by(finished.desc().nulls_last(), Trial.trial_id)
        )
    ).all()
    judges = Counter(
        json.dumps(config["judge"], sort_keys=True)
        for config, *_ in rows
        if isinstance(config.get("judge"), dict)
    )
    shares = Counter((user, name) for *_, user, name in rows)
    document, digest, _, latest, _, _ = rows[0]
    return _RoundTrials(
        document=document,
        digest=digest,
        judges=[
            {"judge": json.loads(judge), "trial_count": count}
            for judge, count in judges.most_common()
        ],
        credential_sources=sorted(
            {source.value for _, _, source, *_ in rows if source is not None}
        ),
        contributors=[
            DatasetLeaderboardContributorRead(
                name=contributor_label(name, attributed=user is not None),
                task_count=count,
            )
            for (user, name), count in shares.most_common()
        ],
        latest=latest,
    )


def _judge_key(
    judge: DatasetLeaderboardProgressJudgeConfigurationRead,
) -> dict[str, Any]:
    """A shown judge without its trial count, the part a source run can match."""
    return judge.model_dump(mode="json", exclude={"trial_count"})


def _shown_judge(document: dict[str, Any]) -> dict[str, Any] | None:
    """The judge a round would show for a trial of `document`, built as the round's own
    are so the two compare equal; None for a judge record too partial to show."""
    judge = document.get("judge")
    if (
        not isinstance(judge, dict)
        or not {"backend", "model", "effort"} <= judge.keys()
    ):
        return None
    return _judge_key(
        DatasetLeaderboardProgressJudgeConfigurationRead.model_validate(
            {**shown_judge(judge), "trial_count": 1}
        )
    )


#: The refusal when every replayable source ran an overlay the caller lacks.
_UNLOADED_OVERLAY = (
    "this round ran uploaded skills you have not uploaded; push the same "
    "folder with `se skills push` first"
)


async def _source_job(
    session: AsyncSession,
    principal: Principal,
    config_digests: frozenset[str],
    *,
    judges: Sequence[DatasetLeaderboardProgressJudgeConfigurationRead] | None = None,
    route: str | None = None,
) -> tuple[JobSubmission, dict[str, Any], str]:
    """The newest replayable job behind these digests, with its digest and document;
    caller-funded, then routeless; then a shown, fundable judge and the shown route."""
    with measure_stage("completion_source_job_ms"):
        return await _source_job_choice(
            session,
            principal,
            config_digests,
            judges=judges,
            route=route,
        )


async def _source_job_choice(
    session: AsyncSession,
    principal: Principal,
    config_digests: frozenset[str],
    *,
    judges: Sequence[DatasetLeaderboardProgressJudgeConfigurationRead] | None = None,
    route: str | None = None,
) -> tuple[JobSubmission, dict[str, Any], str]:
    """Choose the newest replayable source job behind the completion's digests."""
    produced = (
        Trial.evaluation_config_digest.in_(config_digests),
        JobSubmission.kind == HARBOR_RUN_KIND,
    )
    # An own-key gateway run names its key on the route, not as a job credential.
    funded = sa.union_all(
        sa.select(
            JobCredential.job_id,
            JobCredential.credential_id,
            sa.false().label("routed"),
        ).where(JobCredential.role == CredentialRole.AGENT),
        sa.select(
            JobGatewayRoute.job_id,
            JobGatewayRoute.credential_id,
            sa.true().label("routed"),
        ).where(JobGatewayRoute.credential_id.is_not(None)),
    ).subquery()
    this_job = funded.c.job_id == JobSubmission.job_id
    # Each job's own CLI says which kinds fund it, as a pooled row can mix CLIs.
    # Review finding shown invalid (PR 1762): one job with two CLIs' trials needs an API
    # launch naming two agents; the launcher sends one per job, and none of
    # production's 11,545 jobs ever named two.
    clis = (
        sa.select(
            Trial.job_id, Trial.evaluation_config["harness"].astext.label("harness")
        )
        .where(*produced[:1])
        .distinct()
        .subquery()
    )
    # A gateway route's key replays on the gateway, which takes only its own kind.
    cli = sa.case((funded.c.routed, sa.null()), else_=clis.c.harness)
    source = aliased(UserCredential)
    held = (
        sa.exists()
        .where(this_job, source.credential_id == funded.c.credential_id)
        .where(clis.c.job_id == JobSubmission.job_id)
        .where(*_usable(principal, source.provider, source.kind, harness=cli))
    )
    tier = sa.case((held, 0), (~sa.exists().where(this_job), 1), else_=2)
    # A kept judge replays on the caller's key of the source judge's kind, as below.
    judging, judge_key = aliased(JobCredential), aliased(UserCredential)
    judged = (
        judging.job_id == JobSubmission.job_id,
        judging.role == CredentialRole.JUDGE,
    )
    fundable = sa.or_(
        ~sa.exists().where(*judged),
        sa.exists()
        .where(*judged, judge_key.credential_id == judging.credential_id)
        .where(*_usable(principal, judge_key.provider, judge_key.kind)),
    )
    jobs = (
        await session.execute(
            sa.select(JobSubmission, tier, fundable)
            .join(Trial, Trial.job_id == JobSubmission.job_id)
            # A retired lane's jobs are left out here: nothing can launch on one.
            .where(
                *produced,
                JobSubmission.environment.in_(LIVE_LANES),
                job_evidence_allowed(principal),
                trial_evidence_allowed(principal),
            )
            .options(
                selectinload(JobSubmission.env),
                selectinload(JobSubmission.credentials),
                selectinload(JobSubmission.model_route).selectinload(
                    JobModelRoute.targets
                ),
                selectinload(JobSubmission.gateway_route),
            )
            .group_by(JobSubmission.job_id)
            # Review finding (keep this lookup bounded) checked 2026-10-31: the largest
            # digest has 292 jobs, read in 0.25 s warm, against 0.6 s for `_round_gap`
            # first, and a digest grows only by finished runs. A limit here hid sources.
            .order_by(
                tier,
                sa.func.max(Trial.finished_at).desc().nulls_last(),
                JobSubmission.job_id,
            )
        )
    ).all()
    unloadable = False
    shown = None if judges is None else [_judge_key(judge) for judge in judges]
    fallback: tuple[JobSubmission, dict[str, Any], str] | None = None
    fallback_tier, fallback_fit = 0, -1
    for job, job_tier, judge_held in jobs:
        # Review 1444: a shown judge never outranks a run the caller can fund better.
        if fallback is not None and job_tier > fallback_tier:
            break
        try:
            execution_snapshot(job)
        except RunGroupRefused:
            continue
        # A pooled row also pools runs without this overlay; pass one the caller lacks.
        # Review 1444: one lookup per overlay job stands; production's most overlay jobs
        # behind one digest is 6 (24 in all, 2026-11-03), so at most 12 short reads.
        record = job.harbor_job_config.get(SKILL_OVERLAY_CONFIG_KEY)
        if isinstance(record, Mapping) and not await own_overlay_like(
            session, principal, record
        ):
            unloadable = True
            continue
        document, digest = (
            await session.execute(
                sa.select(Trial.evaluation_config, Trial.evaluation_config_digest)
                .where(
                    Trial.job_id == job.job_id,
                    *produced[:1],
                    trial_evidence_allowed(principal),
                )
                .order_by(Trial.finished_at.desc().nulls_last())
                .limit(1)
            )
        ).one()
        # The digest leaves judge and route out: prefer both shown, on a judge key held.
        fit = (
            (shown is None or _shown_judge(document) in shown)
            + (route is None or document.get("credential_source") == route)
            + (shown is None or bool(judge_held))
        )
        if fit == 3:
            return job, document, digest
        if fit > fallback_fit:
            fallback, fallback_tier, fallback_fit = (
                (job, document, digest),
                job_tier,
                fit,
            )
    # Review 1444: no refusal for a source that misses the shown judge or route; the
    # owner judged that case impossible (2026-11-03), as the round's own trials are
    # graded by the judges it shows, so the closest source is returned.
    if fallback is not None:
        return fallback
    if unloadable:
        raise RoundCompletionRefused(_UNLOADED_OVERLAY, reason="source")
    retired: Sequence[str] = ()
    if not jobs:
        # A hidden live job is not read to choose this sentence: that read would
        # tell the caller the job exists. A retired lane comes from a visible trial.
        retired = list(
            await session.scalars(
                sa.select(JobSubmission.environment)
                .join(Trial, Trial.job_id == JobSubmission.job_id)
                .where(
                    *produced,
                    JobSubmission.environment.not_in(LIVE_LANES),
                    job_evidence_allowed(principal),
                    trial_evidence_allowed(principal),
                )
                .distinct()
            )
        )
    if names := sorted(retired):
        lanes = ", ".join(names)
        raise RoundCompletionRefused(
            f"a run you can see is on a retired lane ({lanes}), and no run of"
            " this round is one you may replay, so there is no launch to replay",
            reason="source",
        )
    raise RoundCompletionRefused(
        "no run of this round is one you may replay, so there is no launch to replay",
        reason="source",
    )


def _replay_version(configuration: DatasetLeaderboardProgressConfigurationRead) -> str:
    """The CLI version a replay pins: the round's stored one when it is a bare version;
    else the round is refused, not launched (issue 1569)."""
    # Ingest keys a replay on the bare version, so a round stored with captured text
    # stays unfilled; repairing stored rows changes digests (a data migration).
    stored = configuration.harness_version
    version = bare_version(stored)
    if version != stored or version == UNKNOWN_VERSION:
        shown = (stored.splitlines() or [""])[-1]
        raise RoundCompletionRefused(
            f"this round's recorded {configuration.harness} version ({shown!r}) is"
            " not a bare version number, so its run cannot be replayed until it is"
            " repaired",
            reason="configuration",
        )
    return version


def replay_compaction(
    harness: str, route: JobGatewayRoute | None, frozen: object
) -> dict[str, bool]:
    """Returns the agent switched off when its job froze no setting for it on a user's
    own key or a route with a window; returns nothing for any other round."""
    if route is None or harness in (frozen if isinstance(frozen, Mapping) else {}):
        return {}
    # A hosted round returns no choice, so its completion keeps its digest.
    return (
        {harness: False}
        if route.model_context_length is not None or route.is_byok
        else {}
    )


async def _replayed_launch(
    session: AsyncSession,
    principal: Principal,
    job: JobSubmission,
    configuration: DatasetLeaderboardProgressConfigurationRead,
    *,
    judge: JudgeOverride | None = None,
    agent_credential_id: UUID | None = None,
) -> RunGroupLaunchRequest:
    """The source job's launch narrowed to the round's target and planned CLI version,
    under `judge` and the agent credential `complete_gap` resolved when given."""
    harness, harness_version = configuration.harness, _replay_version(configuration)
    snapshot = execution_snapshot(job)
    entries = job.harbor_job_config.get("agents") or []
    # Each task decides its own continuation, so the source job's kwargs for it are
    # dropped and re-derived per task; no launch names it.
    kwargs, _ = split_continuation_kwargs(harness, entries[0].get("kwargs") or {})
    release = harness_release(harness)
    if release is not None:
        for name in release.pin_kwargs:
            kwargs.pop(name, None)
    credentials = dict(snapshot.credentials)
    route = job.model_route
    gateway_route = job.gateway_route
    targets = (
        [
            ModelTargetRequest(
                harness=target.harness_name, provider_model_id=target.provider_model_id
            )
            for target in sorted(route.targets, key=lambda row: row.ordinal)
            # Review 1444: the suffix match stands: no production route names a model
            # under two providers (2026-11-03), so ambiguity only refuses, and agy runs
            # before 2026-10-05 named the vendor (`google/`), which an exact pair drops.
            if target.harness_name == harness
            and is_round_model(target.provider_model_id, configuration.model_name)
        ]
        if route is not None
        else _gateway_targets(job, harness, configuration.model_name)
    )
    pairs = [
        (name, model)
        for name, model in snapshot.targets
        if name == harness
        and (model is None or is_round_model(model, configuration.model_name))
    ]
    if len(targets if targets is not None else pairs) != 1:
        raise RoundCompletionRefused(
            f"the run that produced this round does not name exactly one {harness}"
            f" target for {configuration.model_name}",
            reason="source",
        )
    models = [model for _, model in pairs if model is not None]
    # Review finding shown invalid: when `complete_gap` passed None (platform funding),
    # this repeats only `_agent_source`'s snapshot read, no query; tests call it bare.
    if agent_credential_id is None:
        agent_credential_id, _ = await _agent_credential(
            session, principal, harness, job, None
        )
    return RunGroupLaunchRequest(
        agents=[] if targets else [name for name, _ in pairs],
        models=None if targets or not models else models,
        targets=targets,
        agent_options=kwargs,
        # A round recorded at the CLI's default is filled the way it ran: no level.
        keeps_default_effort=configuration.reasoning_effort == PROVIDER_DEFAULT,
        # Review 761: a row removed or re-ranged since the round is not refused here;
        # the replay runs off and fills no digest (a refusal is the owner's call).
        compaction=replay_compaction(
            configuration.harness,
            gateway_route,
            job.harbor_job_config.get("gateway_compaction"),
        ),
        gateway="litellm" if snapshot.gateway else None,
        n_attempts=1,
        credential_id=agent_credential_id,
        judge_credential_id=(
            judge.credential_id
            if judge is not None
            else await _own_credential(
                session, principal, credentials.get(CredentialRole.JUDGE), "judge"
            )
        ),
        env=JobEnvSelectors.from_mapping(
            dict(judge.env)
            if judge is not None
            else {
                name: value
                for name, value in snapshot.env
                if name in JOB_ENV_SELECTOR_NAMES
            }
        ),
        sandbox=SandboxSelection(provider=snapshot.environment),
        max_concurrency=await _subscription_cap(
            session,
            [
                agent_credential_id,
                judge.credential_id
                if judge is not None
                else credentials.get(CredentialRole.JUDGE),
            ],
        ),
        harness_versions={harness: harness_version},
        skill_overlay_id=await _replayed_overlay(session, principal, job),
    )


async def _replayed_overlay(
    session: AsyncSession, principal: Principal, job: JobSubmission
) -> UUID | None:
    """The caller's own copy of the overlay the source job ran; it is round identity,
    and another contributor's upload is not the caller's to launch."""
    record = job.harbor_job_config.get(SKILL_OVERLAY_CONFIG_KEY)
    if not isinstance(record, Mapping):
        return None
    overlay_id = await own_overlay_like(session, principal, record)
    if overlay_id is None:
        raise RoundCompletionRefused(_UNLOADED_OVERLAY, reason="source")
    return overlay_id


def _gateway_targets(
    job: JobSubmission, harness: str, model_name: str
) -> list[ModelTargetRequest] | None:
    """A gateway run's one target as the launcher states it, or None off the gateway:
    its Harbor model name is the gateway's wrapped one, which no launch accepts."""
    gateway_route = job.gateway_route
    if gateway_route is None:
        return None
    served = (gateway_route.model, gateway_route.upstream_model)
    if not any(is_round_model(model, model_name) for model in served):
        return []
    return [
        ModelTargetRequest(
            harness=harness,
            # A self-hosted model is picked on the launcher by its entry's alias.
            provider_model_id=(
                gateway_route.entry_model
                if is_self_hosted_alias(gateway_route.entry_model)
                else gateway_selection_id(gateway_route.model)
            ),
        )
        for entry in job.harbor_job_config.get("agents") or []
        if entry.get("name") == harness
    ]


async def _subscription_cap(
    session: AsyncSession, source_ids: list[UUID | None]
) -> int | None:
    """The launcher's pre-filled cap for the first subscription route (agent, then
    judge), or `None`: one account's rate limit is shared by every trial."""
    for source_id in source_ids:
        source = await session.get(UserCredential, source_id) if source_id else None
        if source is not None and source.kind is CredentialKind.OAUTH_SUBSCRIPTION:
            return subscription_max_concurrency_default(source.provider, source.kind)
    return None


def _usable(
    principal: Principal,
    provider: Any,
    kind: Any,
    *,
    harness: str | sa.ColumnElement[str] | None = None,
) -> tuple[sa.ColumnElement[bool], ...]:
    """Match the original kind or another native CLI kind in the same round."""
    now = datetime.now(UTC)
    takes: list[sa.ColumnElement[bool]] = [UserCredential.kind == kind]
    for row in MODEL_PROVIDERS.values():
        if harness is None or row.harness is None or row.credential_provider is None:
            continue
        if isinstance(harness, str) and harness != row.harness:
            continue
        cli = () if isinstance(harness, str) else (harness == row.harness,)
        takes.append(
            sa.and_(
                *cli,
                UserCredential.provider == row.credential_provider,
                kind != CredentialKind.API_PROXY,
                UserCredential.kind.in_(row.credential_kinds),
            )
        )
    return (
        UserCredential.user_id == principal.user_id,
        UserCredential.provider == provider,
        sa.or_(*takes),
        UserCredential.revoked_at.is_(None),
        credential_live_for_selection(now),
    )


def _agent_source(job: JobSubmission) -> UUID | None:
    """The credential the source job's agent ran on: a job credential, or the key an
    own-key gateway route names; None for platform funding."""
    agent = dict(execution_snapshot(job).credentials).get(CredentialRole.AGENT)
    route = job.gateway_route
    return agent or (route.credential_id if route is not None else None)


def _agent_kinds(
    harness: str | None, source: UserCredential
) -> tuple[CredentialKind, ...]:
    """The kinds the round's CLI takes from the source's provider; a provider its row
    does not own, or no CLI (a gateway route's key), keeps the source's kind."""
    row = provider_row_for_harness(harness) if harness is not None else None
    if (
        row is not None
        and row.credential_provider is source.provider
        and source.kind in row.credential_kinds
    ):
        return row.credential_kinds
    return (source.kind,)


async def _agent_credential(
    session: AsyncSession,
    principal: Principal,
    harness: str,
    job: JobSubmission,
    chosen: UUID | None,
) -> tuple[UUID | None, list[UserCredential]]:
    """The agent's credential, `chosen` or the closest to the source's, and each live
    one of the caller's in the source's provider and a kind the CLI takes."""
    with measure_stage("completion_agent_credential_ms"):
        return await _agent_credential_choice(session, principal, harness, job, chosen)


async def _agent_credential_choice(
    session: AsyncSession,
    principal: Principal,
    harness: str,
    job: JobSubmission,
    chosen: UUID | None,
) -> tuple[UUID | None, list[UserCredential]]:
    """Choose the agent credential completion replays on from the source's route."""
    source_id = _agent_source(job)
    if source_id is None:
        if chosen is not None:
            route = job.gateway_route
            payer = (
                "a self-hosted model"
                if route is not None and is_self_hosted_alias(route.entry_model)
                else "the owner's keys"
            )
            raise RoundCompletionRefused(
                f"this round ran on {payer}, so its agent takes no credential",
                reason="credential",
            )
        return None, []
    source = await session.get(UserCredential, source_id)
    if source is None:
        raise RoundCompletionRefused(
            "the round's agent credential route is unknown", reason="credential"
        )
    # Native keys and logins share round identity. Proxy results have their own
    # provider in evaluate_configuration, and gateway routes keep their original kind.
    cli = harness if job.gateway_route is None else None
    kinds = _agent_kinds(cli, source)
    # Review finding shown invalid (PR 1762): no `unsupported` health reaches here.
    # Every registry row lists only kinds `usable_kinds_for` accepts, the gateway keeps
    # the kind the source ran on, and no live production credential was unsupported.
    choices = list(
        await session.scalars(
            sa.select(UserCredential)
            .where(*_usable(principal, source.provider, source.kind, harness=cli))
            .order_by(
                (UserCredential.credential_id == source.credential_id).desc(),
                (UserCredential.kind == source.kind).desc(),
                UserCredential.is_default.desc(),
                UserCredential.last_used_at.desc().nulls_last(),
                UserCredential.created_at.desc(),
            )
        )
    )
    named = " or ".join(
        CREDENTIAL_KIND_LABELS.get(kind, kind.value)
        for kind in sorted(kinds, key=lambda kind: kind is not source.kind)
    )
    if chosen is not None:
        if not any(choice.credential_id == chosen for choice in choices):
            raise RoundCompletionRefused(
                f"the chosen agent credential is not one of your live"
                f" {source.provider.value} {named} credentials",
                reason="credential",
            )
        return chosen, choices
    if not choices:
        raise RoundCompletionRefused(
            f"completing this round needs your own {source.provider.value}"
            f" {named} credential for the agent; add one in Settings",
            reason="credential",
        )
    return choices[0].credential_id, choices


async def _own_credential(
    session: AsyncSession,
    principal: Principal,
    source_id: UUID | None,
    role: str,
) -> UUID | None:
    """The caller's usable credential with the source's provider and kind."""
    if source_id is None:
        return None
    refused = JudgeRouteRefused if role == "judge" else RoundCompletionRefused
    source = await session.get(UserCredential, source_id)
    if source is None:
        raise refused(f"the round's {role} credential route is unknown")
    own = await session.scalar(
        sa.select(UserCredential.credential_id)
        .where(*_usable(principal, source.provider, source.kind))
        .order_by(
            (UserCredential.credential_id == source.credential_id).desc(),
            UserCredential.is_default.desc(),
            UserCredential.last_used_at.desc().nulls_last(),
            UserCredential.created_at.desc(),
        )
        .limit(1)
    )
    if own is None:
        raise refused(
            f"completing this round needs your own {source.provider.value}"
            f" {CREDENTIAL_KIND_LABELS.get(source.kind, source.kind.value)} credential"
            f" for the {role}; add one in Settings"
        )
    return own


async def _tasks_in_flight(
    session: AsyncSession,
    principal: Principal,
    source: TaskSource,
    configuration: DatasetLeaderboardProgressConfigurationRead,
    *,
    admitted: dict[str, list[str]] | None = None,
    admitted_models: HarnessModels | None = None,
) -> dict[UUID, UUID]:
    """Each task one of this caller's completions that would fill this round's row is
    still running, retries included, mapped to its group: never planned twice."""
    rows = await session.execute(
        sa.select(
            RunGroupAttemptSlot.task_id,
            RunGroupAttemptSlot.group_id,
            RunGroup.launch_request,
            JobSubmission.harbor_job_config[SKILL_OVERLAY_CONFIG_KEY][
                "manifest_digest"
            ].astext,
            JobGatewayRoute.model,
        )
        .join(RunGroup, RunGroup.group_id == RunGroupAttemptSlot.group_id)
        .join(
            RunGroupAttemptCurrentExecution,
            RunGroupAttemptCurrentExecution.slot_id == RunGroupAttemptSlot.slot_id,
        )
        .join(
            JobSubmission,
            JobSubmission.job_id == RunGroupAttemptCurrentExecution.job_id,
        )
        .outerjoin(JobGatewayRoute, JobGatewayRoute.job_id == JobSubmission.job_id)
        .where(
            # Review 1444: another contributor's completion holds nothing here; a task
            # both run lands in the row's next round, so neither trial is wasted.
            RunGroup.submitted_by == principal.user_id,
            source.holds(),
            RunGroup.idempotency_key.startswith(_KEY_PREFIX),
            JobSubmission.status.not_in(_TERMINAL),
            sa.or_(
                JobSubmission.terminal_status.is_(None),
                JobSubmission.terminal_status.not_in(_TERMINAL),
            ),
        )
    )
    return {
        task: group
        for task, group, launch, overlay, routed in rows
        if _launches_round_model(
            (launch or {}).get("run"),
            configuration,
            admitted,
            admitted_models or {},
            overlay or "",
            routed,
        )
    }


async def _held_by_family(
    session: AsyncSession,
    missing: list[UUID],
    in_flight: dict[UUID, UUID],
    *,
    task_range: tuple[int, int] | None = None,
) -> dict[UUID, UUID]:
    """`in_flight` plus each missing task whose family a running completion holds on
    another member inside `task_range`: a pooled row counts any member it admits."""
    if not in_flight:
        return in_flight
    rows = (
        await session.execute(
            sa.select(Task.task_id, Task.org, Task.name, Task.version).where(
                Task.task_id == sa.any_(uuid_array([*missing, *in_flight]))
            )
        )
    ).all()
    family = {task_id: (org, name) for task_id, org, name, _ in rows}
    inside = {
        task_id
        for task_id, _, _, version in rows
        if task_range is None or task_range[0] <= version <= task_range[1]
    }
    held = {family[task]: group for task, group in in_flight.items() if task in inside}
    return {
        **in_flight,
        **{task: held[family[task]] for task in missing if family.get(task) in held},
    }


def _admits_version(
    admitted: dict[str, list[str]],
    models: HarnessModels,
    harness: str,
    version: str,
    model: tuple[str, str],
) -> bool:
    """Whether a pooled row admits `model` at this CLI `version`: the version is listed,
    and its model list, when it has one, names the model (`schemas.HarnessModels`)."""
    listed = models.get(harness, {}).get(version)
    return version in admitted.get(harness, ()) and (
        not listed or model in map(tuple, listed)
    )


def _launches_round_model(
    run: dict[str, Any] | None,
    configuration: DatasetLeaderboardProgressConfigurationRead,
    admitted: dict[str, list[str]] | None = None,
    admitted_models: HarnessModels | None = None,
    overlay: str = "",
    routed: str | None = None,
) -> bool:
    """Whether a launch fills the row: an exact row's CLI, version, options and overlay,
    or a pooled row's (`admitted`) model, effort and version."""
    if run is None:
        return True
    provider, name = configuration.model_provider, configuration.model_name
    targets = run.get("targets") or []
    pairs = (
        [(target.get("harness"), target.get("provider_model_id")) for target in targets]
        if targets
        else [
            (agent, model)
            for agent in run.get("agents") or []
            for model in run.get("models") or [None]
        ]
    )
    pins = run.get("harness_versions") or {}
    options = launch_options(run)

    def fills(harness: str | None, model: str | None) -> bool:
        """Whether this launch's `harness` and `model` count toward the row."""
        # A self-hosted alias resolves through the running job's route, like identities.
        # Review 1444: its quantization is not compared; production scores no
        # self-hosted model at two (2026-11-03), and a false hold only waits.
        if model is not None and is_self_hosted_alias(model):
            model = routed
        # A launch spells `provider/model`, as the identity reads it; a bare name holds.
        if harness is None or model not in (None, name, f"{provider}/{name}"):
            return False
        pinned = pins.get(harness)
        if admitted is not None:
            # A pooled row merges every other option; a launch naming no effort holds.
            # Review 1444: not the default; 1,420 production trials from such launches
            # recorded xhigh, high or on (2026-11-03). A false hold only waits.
            effort = options.get(reasoning_effort_kwarg(harness))
            # A launch pinning no CLI version holds whatever the version's model list.
            return (
                harness in admitted
                and (
                    pinned is None
                    or _admits_version(
                        admitted,
                        admitted_models or {},
                        harness,
                        pinned,
                        (provider, name),
                    )
                )
                and (effort is None or str(effort) == configuration.reasoning_effort)
            )
        return (
            harness == configuration.harness
            and pinned in (None, configuration.harness_version)
            # Continuation is each task's own and no launch names it, so it is unread.
            # Review finding shown not to occur (2026-11-12): a launch stored before
            # then could name it; production had no unfinished codex job from one, and
            # the cost would be a 409 until that job ends.
            and same_options(harness, options, overlay, configuration.agent_options)
        )

    return any(fills(harness, model) for harness, model in pairs)


async def _round_holds(
    session: AsyncSession, principal: Principal, gap: RoundGap
) -> tuple[dict[UUID, UUID], dict[UUID, UUID]]:
    """The round's tasks a running completion of the caller's holds, by run group, and
    those a starting or live campaign of the round holds, by campaign."""
    in_flight = await _tasks_in_flight(
        session,
        principal,
        gap.source,
        gap.progress.configuration,
        admitted=gap.admitted,
        admitted_models=gap.admitted_models,
    )
    if gap.admitted is not None:
        in_flight = await _held_by_family(
            session, gap.missing, in_flight, task_range=gap.task_range
        )
    return in_flight, await _tasks_in_campaigns(
        session, gap.progress.configuration, gap
    )


async def _tasks_in_campaigns(
    session: AsyncSession,
    configuration: DatasetLeaderboardProgressConfigurationRead,
    gap: RoundGap,
) -> dict[UUID, UUID]:
    """Tasks a starting or live campaign of this round holds, with that campaign, so
    nobody pays twice: by its digest once a task scored, and by its setup before."""
    # Review finding shown invalid: a campaign pinned before an admin edit fills this
    # row too: `_matching_samples` takes every resolved group's trials by task id and
    # digest, and a removed or swapped member is never in `gap.missing`.
    rows = await session.execute(
        sa.select(
            CampaignTask.task_id,
            Campaign.campaign_id,
            Campaign.config_digest,
            Campaign.harness,
            Campaign.harness_version,
            Campaign.provider,
            Campaign.model,
            Campaign.reasoning_effort,
        )
        .join(Campaign, Campaign.campaign_id == CampaignTask.campaign_id)
        .where(
            gap.source.campaigns(),
            Campaign.status.in_(("starting", "filling", "open")),
            CampaignTask.state.in_(("claimed", "running")),
        )
    )

    return {
        row.task_id: row.campaign_id
        for row in rows
        if row.config_digest in gap.digests
        or (
            row.config_digest is None
            and gap.fills(
                configuration,
                harness=row.harness,
                version=row.harness_version,
                provider=row.provider,
                model=row.model,
                effort=row.reasoning_effort,
            )
        )
    }


async def _completion_key(
    session: AsyncSession,
    principal: Principal,
    round_number: int,
    tasks: list[UUID],
    run: RunGroupLaunchRequest,
    row_key: str = "",
) -> str:
    """One key per attempt at this exact plan: a double click replays one group, and
    a later attempt (after an earlier one finished) gets a fresh key."""
    material = "|".join(
        [
            principal.user_id,
            str(round_number),
            run.model_dump_json(),
            *sorted(map(str, tasks)),
            # Empty for a public Standard round, so its existing keys do not move.
            *([row_key] if row_key else []),
        ]
    )
    prefix = _KEY_PREFIX + hashlib.sha256(material.encode()).hexdigest()[:48]
    groups = list(
        await session.scalars(
            sa.select(RunGroup.group_id).where(
                RunGroup.submitted_by == principal.user_id,
                RunGroup.idempotency_key.startswith(f"{prefix}:"),
            )
        )
    )
    return f"{prefix}:{len(groups)}"
