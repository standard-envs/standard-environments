"""Submit and read immutable multi-task run groups (Ticket 154)."""

from __future__ import annotations

import base64
import binascii
import json
import logging
import struct
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from functools import partial
from itertools import chain
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.credentials import UserCredential
from ge_api.db.tables.jobs import JobSubmission
from ge_api.db.tables.run_groups import RunGroup
from ge_api.deps import (
    Admin,
    ApiConfig,
    CoreServices,
    CurrentUser,
    DbSession,
    HarnessRegistry,
    ImageLivenessDep,
    ImagePublisher,
    ModelCatalogs,
)
from ge_api.schemas import (
    ComparisonVerdictRead,
    Page,
    RunGroupAdditionalGradingRead,
    RunGroupAdditionalGradingRequest,
    RunGroupAttemptExecutionRead,
    RunGroupCohortIneligibleRead,
    RunGroupCohortRead,
    RunGroupComparisonRead,
    RunGroupComparisonSubmitRequest,
    RunGroupLaneRead,
    RunGroupLaneReadinessRead,
    RunGroupLaunchRequest,
    RunGroupLineagePage,
    RunGroupOperatorRetryRead,
    RunGroupOperatorRetryRequest,
    RunGroupOperatorRetryStateRead,
    RunGroupRead,
    RunGroupResultRecoveryRead,
    RunGroupSubmitRequest,
    require_one_task_source,
)
from ge_api.services.additional_gradings import add_judge_to_run_group
from ge_api.services.comparison_verdict_reads import group_verdicts
from ge_api.services.comparison_verdicts import record_origin
from ge_api.services.continuation import read_task_continuations
from ge_api.services.credentials import (
    CredentialForbidden,
    CredentialNotFound,
    CredentialPreflight,
    CredentialSelectionAmbiguous,
    CredentialUnusable,
    read_credential,
)
from ge_api.services.harness_releases import (
    UncatalogedHarnessVersion,
    freeze_launch_versions,
    refresh_missing_picks,
    selected_launch_picks,
    target_harnesses,
)
from ge_api.services.jobs import (
    JobSubmissionRefused,
    ModelAdmission,
    longest_declared_run,
    publish_admitted_images,
    require_launch_judge,
    require_stored_archive,
    subjects_admit_raw_judge,
    submit_task_job,
)
from ge_api.services.launch_admission import admit_launch
from ge_api.services.owner_key_spend import may_spend_owner_keys
from ge_api.services.run_group_keys import store_group_keys
from ge_api.services.run_group_lanes import (
    lane_for,
    lane_readiness,
    remote_lane_reasons,
    require_docker_lane,
)
from ge_api.services.run_group_retries import (
    GradingRegrade,
    list_run_group_attempt_execution_history,
    read_run_group_operator_retry_state,
    recover_run_group_results,
    retry_run_group_failures,
)
from ge_api.services.run_group_summaries import (
    list_run_groups,
    read_stored_run_group,
    store_answer,
    store_run_group,
)
from ge_api.services.run_groups import (
    PreparedRunGroup,
    RunGroupCohortIneligible,
    RunGroupForbidden,
    RunGroupNotFound,
    RunGroupRefused,
    can_price_run_groups,
    cancel_run_group,
    comparison_group_count,
    finalize_run_group,
    launch_record,
    operator_cancel_run_group,
    pause_run_group,
    prepare_run_group,
    read_run_group,
    read_run_group_cohort,
    read_run_groups,
    require_package_selection,
    require_team_lane,
    resume_run_group,
    with_task_drafts,
)
from ge_api.services.sandbox import (
    ImageLiveness,
    ImagePublishPending,
    ImagePublishStarter,
    SandboxPreflightPending,
    defer_publish,
    gateway_when_reachable,
    resolve_run_group_sandboxes,
    version_admission,
)
from ge_api.services.skill_overlays import (
    SkillOverlayNotFound,
    launch_overlay_record,
)
from ge_api.services.task_launcher import group_as_its_tasks_run
from ge_api.services.team_submission import (
    ChildSandbox,
    TeamLaunch,
    plan_group,
    resolve_start_sh_launch,
    submit_team_jobs,
)
from ge_api.services.visibility import workbench_targets
from ge_api.settings import ApiSettings
from ge_cli_core.team import TEAM_HARNESS
from ge_core.adapters.factory import Services
from ge_core.adapters.model_catalogs import ModelCatalogService
from ge_core.config import RunnerEnvironment
from ge_core.gcp_batch.manifest import GRADED_IN_PLACE
from ge_core.harbor.continuation import TaskContinuation
from ge_core.harbor.harness_registry import HarnessRegistryView
from ge_core.ports.identity import Principal
from ge_core.ports.meter import SpendRefused, enforce_ceiling, total_estimated_usd
from ge_core.ports.model_gateway import ModelTarget
from ge_core.retry_policy import SystemErrorKind

logger = logging.getLogger(__name__)
type ResolvedSandbox = (
    tuple[str, dict[str, Any]] | ImagePublishPending | SandboxPreflightPending
)
router = APIRouter(prefix="/run-groups", tags=["run-groups"])
_LINEAGE_CURSOR = struct.Struct("!IIII")


def _encode_lineage_cursor(cursor: tuple[int, int, int, int] | None) -> str | None:
    if cursor is None:
        return None
    return base64.urlsafe_b64encode(_LINEAGE_CURSOR.pack(*cursor)).decode().rstrip("=")


def _decode_lineage_cursor(cursor: str | None) -> tuple[int, int, int, int] | None:
    if cursor is None:
        return None
    try:
        padding = "=" * (-len(cursor) % 4)
        payload = base64.b64decode(cursor + padding, altchars=b"-_", validate=True)
        return _LINEAGE_CURSOR.unpack(payload)
    except (binascii.Error, struct.error) as exc:
        raise HTTPException(status_code=422, detail="invalid lineage cursor") from exc


