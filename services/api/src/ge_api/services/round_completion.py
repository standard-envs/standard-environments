"""Replay one benchmark round's exact configuration for the tasks it still misses."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, selectinload

from ge_api.db.tables import (
    Campaign,
    CampaignTask,
    JobCredential,
    JobGatewayRoute,
    JobSubmission,
    Task,
    Trial,
    UserCredential,
)
from ge_api.db.tables.model_routes import JobModelRoute
from ge_api.db.tables.run_groups import (
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptSlot,
)
from ge_api.schemas import (
    RUN_GROUP_SUBSET_LIMIT,
    DatasetLeaderboardProgressConfigurationRead,
    DatasetLeaderboardProgressRead,
    JobEnvSelectors,
    ModelTargetRequest,
    RunGroupLaunchRequest,
    RunGroupSubmitRequest,
    RunGroupSubsetSelection,
    SandboxSelection,
)
from ge_api.services.agents import gateway_selection_id
from ge_api.services.dataset_leaderboard import dataset_leaderboard
from ge_api.services.evaluation_config import PROVIDER_DEFAULT
from ge_api.services.harness_releases import freeze_launch_versions
from ge_api.services.jobs import (
    grading_evidence_refusal,
    grading_replacement_is_active,
    replacement_gradings,
)
from ge_api.services.regrade import (
    latest_task_versions,
    regrade_refusals,
    stored_task_toml,
    task_regrade_refusal_reason,
    task_toml_regrade_reasons,
)
from ge_api.services.run_group_membership import group_job_membership
from ge_api.services.run_groups import RunGroupRefused, execution_snapshot
from ge_api.services.run_visibility import HARBOR_RUN_KIND
from ge_api.services.skill_overlays import own_overlay_like
from ge_api.services.trial_policy import complete_grade
from ge_core.bundle import SKILL_OVERLAY_CONFIG_KEY
from ge_core.config import LIVE_LANES
from ge_core.harbor.continuation import (
    TASK_CONTINUATION_KEY,
    split_continuation_kwargs,
)
from ge_core.harbor.harness_releases import harness_release
from ge_core.harbor.regrade_policy import agent_outputs_recorded
from ge_core.models.credential import (
    CredentialKind,
    CredentialRole,
    subscription_max_concurrency_default,
)
from ge_core.models.job_env import JOB_ENV_SELECTOR_NAMES
from ge_core.models.model_shapes import is_self_hosted_alias
from ge_core.ports.identity import Principal
from ge_core.ports.runner import RunStatus
from ge_core.ports.storage import ObjectStorage

_KEY_PREFIX = "complete-round:"
_TERMINAL = (RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED)
_KIND_LABELS = {
    CredentialKind.OAUTH_SUBSCRIPTION: "subscription",
    CredentialKind.API_KEY: "API key",
}


class RoundCompletionRefused(Exception):
    """A round this caller cannot complete exactly; the message says why."""


class JudgeRouteRefused(RoundCompletionRefused):
    """Only the round's judge route stops this caller; another judge would not."""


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
class RoundCompletion:
    """The incomplete round, the run-group requests that re-run its missing tasks,
    and the tasks whose agent output only needs grading again."""

    progress: DatasetLeaderboardProgressRead
    requests: list[RunGroupSubmitRequest]
    regrades: list[RoundRegrade]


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
) -> RoundCompletion:
    """Requests that run every missing task with the round's own model configuration
    (and `judge` when given); anything not matched exactly is refused with why."""
    progress, missing = await _round_gap(
        session, principal, dataset_id, incomplete_offset, page_size
    )
    if progress.configuration.digest != config_digest:
        raise RoundCompletionRefused(
            "the incomplete rounds changed since this page loaded; refresh and retry"
        )
    if not harness_versions_enabled:
        raise RoundCompletionRefused(
            "this deployment cannot pin a CLI version, so it cannot match the round"
        )
    in_flight = await _tasks_in_flight(session, principal, dataset_id)
    remaining = [task for task in missing if task not in in_flight]
    if not remaining:
        raise RoundCompletionRefused(
            "a completion of these tasks is still running (run group"
            f" {in_flight[missing[0]]}); it fills the round when it finishes"
        )
    claimed = await _tasks_in_campaigns(session, dataset_id, progress.configuration)
    remaining = [task for task in remaining if task not in claimed]
    if not remaining:
        raise RoundCompletionRefused(
            "an open campaign is running these tasks; it fills the round when it ends"
        )
    if judge is not None and judge.credential_id is not None:
        await _caller_credential(session, principal, judge.credential_id)
    regrades, regrading = await _regradable(
        session, principal, progress.configuration.stored_digest, remaining, storage
    )
    remaining = [task for task in remaining if task not in regrades.keys() | regrading]
    if not remaining and not regrades:
        raise RoundCompletionRefused(
            "these tasks' regrades are still running; they fill the round when done"
        )
    if not remaining:
        return RoundCompletion(
            progress,
            [],
            [RoundRegrade(task, trial) for task, trial in regrades.items()],
        )
    job = await _source_job(session, principal, progress.configuration.stored_digest)
    run = await _replayed_launch(
        session,
        principal,
        job,
        progress,
        max_spend_per_run_usd=await _own_launch_spend_limit(session, principal, job),
        judge=judge,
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
            f"{progress.configuration.harness} {progress.configuration.harness_version}"
            f" can no longer be launched: {exc}"
        ) from exc
    requests = []
    for start in range(0, len(remaining), RUN_GROUP_SUBSET_LIMIT):
        chunk = remaining[start : start + RUN_GROUP_SUBSET_LIMIT]
        requests.append(
            RunGroupSubmitRequest(
                dataset_id=dataset_id,
                selection=RunGroupSubsetSelection(mode="subset", task_ids=chunk),
                idempotency_key=await _completion_key(
                    session, principal, progress.round_number, chunk, run
                ),
                run=run,
            )
        )
    return RoundCompletion(
        progress,
        requests,
        [RoundRegrade(task, trial) for task, trial in regrades.items()],
    )