@router.get("", response_model=Page[RunGroupRead], summary="List benchmark run groups")
async def list_run_groups_route(
    principal: CurrentUser,
    session: DbSession,
    settings: ApiConfig,
    dataset_id: Annotated[UUID | None, Query()] = None,
    custom_benchmark_id: Annotated[UUID | None, Query()] = None,
    group_id: Annotated[list[UUID] | None, Query()] = None,
    limit: Annotated[int, Query(ge=1)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[RunGroupRead]:
    """List one source's groups; each repeated `group_id` narrows the list to it."""
    try:
        require_one_task_source(dataset_id, custom_benchmark_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    limit = min(limit, settings.max_page_size)
    groups, total = await list_run_groups(
        session,
        principal,
        dataset_id=dataset_id,
        custom_benchmark_id=custom_benchmark_id,
        group_ids=group_id,
        limit=limit,
        offset=offset,
    )
    return Page(items=groups, total=total, limit=limit, offset=offset)


@router.get(
    "/readiness",
    response_model=RunGroupLaneReadinessRead,
    summary="Read benchmark execution-lane readiness",
)
async def read_run_group_lane_readiness(
    principal: CurrentUser, session: DbSession, services: CoreServices
) -> RunGroupLaneReadinessRead:
    del principal
    return RunGroupLaneReadinessRead(
        lanes=[
            RunGroupLaneRead(
                provider=status.lane.provider,
                label=status.lane.label,
                description=status.lane.description,
                accepts_drafts=status.lane.accepts_drafts,
                sizes_boot_disk=status.lane.sizes_boot_disk,
                takes_provisioning_model=status.lane.takes_provisioning_model,
                supports_team_harness=status.lane.supports_team_harness,
                supports_start_sh=status.lane.supports_start_sh,
                ready=status.ready,
                can_prepare=status.can_prepare,
                reason="; ".join(status.reasons) or None,
            )
            for status in await lane_readiness(services, session)
        ]
    )


class HarnessVersionConflict(HTTPException):
    """A launch conflict identifying one uncataloged harness release."""

    def __init__(
        self,
        message: str,
        release: UncatalogedHarnessVersion,
        comparison_run: int | None,
    ) -> None:
        """Carry release metadata alongside the existing HTTP conflict detail."""
        super().__init__(status.HTTP_409_CONFLICT, detail=message)
        self.release = release
        self.comparison_run = comparison_run


async def harness_version_conflict_response(
    _request: Request, exc: Exception
) -> JSONResponse:
    """Preserve the plain detail string and add release metadata as a sibling field."""
    assert isinstance(exc, HarnessVersionConflict)
    release: dict[str, str | int] = {
        "code": "uncataloged_harness_version",
        "harness": exc.release.harness,
        "version": exc.release.version,
    }
    if exc.comparison_run is not None:
        release["comparison_run"] = exc.comparison_run
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail, "harness_version_refusal": release},
    )


@contextmanager
def http_refusals(*, comparison_run: int | None = None) -> Iterator[None]:
    """Map a launch refusal to the status the single-group route has always sent;
    `comparison_run` is the one-based position of a refused comparison run."""
    prefix = f"compared version {comparison_run}: " if comparison_run else ""
    try:
        yield
    except RunGroupNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"{prefix}{exc}"
        ) from exc
    except SpendRefused as exc:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED, detail=f"{prefix}{exc}"
        ) from exc
    except (
        RunGroupRefused,
        JobSubmissionRefused,
        CredentialSelectionAmbiguous,
        CredentialUnusable,
    ) as exc:
        message = f"{prefix}{exc}"
        release = exc.__cause__
        if isinstance(release, UncatalogedHarnessVersion):
            raise HarnessVersionConflict(message, release, comparison_run) from exc
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=message
        ) from exc
    except RunGroupForbidden as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=f"{prefix}{exc}"
        ) from exc
    except CredentialForbidden as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"{prefix}a credential belongs to the user who registered it",
        ) from exc
    except CredentialNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"{prefix}no credential {exc}"
        ) from exc
    except SkillOverlayNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"{prefix}{exc}"
        ) from exc


async def _preflight_lane(
    session: AsyncSession, services: Services, run: RunGroupLaunchRequest
) -> None:
    """The lane's own readiness, checked once per request."""
    if refusal := services.settings.runner.lane_refusal(run.sandbox.provider):
        raise RunGroupRefused(refusal)
    if run.sandbox.provider == RunnerEnvironment.DOCKER.value:
        await require_docker_lane(services)
    elif reasons := await remote_lane_reasons(run.sandbox.provider, services, session):
        raise RunGroupRefused("; ".join(reasons))


async def _check_launch(
    session: AsyncSession,
    principal: Principal,
    services: Services,
    run: RunGroupLaunchRequest,
) -> dict[str, Any] | None:
    """A launch's own refusals that reach nothing outside this request; returns the
    overlay record it would freeze, None for the image's own skills."""
    if run.gateway == "litellm" and services.gateway_route_lifecycle is None:
        raise JobSubmissionRefused("LiteLLM gateway is not configured")
    for credential_id in (
        run.credential_id,
        run.judge_credential_id,
        *run.seat_credential_ids,
        *sorted(run.package_credential_ids),
    ):
        if credential_id is not None:
            await read_credential(
                session, credential_id=credential_id, user_id=principal.user_id
            )
    return await launch_overlay_record(session, principal, run.skill_overlay_id)


async def _resolve_sandboxes(
    *,
    session: AsyncSession,
    principal: Principal,
    services: Services,
    image_publisher: ImagePublishStarter | None,
    image_liveness: ImageLiveness | None,
    run: RunGroupLaunchRequest,
    prepared: PreparedRunGroup,
) -> list[ResolvedSandbox]:
    """Resolve every task's sandbox and defer publication until the total fits."""
    for selected in prepared.tasks:
        require_stored_archive(selected.ran)
    resolved_sandboxes = await resolve_run_group_sandboxes(
        run.sandbox,
        settings=services.settings,
        # A slot's draft resolves as itself, so it is admitted like a lone draft run.
        tasks=[selected.ran for selected in prepared.tasks],
        session=session,
        image_publisher=defer_publish(image_publisher) if principal.is_admin else None,
        image_liveness=image_liveness,
        gateway=run.gateway,
        storage=services.storage,
        start_sh=run.start_sh is not None,
    )
    # A task held on 422's publish wait or 427's deferred liveness probe carries
    # no execution plan yet; the uniform-plan check only binds resolved tasks.
    resolved_plans = [
        r
        for r in resolved_sandboxes
        if not isinstance(r, (ImagePublishPending, SandboxPreflightPending))
    ]
    shared_sandbox_plans = {
        (
            environment,
            tuple(
                sorted(
                    (key, repr(value))
                    for key, value in kwargs.items()
                    if key not in lane_for(environment).per_task_kwargs
                )
            ),
        )
        for environment, kwargs in resolved_plans
    }
    if len(shared_sandbox_plans) > 1:
        raise RunGroupRefused("child jobs resolved to different execution plans")
    return list(resolved_sandboxes)


async def _cover_longest_run(
    services: Services,
    credential_preflight: CredentialPreflight,
    arms: Sequence[tuple[RunGroupLaunchRequest, PreparedRunGroup]],
) -> dict[str | None, TaskContinuation]:
    """Read every arm's task.toml facts once and cover the preflight for the longest
    run any task declares, before a job row naming a credential is written."""
    try:
        continuations = await read_task_continuations(
            services.storage,
            {
                selected.ran.archive_digest
                for _, entry in arms
                for selected in entry.tasks
            },
        )
    except ValueError as exc:
        raise RunGroupRefused(str(exc)) from exc
    credential_preflight.cover(
        max(
            longest_declared_run(
                (
                    continuations[selected.ran.archive_digest]
                    for selected in entry.tasks
                ),
                # Each team or package round has its own job.
                n_attempts=1
                if run.team_lineup or run.start_sh is not None
                else run.n_attempts,
                agents=[TEAM_HARNESS]
                if run.team_lineup or run.start_sh is not None
                else run.agents,
                models=run.models,
                targets=[
                    ModelTarget(target.harness, target.provider_model_id)
                    for target in run.targets or ()
                ],
            )
            for run, entry in arms
        )
    )
    return continuations


def _child_sandbox(resolved: ResolvedSandbox) -> ChildSandbox:
    """One task's resolved sandbox and the wait its jobs start under."""
    if isinstance(resolved, ImagePublishPending):
        return ChildSandbox(
            resolved.environment,
            resolved.environment_kwargs,
            image_publish_workflow_id=resolved.workflow_id,
        )
    if isinstance(resolved, SandboxPreflightPending):
        return ChildSandbox(
            RunnerEnvironment.GCPBATCH.value,
            resolved.environment_kwargs,
            preflight_pending=True,
        )
    return ChildSandbox(*resolved)


async def _resolve_package_group(
    context: TeamLaunch,
    launch: RunGroupLaunchRequest,
    prepared: PreparedRunGroup,
    sandboxes: Sequence[ResolvedSandbox],
) -> tuple[dict[UUID, dict[str, Any]], list[ResolvedSandbox]]:
    """Resolve every package and its final grading placement before creating jobs."""
    if launch.team_lineup is not None:
        await plan_group(context.services.storage, prepared, launch, context.versions)
    packages: dict[UUID, dict[str, Any]] = {}
    resolved: list[ResolvedSandbox] = []
    placements: set[bool] = set()
    for selected, sandbox in zip(prepared.tasks, sandboxes, strict=True):
        assert isinstance(sandbox, tuple)
        task = selected.task
        config, kwargs = await resolve_start_sh_launch(
            context, launch.package_job(task.task_id), task, sandbox[1]
        )
        packages[task.task_id] = config
        resolved.append((sandbox[0], kwargs))
        placements.add(bool(kwargs.get(GRADED_IN_PLACE)))
    if len(placements) > 1:
        raise RunGroupRefused("package jobs resolved to different grading placements")
    return packages, resolved


def _require_group_launch_judge(
    launch: RunGroupLaunchRequest,
    prepared: PreparedRunGroup,
    continuations: Mapping[str | None, TaskContinuation],
    *,
    resolved_sandboxes: Sequence[ResolvedSandbox] | None = None,
    packages: Mapping[UUID, dict[str, Any]] | None = None,
) -> None:
    """Refuse a group up front if any task requires a judge and none is selected."""
    if not isinstance(continuations, Mapping) or not any(
        isinstance(facts, TaskContinuation) and facts.requires_judge
        for facts in continuations.values()
    ):
        return
    env = launch.env.as_mapping()
    sandboxes: Sequence[ResolvedSandbox | None] = (
        resolved_sandboxes
        if resolved_sandboxes is not None
        else (None,) * len(prepared.tasks)
    )
    for selected, resolved in zip(prepared.tasks, sandboxes, strict=True):
        facts = continuations.get(selected.ran.archive_digest)
        graded_in_place = bool(
            packages is not None
            and resolved is not None
            and _child_sandbox(resolved).environment_kwargs.get(GRADED_IN_PLACE)
        )
        require_launch_judge(
            selected.ran,
            requires_judge=isinstance(facts, TaskContinuation) and facts.requires_judge,
            env=env,
            judge_credential_id=launch.judge_credential_id,
            graded_in_place=graded_in_place,
        )