async def _regradable(
    session: AsyncSession,
    principal: Principal,
    config_digest: str,
    tasks: list[UUID],
    storage: ObjectStorage,
) -> tuple[dict[UUID, UUID], set[UUID]]:
    """Each task whose agent finished in this configuration under the caller's own run
    but went ungraded, mapped to the newest trial `retry-grading` would take; and the
    tasks whose newest such trial already has a regrade queued or running."""
    if not tasks:
        return {}, set()
    rows = await session.execute(
        sa.select(Trial, JobSubmission, Task)
        .join(JobSubmission, JobSubmission.job_id == Trial.job_id)
        .join(Task, Task.task_id == Trial.task_id)
        .where(
            Trial.task_digest == Task.digest,
            Trial.evaluation_config_digest == config_digest,
            Trial.task_id.in_(tasks),
            Trial.submitted_by == principal.user_id,
            # Harbor records a multi-step trial's agent results per step.
            sa.or_(
                sa.func.jsonb_typeof(Trial.harbor_payload["agent_result"]) == "object",
                sa.func.jsonb_typeof(Trial.harbor_payload["step_results"]) == "array",
            ),
            JobSubmission.purged_at.is_(None),
            JobSubmission.retry_of_trial_id.is_(None),
            ~complete_grade(),
        )
        .order_by(Trial.task_id, Trial.finished_at.desc().nulls_last())
    )
    found = [
        (trial, source, stored)
        for trial, source, stored in rows.tuples()
        if trial.task_id is not None and agent_outputs_recorded(trial.harbor_payload)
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
    for trial, source, stored in found:
        task_id = trial.task_id
        if task_id is None or task_id in candidates:
            continue
        # Harbor's own rule (a shared step needs its record), as retry-grading applies.
        reasons = task_toml_regrade_reasons(
            stored,
            texts[stored.archive_digest],
            trial,
            refusals.get(trial.trial_id, ()),
        )
        if task_regrade_refusal_reason(reasons) is not None:
            continue
        if grading_evidence_refusal(source, trial) is None:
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
            "the chosen judge credential is not one of your live credentials"
        )


async def _round_gap(
    session: AsyncSession,
    principal: Principal,
    dataset_id: UUID,
    incomplete_offset: int,
    page_size: int,
) -> tuple[DatasetLeaderboardProgressRead, list[UUID]]:
    """The round at this panel position and every task it misses, all pages."""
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
            and (page.configuration.digest, page.round_number)
            != (progress.configuration.digest, progress.round_number)
        ):
            raise RoundCompletionRefused(
                "this round is complete or no longer offered; refresh the leaderboard"
            )
        progress = page
        if not page.missing_tasks:
            break
        missing.extend(task.task_id for task in page.missing_tasks)
    assert progress is not None
    if not missing:
        raise RoundCompletionRefused("this round has no missing tasks left")
    return progress, missing