async def _fan_out_group(
    *,
    session: AsyncSession,
    principal: Principal,
    services: Services,
    settings: ApiSettings,
    catalogs: ModelCatalogService,
    harness_registry: HarnessRegistryView,
    body: RunGroupSubmitRequest,
    prepared: PreparedRunGroup,
    frozen_versions: dict[str, str],
    comparison_id: UUID | None,
    resolved_sandboxes: list[ResolvedSandbox],
    credential_preflight: CredentialPreflight,
    continuations: Mapping[str | None, TaskContinuation],
    model_admission: ModelAdmission,
    campaign_id: UUID | None = None,
    organization_id: UUID | None = None,
    packages: Mapping[UUID, dict[str, Any]] | None = None,
) -> tuple[RunGroup, list[JobSubmission]]:
    """Create one prepared group's child jobs and persist the group."""
    launch = body.run
    _require_group_launch_judge(
        launch,
        prepared,
        continuations,
        resolved_sandboxes=resolved_sandboxes,
        packages=packages,
    )
    if packages is None and launch.team_lineup is not None:
        jobs, team_targets = await submit_team_jobs(
            TeamLaunch(
                session,
                principal,
                services,
                settings,
                catalogs,
                harness_registry,
                model_admission,
                frozen_versions,
            ),
            launch,
            prepared,
            [_child_sandbox(resolved) for resolved in resolved_sandboxes],
            continuations,
            organization_id,
            credential_preflight,
        )
        group = await finalize_run_group(
            session,
            principal,
            body,
            prepared,
            jobs,
            campaign_id=campaign_id,
            organization_id=organization_id,
            team_targets=team_targets,
        )
        return group, jobs
    skill_overlay = await launch_overlay_record(
        session, principal, launch.skill_overlay_id
    )
    # The session holds loaded rows weakly, so after GC each child's `session.get`
    # would read the launch's keys again; holding them here keeps it to one read.
    _held_keys = [
        await session.get(UserCredential, credential_id)
        for credential_id in (launch.credential_id, launch.judge_credential_id)
        if credential_id is not None
    ]
    raw_judge_batch: list[bool] | None = None

    async def _raw_judge_admitted(index: int) -> bool:
        """Batch fork-lineage admission across the group on the first raw judge."""
        nonlocal raw_judge_batch
        if raw_judge_batch is None:
            raw_judge_batch = await subjects_admit_raw_judge(
                session,
                [item.ran for item in prepared.tasks],
                principal.user_id,
            )
        return raw_judge_batch[index]

    jobs = []
    rounds_per_task = launch.n_attempts if packages is not None else 1
    children = (
        (index, selected, resolved)
        for index, (selected, resolved) in enumerate(
            zip(prepared.tasks, resolved_sandboxes, strict=True)
        )
        for _ in range(rounds_per_task)
    )
    for index, selected, resolved in children:
        sandbox = _child_sandbox(resolved)
        start_sh = packages[selected.task.task_id] if packages is not None else None
        job = await submit_task_job(
            session,
            selected.ran,
            meter=services.meter,
            agents=[TEAM_HARNESS] if start_sh is not None else launch.agents,
            targets=(
                [
                    ModelTarget(target.harness, target.provider_model_id)
                    for target in launch.targets
                ]
                if launch.targets
                else None
            ),
            model_gateway=services.model_gateway,
            platform_gateway=(
                services.gateway_route_lifecycle
                if launch.gateway == "litellm"
                else None
            ),
            gateway_lifecycle=gateway_when_reachable(
                services.gateway_route_lifecycle,
                services.settings.meter,
                sandbox.environment,
            ),
            harness_registry=harness_registry,
            catalogs=catalogs,
            credential_id=launch.credential_id,
            judge_credential_id=launch.judge_credential_id,
            credential_preflight=credential_preflight,
            model_admission=model_admission,
            env=launch.env.as_mapping(),
            models=launch.models,
            model_effort=launch.model_effort,
            keeps_default_effort=launch.keeps_default_effort,
            agent_options=launch.agent_options,
            model_catalogs=settings.credential_model_catalogs,
            n_attempts=launch.n_attempts if start_sh is None else 1,
            submitted_by=principal.user_id,
            organization_id=organization_id,
            # Its group read the balance once for every child.
            balance_checked=True,
            # Its group batches fork-lineage admission once for every child.
            raw_judge_admitted=partial(_raw_judge_admitted, index),
            may_spend_owner_keys=may_spend_owner_keys(principal, services.settings),
            estimated_usd=launch.estimated_usd,
            estimated_tokens_per_trial=settings.job_estimated_tokens_per_trial,
            blended_usd_per_million_tokens=(
                settings.job_blended_usd_per_million_tokens
            ),
            environment=sandbox.environment,
            environment_kwargs=sandbox.environment_kwargs,
            run_group_id=prepared.group_id,
            cheaperinference_byok_enabled=(
                services.settings.cheaperinference_byok_enabled
            ),
            image_publish_workflow_id=sandbox.image_publish_workflow_id,
            sandbox_preflight_pending=sandbox.preflight_pending,
            harness_versions=frozen_versions,
            task_continuation=continuations[selected.ran.archive_digest],
            compaction=launch.compaction,
            skill_overlay=skill_overlay,
            flush=False,
            start_sh=start_sh,
        )
        jobs.append(job)
    # One flush writes every child's rows, a statement per table rather than per task.
    # Review finding shown invalid: this flush needs no rollback of its own. A job with
    # a prepared route flushed in `submit_task_job`, and a failure here reaches
    # `_release` or the request's rollback.
    await session.flush()
    group = await finalize_run_group(
        session,
        principal,
        body,
        prepared,
        jobs,
        comparison_id=comparison_id,
        campaign_id=campaign_id,
        organization_id=organization_id,
    )
    return group, jobs


@router.post(
    "",
    response_model=RunGroupRead,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Submit one immutable benchmark run group",
)
async def create_run_group(
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    settings: ApiConfig,
    catalogs: ModelCatalogs,
    harness_registry: HarnessRegistry,
    body: RunGroupSubmitRequest,
    image_publisher: ImagePublisher,
    image_liveness: ImageLivenessDep,
) -> RunGroupRead:
    """Create one group and one Harbor child job per selected task."""
    with http_refusals():
        if body.run.team_lineup is not None or body.run.start_sh is not None:
            # An unready lane refuses here, before a task is read: a refresh may fetch a
            # release feed and commit.
            await can_price_run_groups(session, principal, [body])
        body = await group_as_its_tasks_run(session, principal, services.storage, body)
    await refresh_missing_picks(
        session,
        [selected_launch_picks(body.run)],
        enabled=services.settings.harness_versions_enabled,
    )
    with http_refusals():
        admission = await ModelAdmission().prime(
            session,
            catalogs,
            services=services,
            user_id=principal.user_id,
            runs=[body.run],
            before_own_key_read=partial(
                can_price_run_groups, session, principal, [body]
            ),
        )
        return await submit_group(
            principal,
            session,
            services,
            settings,
            catalogs,
            harness_registry,
            body,
            image_publisher,
            image_liveness,
            model_admission=admission,
        )


async def submit_group(
    principal: Principal,
    session: AsyncSession,
    services: Services,
    settings: ApiSettings,
    catalogs: ModelCatalogService,
    harness_registry: HarnessRegistryView,
    body: RunGroupSubmitRequest,
    image_publisher: ImagePublishStarter | None,
    image_liveness: ImageLiveness | None,
    rerun_of: UUID | None = None,
    campaign_id: UUID | None = None,
    *,
    model_admission: ModelAdmission,
    organization_id: UUID | None = None,
) -> RunGroupRead:
    """Prepare, check and fan out one group, or replay the one its key already made;
    *rerun_of* marks it as Run again's rerun, *campaign_id* as that campaign's join."""
    prepared = await prepare_run_group(
        session, principal, body, campaign_id=campaign_id
    )
    if prepared.replayed:
        return await read_run_group(session, prepared.group_id, principal)
    require_team_lane(body.run)
    await require_package_selection(session, principal, body.run, prepared.tasks)
    # Filed under the organization read, so a switch mid-request cannot move the bill.
    organization_id = await admit_launch(
        session, user_id=principal.user_id, organization_id=organization_id
    )
    from ge_api.services.skill_refinement import benchmark_skill_default

    body = await benchmark_skill_default(session, principal, body)
    # One launch freezes one release per harness, so every child runs the same.
    frozen_versions = await freeze_launch_versions(
        session,
        targets=target_harnesses(body.run),
        agents=body.run.agents,
        requested=body.run.harness_versions,
        enabled=services.settings.harness_versions_enabled,
        refusal=RunGroupRefused,
    )
    await _check_launch(session, principal, services, body.run)
    prepared = await with_task_drafts(
        session, services.storage, principal, body.run, prepared
    )
    await _preflight_lane(session, services, body.run)
    credential_preflight = CredentialPreflight(
        session,
        services.secrets,
        user_id=principal.user_id,
        enabled=services.settings.secrets.live_probe,
    )
    continuations = await _cover_longest_run(
        services, credential_preflight, [(body.run, prepared)]
    )
    if body.run.start_sh is None:
        _require_group_launch_judge(body.run, prepared, continuations)
    await credential_preflight(
        [
            body.run.credential_id,
            body.run.judge_credential_id,
            *body.run.seat_credential_ids,
            *sorted(body.run.package_credential_ids),
        ]
    )
    resolved = await _resolve_sandboxes(
        session=session,
        principal=principal,
        services=services,
        image_publisher=image_publisher,
        image_liveness=image_liveness,
        run=body.run,
        prepared=prepared,
    )
    packages = None
    if body.run.start_sh is not None:
        packages, resolved = await _resolve_package_group(
            TeamLaunch(
                session,
                principal,
                services,
                settings,
                catalogs,
                harness_registry,
                model_admission,
                frozen_versions,
            ),
            body.run,
            prepared,
            resolved,
        )
    group, jobs = await _fan_out_group(
        session=session,
        principal=principal,
        services=services,
        settings=settings,
        catalogs=catalogs,
        harness_registry=harness_registry,
        body=body,
        prepared=prepared,
        frozen_versions=frozen_versions,
        comparison_id=None,
        resolved_sandboxes=resolved,
        credential_preflight=credential_preflight,
        continuations=continuations,
        model_admission=model_admission,
        campaign_id=campaign_id,
        organization_id=organization_id,
        packages=packages,
    )
    if rerun_of is not None:
        group.launch_request = launch_record(body.selection.mode, body.run, rerun_of)
    await enforce_ceiling(
        services.meter,
        user_id=principal.user_id,
        estimated_usd=total_estimated_usd(job.estimated_usd for job in jobs),
    )
    await publish_admitted_images(
        entry.plan
        for entry in resolved
        if isinstance(entry, ImagePublishPending) and entry.plan
    )
    read = await read_run_group(session, group.group_id, principal)
    await store_run_group(session, group, read)
    await store_group_keys(session, [group.group_id], created=True)
    return read


def _comparison_siblings(
    body: RunGroupComparisonSubmitRequest,
) -> list[RunGroupSubmitRequest]:
    """One single-group request per compared version; the caps are the total."""
    count = len(body.runs)
    for field in ("max_concurrency",):
        # The total is the comparison's, so every version must state the same one.
        if len({getattr(run, field) for run in body.runs}) > 1:
            raise RunGroupRefused(f"compared versions must share one {field} total")
    siblings = []
    for index, run in enumerate(body.runs):
        split = {}
        for field in ("max_concurrency",):
            if (value := getattr(run, field)) is None:
                continue
            # Every version runs at least one at a time, so a smaller total cannot hold.
            if value < count:
                raise RunGroupRefused(
                    f"a {field} of {value} cannot be shared across {count} "
                    "compared versions; raise it or compare fewer versions"
                )
            split[field] = value // count
        siblings.append(
            RunGroupSubmitRequest(
                dataset_id=body.dataset_id,
                custom_benchmark_id=body.custom_benchmark_id,
                selection=body.selection,
                idempotency_key=f"{body.idempotency_key}:{index}",
                run=run.model_copy(update=split),
            )
        )
    return siblings


@router.post(
    "/comparisons",
    response_model=RunGroupComparisonRead,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Submit sibling run groups that compare harness versions, all or none",
)
async def create_run_group_comparison(
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    settings: ApiConfig,
    catalogs: ModelCatalogs,
    harness_registry: HarnessRegistry,
    body: RunGroupComparisonSubmitRequest,
    image_publisher: ImagePublisher,
    image_liveness: ImageLivenessDep,
) -> RunGroupComparisonRead:
    """Create every compared version in this request's one transaction, or none.
    Every check that can refuse runs for every version before anything leaves it."""
    await refresh_missing_picks(
        session,
        [selected_launch_picks(run) for run in body.runs],
        enabled=services.settings.harness_versions_enabled,
    )

    async def authorize_prices() -> bool:
        """Preview the comparison's shared source and its owned launch keys."""
        return await can_price_run_groups(
            session,
            principal,
            _comparison_siblings(body),
        )

    with http_refusals():
        admission = await ModelAdmission().prime(
            session,
            catalogs,
            services=services,
            user_id=principal.user_id,
            runs=body.runs,
            before_own_key_read=authorize_prices,
        )
    proposal = None
    if body.qa_proposal_id:
        from ge_api.services.task_qa_proposals import (
            experiment_origin,
            validate_experiment,
        )

        proposal = await validate_experiment(
            session, principal, body.qa_proposal_id, body
        )
        body = body.model_copy(
            update={"origin": await experiment_origin(session, proposal)}
        )
    with http_refusals():
        result = await submit_comparison(
            principal,
            session,
            services,
            settings,
            catalogs,
            harness_registry,
            body,
            image_publisher,
            image_liveness,
            model_admission=admission,
        )
    if proposal is not None:
        from ge_api.services.task_qa_proposals import record_experiment_result

        await record_experiment_result(session, proposal, result)
    return result