async def _source_job(
    session: AsyncSession, principal: Principal, config_digest: str
) -> JobSubmission:
    """The newest replayable job that produced this digest: a round can hold several
    routes, so one the caller holds comes first, then one naming no credential."""
    produced = (
        Trial.evaluation_config_digest == config_digest,
        JobSubmission.kind == HARBOR_RUN_KIND,
    )
    # An own-key gateway run names its key on the route, not as a job credential.
    funded = sa.union_all(
        sa.select(JobCredential.job_id, JobCredential.credential_id).where(
            JobCredential.role == CredentialRole.AGENT
        ),
        sa.select(JobGatewayRoute.job_id, JobGatewayRoute.credential_id).where(
            JobGatewayRoute.credential_id.is_not(None)
        ),
    ).subquery()
    this_job = funded.c.job_id == JobSubmission.job_id
    source = aliased(UserCredential)
    held = (
        sa.exists()
        .where(this_job, source.credential_id == funded.c.credential_id)
        .where(*_usable(principal, source.provider, source.kind))
    )
    jobs = (
        await session.scalars(
            sa.select(JobSubmission)
            .join(Trial, Trial.job_id == JobSubmission.job_id)
            # A retired lane's jobs are left out here: nothing can launch on one.
            .where(*produced, JobSubmission.environment.in_(LIVE_LANES))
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
                held.desc(),
                (~sa.exists().where(this_job)).desc(),
                sa.func.max(Trial.finished_at).desc().nulls_last(),
                JobSubmission.job_id,
            )
        )
    ).all()
    for job in jobs:
        try:
            execution_snapshot(job)
        except RunGroupRefused:
            continue
        return job
    retired = (
        ()
        if jobs
        else await session.scalars(
            sa.select(JobSubmission.environment)
            .join(Trial, Trial.job_id == JobSubmission.job_id)
            .where(*produced, JobSubmission.environment.not_in(LIVE_LANES))
            .distinct()
        )
    )
    if names := sorted(retired):
        raise RoundCompletionRefused(
            f"this round ran only on a retired lane ({', '.join(names)}),"
            " so there is no launch to replay"
        )
    raise RoundCompletionRefused(
        "no platform run produced this round (for example, only CLI imports),"
        " so there is no launch to replay"
    )


def _is_round_model(model: str | None, model_name: str) -> bool:
    """Whether a launch model id such as `openai/gpt-6.1-sol` names the round's."""
    return model is not None and (
        model == model_name or model.endswith(f"/{model_name}")
    )


async def _replayed_launch(
    session: AsyncSession,
    principal: Principal,
    job: JobSubmission,
    progress: DatasetLeaderboardProgressRead,
    *,
    max_spend_per_run_usd: float | None = None,
    judge: JudgeOverride | None = None,
) -> RunGroupLaunchRequest:
    """The source job's launch narrowed to the round's target, pinned to its observed
    CLI version, and under `judge` instead of the source's judge when given."""
    configuration = progress.configuration
    harness, harness_version = configuration.harness, configuration.harness_version
    snapshot = execution_snapshot(job)
    entries = job.harbor_job_config.get("agents") or []
    # The round's identity decides continuation; its kwargs are re-derived per task.
    kwargs, _ = split_continuation_kwargs(harness, entries[0].get("kwargs") or {})
    continues = configuration.agent_options.get(TASK_CONTINUATION_KEY) is True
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
            if target.harness_name == harness
            and _is_round_model(target.provider_model_id, configuration.model_name)
        ]
        if route is not None
        else _gateway_targets(job, harness, configuration.model_name)
    )
    pairs = [
        (name, model)
        for name, model in snapshot.targets
        if name == harness
        and (model is None or _is_round_model(model, configuration.model_name))
    ]
    if len(targets if targets is not None else pairs) != 1:
        raise RoundCompletionRefused(
            f"the run that produced this round does not name exactly one {harness}"
            f" target for {configuration.model_name}"
        )
    models = [model for _, model in pairs if model is not None]
    return RunGroupLaunchRequest(
        agents=[] if targets else [name for name, _ in pairs],
        models=None if targets or not models else models,
        targets=targets,
        agent_options=kwargs,
        continue_until_budget=continues,
        # Off for the round's agent only when its run had a window and sent it no
        # setting; a hosted round says nothing, so its completion's digest stays.
        # Review 761: a row removed or re-ranged since the round is not refused here;
        # the replay runs off and fills no digest (a refusal is the owner's call).
        compaction=(
            {configuration.harness: False}
            if gateway_route is not None
            and gateway_route.model_context_length is not None
            and configuration.harness
            not in (job.harbor_job_config.get("gateway_compaction") or {})
            else {}
        ),
        gateway="litellm" if snapshot.gateway else None,
        n_attempts=1,
        credential_id=await _own_credential(
            session,
            principal,
            credentials.get(CredentialRole.AGENT)
            or (gateway_route.credential_id if gateway_route is not None else None),
            "agent",
        ),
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
                credentials.get(CredentialRole.AGENT),
                judge.credential_id
                if judge is not None
                else credentials.get(CredentialRole.JUDGE),
            ],
        ),
        max_spend_per_run_usd=max_spend_per_run_usd,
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
        raise RoundCompletionRefused(
            "this round ran uploaded skills you have not uploaded; push the same "
            "folder with `ge skills push` first"
        )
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
    if not any(_is_round_model(model, model_name) for model in served):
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