async def submit_comparison(
    principal: Principal,
    session: AsyncSession,
    services: Services,
    settings: ApiSettings,
    catalogs: ModelCatalogService,
    harness_registry: HarnessRegistryView,
    body: RunGroupComparisonSubmitRequest,
    image_publisher: ImagePublishStarter | None,
    image_liveness: ImageLiveness | None,
    rerun_of: UUID | None = None,
    *,
    model_admission: ModelAdmission,
    organization_id: UUID | None = None,
) -> RunGroupComparisonRead:
    """Prepare, check and fan out every sibling of one comparison, or replay them;
    *rerun_of* marks them as Run again's rerun of that comparison."""
    siblings = _comparison_siblings(body)
    prepared = [
        await prepare_run_group(session, principal, sibling) for sibling in siblings
    ]
    if all(entry.replayed for entry in prepared):
        replayed = await read_run_groups(
            session, [entry.group_id for entry in prepared], principal
        )
        linked = {group.comparison_id for group in replayed}
        replayed_id = linked.pop() if len(linked) == 1 else None
        # A replay naming fewer versions than were created is a different intent.
        if replayed_id is None or await comparison_group_count(
            session, replayed_id
        ) != len(prepared):
            raise RunGroupRefused("idempotency key belongs to another run intent")
        return RunGroupComparisonRead(comparison_id=replayed_id, groups=replayed)
    if any(entry.replayed for entry in prepared):
        raise RunGroupRefused("idempotency key belongs to another run intent")
    # Filed under the organization read, so a switch mid-request cannot move the bill.
    organization_id = await admit_launch(
        session, user_id=principal.user_id, organization_id=organization_id
    )
    from ge_api.services.skill_refinement import benchmark_skill_default

    siblings = [
        await benchmark_skill_default(session, principal, sibling)
        for sibling in siblings
    ]
    # Siblings share the sandbox selection.
    if len({sibling.run.sandbox.model_dump_json() for sibling in siblings}) != 1:
        raise RunGroupRefused("compared versions must run on one lane and sandbox")
    enabled = services.settings.harness_versions_enabled
    # "Newest" resolves once, so a sync mid-request cannot split the siblings.
    # Both launch forms, since a version may name targets and another agents.
    every_harness = [
        harness
        for sibling in siblings
        for harness in (
            [target.harness for target in sibling.run.targets or ()]
            + list(sibling.run.agents)
        )
    ]
    newest = await freeze_launch_versions(
        session,
        targets=list(dict.fromkeys(every_harness)),
        agents=[],
        requested={},
        enabled=enabled,
        refusal=RunGroupRefused,
    )
    frozen: list[dict[str, str]] = []
    tested: list[tuple[dict[str, str], str | None, list[tuple[str, str]]]] = []
    identities: set[str] = set()
    for index, sibling in enumerate(siblings, start=1):
        harnesses = [target.harness for target in sibling.run.targets or ()]
        harnesses = harnesses or sibling.run.agents
        requested = {
            harness: newest[harness] for harness in harnesses if harness in newest
        } | dict(sibling.run.harness_versions)
        with http_refusals(comparison_run=index):
            versions = await freeze_launch_versions(
                session,
                targets=harnesses,
                agents=[],
                requested=requested if enabled else sibling.run.harness_versions,
                enabled=enabled,
                refusal=RunGroupRefused,
            )
            overlay = await _check_launch(session, principal, services, sibling.run)
            prepared[index - 1] = await with_task_drafts(
                session,
                services.storage,
                principal,
                sibling.run,
                prepared[index - 1],
            )
        identity = json.dumps(
            [
                sibling.run.model_dump(mode="json", exclude={"harness_versions"}),
                versions,
            ],
            sort_keys=True,
        )
        if identity in identities:
            raise RunGroupRefused(
                f"compared version {index} is identical to an earlier one"
            )
        identities.add(identity)
        # A prompt A/B keeps the releases and changes the skills it injects, which a
        # launch names by digest, or the task revisions it runs.
        under_test = (
            versions,
            overlay["manifest_digest"] if overlay else None,
            sorted(
                (str(row.task.task_id), row.draft.digest)
                for row in prepared[index - 1].tasks
                if row.draft is not None
            ),
        )
        if under_test in tested:
            raise RunGroupRefused(
                f"compared version {index} runs the same harness releases "
                "and skills as an earlier one"
            )
        tested.append(under_test)
        frozen.append(versions)
    await _preflight_lane(session, services, siblings[0].run)
    # One preflight for the request: a credential shared by versions is probed once.
    credential_preflight = CredentialPreflight(
        session,
        services.secrets,
        user_id=principal.user_id,
        enabled=services.settings.secrets.live_probe,
    )
    continuations = await _cover_longest_run(
        services,
        credential_preflight,
        [
            (sibling.run, entry)
            for sibling, entry in zip(siblings, prepared, strict=True)
        ],
    )
    for index, (sibling, entry) in enumerate(
        zip(siblings, prepared, strict=True), start=1
    ):
        with http_refusals(comparison_run=index):
            _require_group_launch_judge(sibling.run, entry, continuations)
    await credential_preflight(
        [
            credential_id
            for sibling in siblings
            for credential_id in (
                sibling.run.credential_id,
                sibling.run.judge_credential_id,
            )
        ]
    )
    # The gateway only adds reach refusals, so any version's route must count.
    resolve_run = siblings[0].run.model_copy(
        update={
            "gateway": next((s.run.gateway for s in siblings if s.run.gateway), None)
        }
    )
    # Every arm is checked before any resolves: arms sharing one resolution would
    # otherwise skip the check for all but the first.
    for entry in prepared:
        for row in entry.tasks:
            require_stored_archive(row.ran)
    # Arms differing in drafts run different subjects, so each set is admitted on
    # its own; arms with the same subjects share one resolution.
    by_subjects: dict[tuple[tuple[str, str], ...], list[ResolvedSandbox]] = {}
    resolved_arms: list[list[ResolvedSandbox]] = []
    for entry in prepared:
        subjects = tuple(
            sorted(
                (str(row.task.task_id), str(row.draft.draft_revision_id))
                for row in entry.tasks
                if row.draft is not None
            )
        )
        if subjects not in by_subjects:
            by_subjects[subjects] = await _resolve_sandboxes(
                session=session,
                principal=principal,
                services=services,
                image_publisher=image_publisher,
                image_liveness=image_liveness,
                run=resolve_run,
                prepared=entry,
            )
        resolved_arms.append(by_subjects[subjects])
    comparison_id = uuid4()
    created: list[RunGroup] = []
    jobs: list[JobSubmission] = []
    for index, (sibling, entry, versions, resolved) in enumerate(
        zip(siblings, prepared, frozen, resolved_arms, strict=True), start=1
    ):
        with http_refusals(comparison_run=index):
            group, children = await _fan_out_group(
                session=session,
                principal=principal,
                services=services,
                settings=settings,
                catalogs=catalogs,
                harness_registry=harness_registry,
                body=sibling,
                prepared=entry,
                frozen_versions=versions,
                comparison_id=comparison_id,
                resolved_sandboxes=resolved,
                credential_preflight=credential_preflight,
                continuations=continuations,
                model_admission=model_admission,
                organization_id=organization_id,
            )
        # Run again replays the comparison from its totals, not each sibling's share.
        group.launch_request = launch_record(
            body.selection.mode,
            body.runs[index - 1].model_copy(
                update={"skill_overlay_id": sibling.run.skill_overlay_id}
            ),
            rerun_of,
        )
        created.append(group)
        jobs.extend(children)
    await enforce_ceiling(
        services.meter,
        user_id=principal.user_id,
        estimated_usd=total_estimated_usd(job.estimated_usd for job in jobs),
    )
    await publish_admitted_images(
        sandbox.plan
        for sandbox in chain.from_iterable(by_subjects.values())
        if isinstance(sandbox, ImagePublishPending) and sandbox.plan
    )
    await record_origin(
        session, principal, comparison_id, created[0], body.origin, rerun_of
    )
    reads = await read_run_groups(
        session, [group.group_id for group in created], principal
    )
    for group, read in zip(created, reads, strict=True):
        await store_run_group(session, group, read)
    await store_group_keys(session, [group.group_id for group in created], created=True)
    return RunGroupComparisonRead(comparison_id=comparison_id, groups=reads)


@router.get(
    "/{group_id}",
    response_model=RunGroupRead,
    summary="Read one immutable benchmark run group",
)
async def get_run_group(
    principal: CurrentUser, session: DbSession, group_id: UUID
) -> RunGroupRead:
    """Read group evidence and the exact workbenches this viewer may open."""
    try:
        read = await read_stored_run_group(session, group_id, principal)
        children = read.children if read.trial_data_visible else ()
        aggregates = read.harbor_aggregates if read.trial_data_visible else ()
        targets = await workbench_targets(
            session,
            principal,
            {row.task_id for row in (*children, *aggregates)},
            {row.current_job_id for row in children if row.current_job_id is not None},
        )
        return read.model_copy(update={"workbench_targets": targets})
    except RunGroupNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc


@router.get(
    "/{group_id}/verdicts",
    response_model=list[ComparisonVerdictRead],
    summary="Read the measured verdicts of the comparison a run group sits in",
)
async def get_run_group_verdicts(
    principal: CurrentUser, session: DbSession, group_id: UUID
) -> list[ComparisonVerdictRead]:
    """Each sibling against the first group; none until every job is done."""
    try:
        return await group_verdicts(session, principal, group_id)
    except RunGroupNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc


@router.get(
    "/{group_id}/cohort",
    response_model=RunGroupCohortRead | RunGroupCohortIneligibleRead,
    summary="Read graded comparable run-group membership",
)
async def get_run_group_cohort(
    principal: CurrentUser,
    session: DbSession,
    settings: ApiConfig,
    group_id: UUID,
    limit: Annotated[int, Query(ge=1)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    include_ineligible: bool = False,
) -> RunGroupCohortRead | RunGroupCohortIneligibleRead:
    """Read a cohort or, when requested, its ineligibility reason."""
    limit = min(limit, settings.max_page_size)
    try:
        return await read_run_group_cohort(
            session, group_id, principal, limit=limit, offset=offset
        )
    except RunGroupNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except RunGroupCohortIneligible as exc:
        if include_ineligible:
            return RunGroupCohortIneligibleRead(ineligible_reason=str(exc))
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc


@router.get(
    "/{group_id}/lineage",
    response_model=RunGroupLineagePage,
    summary="List retained execution lineage for one run group",
)
async def list_run_group_lineage(
    principal: CurrentUser,
    session: DbSession,
    settings: ApiConfig,
    group_id: UUID,
    limit: Annotated[int, Query(ge=1)] = 50,
    cursor: Annotated[str | None, Query(max_length=64)] = None,
) -> RunGroupLineagePage:
    limit = min(limit, settings.max_page_size)
    try:
        executions, total, next_cursor = await list_run_group_attempt_execution_history(
            session,
            group_id,
            principal,
            limit=limit,
            cursor=_decode_lineage_cursor(cursor),
        )
        items = [
            RunGroupAttemptExecutionRead.model_validate(row, from_attributes=True)
            for row in executions
        ]
        return RunGroupLineagePage(
            items=items,
            workbench_targets=await workbench_targets(
                session,
                principal,
                {row.task_id for row in items},
                {row.job_id for row in items},
            ),
            total=total,
            limit=limit,
            next_cursor=_encode_lineage_cursor(next_cursor),
        )
    except RunGroupNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc


@router.get(
    "/{group_id}/retry-state",
    response_model=RunGroupOperatorRetryStateRead,
    summary="Read compact operator retry eligibility for one run group",
)
async def read_run_group_retry_state_route(
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    group_id: UUID,
) -> RunGroupOperatorRetryStateRead:
    try:
        state = await read_run_group_operator_retry_state(
            session, group_id, principal, services.storage
        )
        return RunGroupOperatorRetryStateRead.model_validate(
            state, from_attributes=True
        )
    except RunGroupNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc


def _group_regrade(
    session: AsyncSession,
    services: Services,
    settings: ApiSettings,
    image_publisher: ImagePublishStarter | None,
    image_liveness: ImageLiveness | None,
    *,
    spends_owner_keys: bool,
) -> GradingRegrade:
    """Give Regrade and Add a judge the same version admission and spending rules."""
    return GradingRegrade(
        meter=services.meter,
        storage=services.storage,
        estimated_tokens_per_trial=settings.job_estimated_tokens_per_trial,
        blended_usd_per_million_tokens=settings.job_blended_usd_per_million_tokens,
        may_spend_owner_keys=spends_owner_keys,
        lane_refusal=services.settings.runner.lane_refusal,
        admit_version=version_admission(
            session,
            settings=services.settings,
            storage=services.storage,
            image_publisher=image_publisher,
            image_liveness=image_liveness,
        ),
    )


@router.post(
    "/{group_id}/retry",
    response_model=RunGroupOperatorRetryRead,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Retry selected failed slots under operator authority",
)
async def retry_run_group_route(
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    settings: ApiConfig,
    group_id: UUID,
    body: RunGroupOperatorRetryRequest,
    image_publisher: ImagePublisher,
    image_liveness: ImageLivenessDep,
    catalogs: ModelCatalogs,
) -> RunGroupOperatorRetryRead:
    """Retry the group's failed slots, or with `regrade` grade their kept runs again: on
    a custom benchmark's newest member the owner may run, else on the slot's version."""
    spends_owner_keys = may_spend_owner_keys(principal, services.settings)
    lane_refusal = services.settings.runner.lane_refusal
    regrade = (
        _group_regrade(
            session,
            services,
            settings,
            image_publisher,
            image_liveness,
            spends_owner_keys=spends_owner_keys,
        )
        if body.action == "regrade"
        else None
    )
    try:
        result = await retry_run_group_failures(
            session,
            group_id,
            principal,
            meter=services.meter,
            idempotency_key=body.idempotency_key,
            reason_codes=(
                tuple(SystemErrorKind(reason) for reason in body.reason_codes)
                if body.reason_codes is not None
                else None
            ),
            max_replacements=body.max_replacements,
            now=datetime.now(UTC),
            gateway_route_lifecycle=services.gateway_route_lifecycle,
            may_spend_owner_keys=spends_owner_keys,
            lane_refusal=lane_refusal,
            regrade=regrade,
            catalogs=catalogs,
        )
        return RunGroupOperatorRetryRead(
            group_id=result.group_id,
            affected_count=result.affected_count,
            created_count=result.created_count,
            skipped_count=result.skipped_count,
            replayed=result.replayed,
            replacement_job_ids=list(result.replacement_job_ids),
            skipped_reasons=dict(result.skipped_reasons),
            skipped_details=dict(result.skipped_details),
        )
    except RunGroupNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except RunGroupRefused as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    except SpendRefused as exc:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED, detail=str(exc)
        ) from exc