async def _own_launch_spend_limit(
    session: AsyncSession, principal: Principal, job: JobSubmission
) -> float | None:
    """The spend limit the source job's launch stated, when this caller launched it;
    another contributor's limit is theirs, so the caller's Settings number applies."""
    if job.submitted_by != principal.user_id:
        return None
    launches = sa.select(group_job_membership(job_ids=[job.job_id]).c.group_id)
    return await session.scalar(
        sa.select(RunGroup.max_spend_per_run_usd).where(RunGroup.group_id.in_(launches))
    )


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
    principal: Principal, provider: Any, kind: Any
) -> tuple[sa.ColumnElement[bool], ...]:
    """Filters for a credential of the caller's with this provider and kind that works
    now; both may be values or columns."""
    now = datetime.now(UTC)
    return (
        UserCredential.user_id == principal.user_id,
        UserCredential.provider == provider,
        UserCredential.kind == kind,
        UserCredential.revoked_at.is_(None),
        sa.or_(UserCredential.expires_at.is_(None), UserCredential.expires_at > now),
    )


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
            f" {_KIND_LABELS.get(source.kind, source.kind.value)} credential"
            f" for the {role}; add one in Settings"
        )
    return own


async def _tasks_in_flight(
    session: AsyncSession, principal: Principal, dataset_id: UUID
) -> dict[UUID, UUID]:
    """Each task one of this caller's completions is still running, retries included
    (the slot's current execution), mapped to its group: never planned twice."""
    rows = await session.execute(
        sa.select(RunGroupAttemptSlot.task_id, RunGroupAttemptSlot.group_id)
        .join(RunGroup, RunGroup.group_id == RunGroupAttemptSlot.group_id)
        .join(
            RunGroupAttemptCurrentExecution,
            RunGroupAttemptCurrentExecution.slot_id == RunGroupAttemptSlot.slot_id,
        )
        .join(
            JobSubmission,
            JobSubmission.job_id == RunGroupAttemptCurrentExecution.job_id,
        )
        .where(
            RunGroup.submitted_by == principal.user_id,
            RunGroup.dataset_id == dataset_id,
            RunGroup.idempotency_key.startswith(_KEY_PREFIX),
            JobSubmission.status.not_in(_TERMINAL),
            sa.or_(
                JobSubmission.terminal_status.is_(None),
                JobSubmission.terminal_status.not_in(_TERMINAL),
            ),
        )
    )
    return {task: group for task, group in rows}


async def _tasks_in_campaigns(
    session: AsyncSession,
    dataset_id: UUID,
    configuration: DatasetLeaderboardProgressConfigurationRead,
) -> set[UUID]:
    """Tasks a starting or live campaign of this round holds, so nobody pays for one
    twice: by its digest once a task scored, and by its setup before that."""
    rows = await session.execute(
        sa.select(
            CampaignTask.task_id,
            Campaign.config_digest,
            Campaign.harness,
            Campaign.harness_version,
            Campaign.provider,
            Campaign.model,
            Campaign.reasoning_effort,
        )
        .join(Campaign, Campaign.campaign_id == CampaignTask.campaign_id)
        .where(
            Campaign.dataset_id == dataset_id,
            Campaign.status.in_(("starting", "filling", "open")),
            CampaignTask.state.in_(("claimed", "running")),
        )
    )
    # Review finding shown invalid: an unscored campaign matches without provider or
    # options. No harness, version, effort and model runs on two providers in the data,
    # and these stored shapes differ. A false match only waits for the first score,
    # while a false mismatch pays for that task twice.
    return {
        task_id
        for task_id, digest, harness, version, provider, model, effort in rows
        if digest == configuration.stored_digest
        or (
            digest is None
            and (harness, version, effort or PROVIDER_DEFAULT)
            == (
                configuration.harness,
                configuration.harness_version,
                configuration.reasoning_effort,
            )
            and _is_round_model(f"{provider}/{model}", configuration.model_name)
        )
    }


async def _completion_key(
    session: AsyncSession,
    principal: Principal,
    round_number: int,
    tasks: list[UUID],
    run: RunGroupLaunchRequest,
) -> str:
    """One key per attempt at this exact plan: a double click replays one group, and
    a later attempt (after an earlier one finished) gets a fresh key."""
    material = "|".join(
        [
            principal.user_id,
            str(round_number),
            run.model_dump_json(),
            *sorted(map(str, tasks)),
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