@router.post(
    "/{group_id}/additional-gradings",
    response_model=RunGroupAdditionalGradingRead,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Grade the group's scored trials again with another judge, never counted",
)
async def add_judge_to_run_group_route(
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    settings: ApiConfig,
    group_id: UUID,
    body: RunGroupAdditionalGradingRequest,
    image_publisher: ImagePublisher,
    image_liveness: ImageLivenessDep,
) -> RunGroupAdditionalGradingRead:
    """Queue one more grading of every scored trial in the group, or on a dry run count
    them; each is the task page's regrade, never rerunning the agent."""
    regrade = _group_regrade(
        session,
        services,
        settings,
        image_publisher,
        image_liveness,
        spends_owner_keys=may_spend_owner_keys(principal, services.settings),
    )
    try:
        result = await add_judge_to_run_group(
            session,
            group_id,
            principal,
            idempotency_key=body.idempotency_key,
            env=body.env,
            judge_credential_id=body.judge_credential_id,
            dry_run=body.dry_run,
            regrade=regrade,
            gateway_route_lifecycle=services.gateway_route_lifecycle,
        )
    except RunGroupNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except RunGroupRefused as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    except SpendRefused as exc:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED, detail=str(exc)
        ) from exc
    return RunGroupAdditionalGradingRead(
        group_id=result.group_id,
        dry_run=result.dry_run,
        replayed=result.replayed,
        to_grade_count=result.to_grade_count,
        queued_count=result.queued_count,
        skipped_count=result.skipped_count,
        refused_count=result.refused_count,
        job_ids=list(result.job_ids),
        skipped_reasons=dict(result.skipped_reasons),
        refused_reasons=dict(result.refused_reasons),
        estimated_usd=result.estimated_usd,
    )


@router.post(
    "/{group_id}/recover-results",
    response_model=RunGroupResultRecoveryRead,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Read finished results again for runs whose result processing failed",
)
async def recover_run_group_results_route(
    principal: CurrentUser, session: DbSession, group_id: UUID
) -> RunGroupResultRecoveryRead:
    try:
        result = await recover_run_group_results(session, group_id, principal)
    except RunGroupNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    return RunGroupResultRecoveryRead(
        group_id=result.group_id, recovered_job_ids=list(result.recovered_job_ids)
    )


@router.post(
    "/{group_id}/cancel",
    response_model=RunGroupRead,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Cancel every nonterminal child in a benchmark run group",
)
async def cancel_run_group_route(
    principal: CurrentUser, session: DbSession, group_id: UUID
) -> RunGroupRead:
    try:
        await cancel_run_group(session, group_id, principal)
        return await store_answer(session, group_id, principal)
    except RunGroupNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc


@router.post(
    "/{group_id}/pause",
    response_model=RunGroupRead,
    summary="Pause a run group: queued trials wait, launched trials finish and grade",
)
async def pause_run_group_route(
    principal: CurrentUser, session: DbSession, group_id: UUID
) -> RunGroupRead:
    """Hold the group's queued trials and retries until it is resumed."""
    try:
        await pause_run_group(session, group_id, principal)
        return await store_answer(session, group_id, principal)
    except RunGroupNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except RunGroupRefused as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc


@router.post(
    "/{group_id}/resume",
    response_model=RunGroupRead,
    summary="Resume a paused run group: its queued trials launch again",
)
async def resume_run_group_route(
    principal: CurrentUser, session: DbSession, group_id: UUID
) -> RunGroupRead:
    """Release the group's queued trials to admission."""
    try:
        await resume_run_group(session, group_id, principal)
        return await store_answer(session, group_id, principal)
    except RunGroupNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc


@router.post("/{group_id}/operator-cancel", status_code=status.HTTP_202_ACCEPTED)
async def operator_cancel_run_group_route(
    principal: Admin, session: DbSession, group_id: UUID
) -> dict[str, bool]:
    """Cancel a group's current work without exposing its children or evidence."""
    try:
        await operator_cancel_run_group(session, group_id, principal)
    except RunGroupNotFound as exc:
        raise HTTPException(status_code=404, detail="no run group") from exc
    return {"accepted": True}
