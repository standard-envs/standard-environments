"""Job submission and status -- the lab's half of SPEC 8.7 item 1.

`POST /jobs` is the front door: hand us a task and some agents, and a durable
row exists before the response is written. `GET /jobs/{job_id}` is the other
half of the same promise -- a job you can still ask about after the process that
accepted it has been redeployed.

**Why 202 and not 200.** The run is containers and takes as long as the task
takes. Blocking the connection on it would tie a lab's 5,000-trial job to a
socket, which is the exact failure the durable queue exists to prevent.

**Two status codes carry all the refusals.** 402 when the ceiling says no, which
is the one a client can act on by topping up; 409 when the task cannot be run at
all -- no bundle in the store -- which no amount of money fixes. Neither is a
400: the request was well-formed both times.

`ingest` on the operator CLI reads a finished job directory someone else ran.
This is the opposite direction, and the two are deliberately not the same verb.
"""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Awaitable, Callable
from typing import Any, cast
from uuid import UUID

import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Response, status
from pydantic import ValidationError

from ge_api.async_tasks import await_without_cancelling
from ge_api.db.tables import (
    DraftRevision,
    DraftRevisionRun,
    JobGatewayRoute,
    JobProviderPhase,
    JobSubmission,
    Task,
    TaskDraft,
    Trial,
)
from ge_api.deps import (
    Admin,
    ApiConfig,
    ArtifactStorage,
    CoreServices,
    CurrentUser,
    DbSession,
    HarnessRegistry,
    ImageLivenessDep,
    ImagePublisher,
    LaneOutputs,
    LiveRelays,
    ModelCatalogs,
)
from ge_api.schemas import (
    AgentRetryRequest,
    JobEnvSelectors,
    JobSubmissionRead,
    JobSubmitRequest,
)
from ge_api.services.continuation import read_task_continuation
from ge_api.services.credentials import (
    CredentialForbidden,
    CredentialNotFound,
    CredentialPreflight,
    CredentialSelectionAmbiguous,
    CredentialUnusable,
)
from ge_api.services.harness_releases import (
    freeze_launch_versions,
    refresh_missing_picks,
    selected_launch_picks,
    target_harnesses,
)
from ge_api.services.job_logs import (
    JobLogRead,
    build_run_scrubber_for_job,
    credential_scrubber,
    read_job_logs,
)
from ge_api.services.jobs import (
    ZERO_COST_NATIVE_AGENTS,
    ActiveJobInvariantError,
    DraftRunSubject,
    JobSubmissionRefused,
    ModelAdmission,
    active_draft_job,
    active_task_job,
    request_job_cancellation,
    require_stored_archive,
    retry_agent_job,
    submit_task_job,
)
from ge_api.services.owner_key_spend import may_spend_owner_keys
from ge_api.services.owner_trust import start_sh_refusal_for_subject
from ge_api.services.run_group_lanes import remote_lane_reasons, team_lane_refusal
from ge_api.services.run_group_visibility import bound_ids, bound_rows, viewer_rows
from ge_api.services.run_groups import RunGroupRefused
from ge_api.services.run_outputs import (
    JobOutputReference,
    LiveRelayStore,
    job_output_reference,
    live_trial_refs,
)
from ge_api.services.runs import viewer_owns
from ge_api.services.sandbox import (
    ImagePublishPending,
    defer_publish,
    gateway_when_reachable,
    resolve_sandbox,
)
from ge_api.services.sandbox_stage import sandbox_stage
from ge_api.services.skill_overlays import (
    SkillOverlayNotFound,
    launch_overlay_record,
)
from ge_api.services.task_access import QueryViewer, runnable_to, visible_to
from ge_api.services.task_launcher import asks_for_its_team, job_as_its_task_runs
from ge_api.services.team_submission import (
    ChildSandbox,
    TeamLaunch,
    resolve_start_sh_launch,
    submit_team_job,
)
from ge_api.services.visibility import job_detail_granted_to
from ge_cli_core.models.job_env import (
    refused_job_env_selector_names,
    safe_job_env_selectors,
)
from ge_cli_core.scrubber import Scrubber
from ge_core.lanes import VM_LANES
from ge_core.models.load_settings import published_load_settings
from ge_core.ports.identity import Principal
from ge_core.ports.meter import SpendRefused
from ge_core.ports.model_gateway import ModelTarget
from ge_core.ports.runner import RunStatus

router = APIRouter(prefix="/jobs", tags=["jobs"])


def _job_granted(viewer: QueryViewer, board: bool) -> sa.Select[Any]:
    """Whether a grant beyond ownership opens the one bound job to the viewer."""
    granted = job_detail_granted_to(viewer, bound_rows("job_ids"), board=board)
    return sa.select(granted).where(
        JobSubmission.job_id == sa.any_(bound_ids("job_ids"))
    )


async def _readable_job(
    session: DbSession, principal: Principal, job_id: UUID, *, board: bool = False
) -> JobSubmission:
    """Resolve a job readable by ownership, a privacy-safe benchmark grant or team;
    *board* also admits a campaign's job, which never reaches its logs."""
    job = await session.get(JobSubmission, job_id)
    if job is None or not (
        viewer_owns(job, principal)
        or any(
            granted
            for (granted,) in await viewer_rows(
                session, principal, _job_granted, board, job_ids=[job_id]
            )
        )
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"no job {job_id}"
        )
    return job


async def _read(
    session: DbSession,
    job: JobSubmission,
    principal: Principal,
    *,
    live_relay_store: LiveRelayStore | None = None,
    stored_output: Callable[[], Awaitable[JobOutputReference | None]] | None = None,
) -> JobSubmissionRead:
    """Project job evidence with the run list's owner-only operational fields."""
    owns = viewer_owns(job, principal)
    raw_env = {row.name: row.value for row in job.env} if owns else {}
    selector_env = safe_job_env_selectors(raw_env)
    refused_env_names = sorted(refused_job_env_selector_names(raw_env))
    trial_ids = list(
        await session.scalars(
            sa.select(Trial.trial_id)
            .where(Trial.job_id == job.job_id)
            .order_by(Trial.started_at.asc().nulls_last(), Trial.trial_id.asc())
        )
    )
    # 445: the page prefers an ingested trial, so the bucket is asked only before one.
    live_trial_ids = await live_trial_refs(
        job,
        None if trial_ids else live_relay_store,
        None if trial_ids else stored_output,
    )
    replacement = (
        await session.execute(
            sa.select(JobSubmission.job_id, JobSubmission.status).where(
                JobSubmission.retry_of_job_id == job.job_id
            )
        )
    ).one_or_none()
    draft_revision_id = await session.scalar(
        sa.select(DraftRevisionRun.revision_id).where(
            DraftRevisionRun.job_id == job.job_id
        )
    )
    gateway_route = await session.get(JobGatewayRoute, job.job_id)
    return JobSubmissionRead(
        job_id=job.job_id,
        task_id=job.task_id,
        draft_revision_id=draft_revision_id,
        kind=job.kind,
        status=str(job.status),
        stage=sandbox_stage(
            job.environment,
            RunStatus(job.status),
            job.external_ref,
            preflight_pending=job.wait_reason == "sandbox_preflight",
            publish_pending=job.wait_reason == "image_publish",
            runner_pending=job.wait_reason == "runner_image",
        ),
        environment=job.environment,
        cancel_requested_at=job.cancel_requested_at,
        terminal_status=str(job.terminal_status) if job.terminal_status else None,
        terminalization_attempts=job.terminalization_attempts,
        estimated_usd=job.estimated_usd,
        trial_ids=trial_ids,
        live_trial_ids=live_trial_ids,
        submitted_by=job.submitted_by,
        model_quantization=(
            gateway_route.model_quantization if gateway_route else None
        ),
        judge_model_quantization=(
            gateway_route.judge_model_quantization if gateway_route else None
        ),
        model_sampling=gateway_route.model_sampling if gateway_route else None,
        model_load_settings=(
            {
                name: value if isinstance(value, str) else list(value)
                for name, value in gateway_route.model_load_settings.items()
            }
            if gateway_route and owns
            else {
                **published_load_settings(
                    gateway_route.model_load_settings if gateway_route else None
                )
            }
        ),
        model_parallel_slots=(
            gateway_route.model_parallel_slots if gateway_route else None
        ),
        judge_model_sampling=(
            gateway_route.judge_model_sampling if gateway_route else None
        ),
        env=JobEnvSelectors.from_mapping(selector_env),
        refused_env_names=refused_env_names,
        refused_env_count=len(refused_env_names),
        external_ref=job.external_ref if owns else None,
        attempts=job.attempts,
        # RunRead’s explicit visible-row contract includes failure diagnostics.
        # Match that evidence; owner-only env and external references stay withheld.
        last_error=job.last_error,
        failure_stage=job.failure_stage,
        failure_reason=job.failure_reason,
        failure_retryable=job.failure_retryable,
        retry_of_job_id=job.retry_of_job_id,
        retry_of_trial_id=job.retry_of_trial_id,
        replaced_by_job_id=replacement.job_id if replacement else None,
        replaced_by_job_status=str(replacement.status) if replacement else None,
        submitted_at=job.submitted_at,
        started_at=job.started_at,
        finished_at=job.finished_at,
    )


async def _submitted_subject(
    session: DbSession, principal: Principal, body: JobSubmitRequest
) -> Task | DraftRunSubject:
    """Read the runnable task or the caller's pinned draft revision."""
    if body.task_id is not None:
        subject: Task | DraftRunSubject | None = await session.scalar(
            sa.select(Task)
            .where(Task.task_id == body.task_id, runnable_to(principal))
            .execution_options(populate_existing=True)
        )
        if subject is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"no task {body.task_id}",
            )
    else:
        assert body.draft_id is not None and body.expected_revision_id is not None
        draft = await session.scalar(
            sa.select(TaskDraft)
            .where(
                TaskDraft.draft_id == body.draft_id,
                TaskDraft.contributor_id == principal.user_id,
            )
            .execution_options(populate_existing=True)
        )
        if draft is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"no draft {body.draft_id}",
            )
        if draft.current_revision_id != body.expected_revision_id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="draft changed since it was read; reload before running",
            )
        revision = await session.get(DraftRevision, body.expected_revision_id)
        if revision is None or revision.draft_id != draft.draft_id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="draft changed since it was read; reload before running",
            )
        subject = DraftRunSubject(
            task_id=None,
            draft_id=draft.draft_id,
            draft_revision_id=revision.revision_id,
            archive_digest=revision.manifest_digest,
            digest=revision.harbor_digest,
            org=draft.org,
            contributor_id=draft.contributor_id,
            forked_from_digest=draft.forked_from_digest,
            base_task_id=draft.base_task_id,
        )
    return subject


@router.post(
    "",
    response_model=JobSubmissionRead,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Submit a Harbor run against a stored task",
)
async def create_job(
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    settings: ApiConfig,
    catalogs: ModelCatalogs,
    harness_registry: HarnessRegistry,
    body: JobSubmitRequest,
    image_publisher: ImagePublisher,
    image_liveness: ImageLivenessDep,
) -> JobSubmissionRead:
    """Queue a task executable by the caller, or their own pinned draft revision."""
    if body.team_lineup is not None:
        runner = services.settings.runner
        lane = body.sandbox.provider if body.sandbox else runner.environment.value
        if refusal := team_lane_refusal(lane):
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=refusal)
    # Read again below, after the price refresh may commit; a stored version's files
    # never change, so both reads see the same launcher.
    if asks_for_its_team(body) and body.task_id is not None:
        own = await _submitted_subject(session, principal, body)
        try:
            body = await job_as_its_task_runs(
                services.storage, body, own.archive_digest
            )
        except ValidationError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=exc.errors()[0]["msg"],
            ) from exc
    # Review finding shown invalid (2026-12-07): authenticated roster reads can
    # already refresh a pick; launch refresh must finish before any locks or writes.
    await refresh_missing_picks(
        session,
        [selected_launch_picks(body)],
        enabled=services.settings.harness_versions_enabled,
    )

    async def authorize_price() -> bool:
        """Check the subject before looking up a credential-scoped price."""
        await _submitted_subject(session, principal, body)
        return True

    admission = await ModelAdmission().prime(
        session,
        catalogs,
        services=services,
        user_id=principal.user_id,
        runs=[body],
        before_own_key_read=authorize_price,
    )
    subject = await _submitted_subject(session, principal, body)

    try:
        require_stored_archive(subject)
        if body.start_sh is not None and (
            refusal := await start_sh_refusal_for_subject(
                session, subject, principal.user_id
            )
        ):
            raise JobSubmissionRefused(refusal)
        if body.gateway == "litellm" and services.gateway_route_lifecycle is None:
            raise JobSubmissionRefused("LiteLLM gateway is not configured")
        skill_overlay = await launch_overlay_record(
            session, principal, body.skill_overlay_id
        )
        credential_preflight = CredentialPreflight(
            session,
            services.secrets,
            user_id=principal.user_id,
            enabled=services.settings.secrets.live_probe,
        )
        await credential_preflight(
            [
                body.credential_id,
                body.judge_credential_id,
                *(body.seat_credential_ids if body.team_lineup else ()),
            ]
        )
        # Refuse a pick before resolving the sandbox.
        frozen_versions = await freeze_launch_versions(
            session,
            targets=target_harnesses(body),
            agents=body.agents,
            requested=body.harness_versions,
            enabled=services.settings.harness_versions_enabled,
            refusal=JobSubmissionRefused,
        )
        pending: ImagePublishPending | None = None
        try:
            environment, environment_kwargs = await resolve_sandbox(
                body.sandbox,
                settings=services.settings,
                storage=services.storage,
                task=subject,
                session=session,
                image_publisher=defer_publish(image_publisher)
                if principal.is_admin
                else None,
                image_liveness=image_liveness,
                gateway=body.gateway,
                start_sh=body.start_sh is not None,
            )
        except ImagePublishPending as exc:
            # Only a new job that passes its spend checks starts the publish.
            pending = exc
            environment = exc.environment
            environment_kwargs = exc.environment_kwargs
        if refusal := services.settings.runner.lane_refusal(environment):
            raise JobSubmissionRefused(refusal)
        harnesses = [t.harness for t in body.targets or ()] or list(body.agents)
        if (
            environment in VM_LANES
            and body.n_attempts > 1
            and any(h in ZERO_COST_NATIVE_AGENTS for h in harnesses)
        ):
            # Unbounded here (run groups cap rounds at 8): a $0 estimate would leave
            # every extra attempt's trial VM unmetered.
            raise JobSubmissionRefused(
                f"zero-cost agents run with n_attempts=1 on {environment}"
            )
        if reasons := await remote_lane_reasons(environment, services, session):
            raise JobSubmissionRefused("; ".join(reasons))
        try:
            continuation = await read_task_continuation(
                services.storage, subject.archive_digest
            )
        except ValueError as exc:
            raise JobSubmissionRefused(str(exc)) from exc
        team = TeamLaunch(
            session,
            principal,
            services,
            settings,
            catalogs,
            harness_registry,
            admission,
            frozen_versions,
        )
        start_sh = None
        if body.start_sh is not None:
            start_sh, environment_kwargs = await resolve_start_sh_launch(
                team, body, cast(Task, subject), environment_kwargs
            )
        elif body.team_lineup is not None:
            job = await submit_team_job(
                team,
                body,
                cast(Task, subject),
                ChildSandbox(
                    environment,
                    environment_kwargs,
                    pending.workflow_id if pending is not None else None,
                ),
                continuation,
                credential_preflight,
                image_publish_plan=pending.plan if pending else None,
            )
            return await _read(session, job, principal)
        job = await submit_task_job(
            session,
            subject,
            meter=services.meter,
            agents=body.agents,
            targets=(
                [
                    ModelTarget(target.harness, target.provider_model_id)
                    for target in body.targets
                ]
                if body.targets
                else None
            ),
            model_gateway=services.model_gateway,
            platform_gateway=(
                services.gateway_route_lifecycle if body.gateway == "litellm" else None
            ),
            gateway_lifecycle=gateway_when_reachable(
                services.gateway_route_lifecycle,
                services.settings.meter,
                environment,
            ),
            harness_registry=harness_registry,
            catalogs=catalogs,
            credential_id=body.credential_id,
            judge_credential_id=body.judge_credential_id,
            credential_preflight=credential_preflight,
            env=body.env.as_mapping(),
            models=body.models,
            model_effort=body.model_effort,
            agent_options=body.agent_options,
            model_catalogs=settings.credential_model_catalogs,
            n_attempts=body.n_attempts,
            submitted_by=principal.user_id,
            estimated_usd=body.estimated_usd,
            estimated_tokens_per_trial=settings.job_estimated_tokens_per_trial,
            blended_usd_per_million_tokens=(
                settings.job_blended_usd_per_million_tokens
            ),
            cheaperinference_byok_enabled=(
                services.settings.cheaperinference_byok_enabled
            ),
            environment=environment,
            harness_versions=frozen_versions,
            picked_harnesses=frozenset(body.harness_versions),
            environment_kwargs=environment_kwargs,
            image_publish_workflow_id=(
                pending.workflow_id if pending is not None else None
            ),
            image_publish_plan=pending.plan if pending else None,
            may_spend_owner_keys=may_spend_owner_keys(principal, services.settings),
            task_continuation=continuation,
            compaction=body.compaction,
            skill_overlay=skill_overlay,
            model_admission=admission,
            team=body.team,
            start_sh=start_sh,
        )
    except SkillOverlayNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except SpendRefused as exc:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED, detail=str(exc)
        ) from exc
    except (JobSubmissionRefused, RunGroupRefused) as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    except CredentialSelectionAmbiguous as exc:
        # 409, alongside the other "no amount of money fixes this" refusal: the
        # request is well-formed and the caller is authorized, we simply cannot
        # pick between their credentials without guessing whose subscription to
        # bill. The message names the candidates.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    except CredentialUnusable as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    except CredentialForbidden as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="a credential belongs to the user who registered it",
        ) from exc
    except CredentialNotFound as exc:
        # 404 rather than an unhandled 500, and the same code
        # `/settings/credentials/{id}` returns for the same mistake: a stale id
        # in a submit body is a client error, not a server one.
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"no credential {exc}",
        ) from exc

    return await _read(session, job, principal)


@router.get(
    "/active",
    response_model=JobSubmissionRead,
    summary="The caller's active ordinary Harbor run for one task",
    responses={
        204: {"description": "No active job, when empty_if_idle is set"},
        404: {"description": "No active job"},
    },
)
async def get_active_job(
    principal: CurrentUser,
    session: DbSession,
    task_id: UUID | None = None,
    draft_revision_id: UUID | None = None,
    empty_if_idle: bool = False,
) -> JobSubmissionRead | Response:
    """One ordinary job; none is 404, or 204 when empty_if_idle is set."""
    if (task_id is None) == (draft_revision_id is None):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="provide task_id or draft_revision_id, but not both",
        )
    try:
        job = (
            await active_task_job(
                session, submitted_by=principal.user_id, task_id=task_id
            )
            if task_id is not None
            else await active_draft_job(
                session,
                submitted_by=principal.user_id,
                revision_id=cast(UUID, draft_revision_id),
            )
        )
    except ActiveJobInvariantError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    if job is None:
        if empty_if_idle:
            return Response(status_code=status.HTTP_204_NO_CONTENT)
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="no active job for this principal and run subject",
        )
    return await _read(session, job, principal)


@router.get(
    "/{job_id}",
    response_model=JobSubmissionRead,
    summary="A submitted job's current state",
)
async def get_job(
    principal: CurrentUser,
    session: DbSession,
    live_relays: LiveRelays,
    artifact_storage: ArtifactStorage,
    lane_outputs: LaneOutputs,
    job_id: UUID,
    include_navigation_task: bool = False,
) -> JobSubmissionRead:
    """Read job evidence and, on request, the viewer's exact task target."""
    # Review finding shown invalid: a campaign job's `submitted_by` is no new exposure.
    # `run_read` shows it on every public run row by the principal's 2026-08-27 ruling,
    # and a campaign's tasks are public; `contributor_ref` keeps it off the tile only.
    job = await _readable_job(session, principal, job_id, board=True)
    read = await _read(
        session,
        job,
        principal,
        live_relay_store=live_relays,
        stored_output=functools.partial(
            job_output_reference,
            session,
            job,
            default_storage=artifact_storage,
            lane_output_storage=lane_outputs,
        ),
    )
    if not include_navigation_task:
        return read
    task_id = (
        await session.scalar(
            sa.select(Task.task_id).where(
                Task.task_id == job.task_id, visible_to(principal)
            )
        )
        if job.task_id is not None
        else None
    )
    return read.model_copy(update={"navigation_task_id": task_id})


@router.post(
    "/{job_id}/cancel",
    response_model=JobSubmissionRead,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Cancel a queued or running Harbor job",
)
async def cancel_job(
    principal: CurrentUser,
    session: DbSession,
    job_id: UUID,
) -> JobSubmissionRead:
    """Signal cancellation; the worker owns terminal cleanup and acknowledgement."""
    job = await session.scalar(
        sa.select(JobSubmission)
        .where(JobSubmission.job_id == job_id)
        .with_for_update(key_share=True)
    )
    if job is None or not viewer_owns(job, principal):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"no job {job_id}"
        )
    await request_job_cancellation(session, job)
    return await _read(session, job, principal)


@router.post("/{job_id}/operator-cancel", status_code=status.HTTP_202_ACCEPTED)
async def operator_cancel_job(
    principal: Admin, session: DbSession, job_id: UUID
) -> dict[str, bool]:
    """Let an operator stop spend without returning private execution metadata."""
    job = await session.scalar(
        sa.select(JobSubmission)
        .where(JobSubmission.job_id == job_id)
        .with_for_update(key_share=True)
    )
    if job is None:
        raise HTTPException(status_code=404, detail="no job")
    await request_job_cancellation(session, job)
    return {"accepted": True}


@router.post(
    "/{job_id}/retry-agent",
    response_model=JobSubmissionRead,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Retry a failed agent attempt",
)
async def retry_agent(
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    settings: ApiConfig,
    catalogs: ModelCatalogs,
    job_id: UUID,
    body: AgentRetryRequest | None = None,
) -> JobSubmissionRead:
    """Retry an eligible owned job and return its caller-scoped evidence."""
    request = body or AgentRetryRequest()
    # Review (pre-push, b8b4217785: a retry refused with 404, or one that admits no
    # model, still primes) stands, as at `POST /jobs`: it costs one fetch only while
    # the row is expired, and a stored answer ends that for every caller.
    admission = await ModelAdmission().prime(session, catalogs)
    try:
        job = await retry_agent_job(
            session,
            job_id,
            meter=services.meter,
            principal=principal,
            model_gateway=services.model_gateway,
            model_catalogs=settings.credential_model_catalogs,
            catalogs=catalogs,
            estimated_tokens_per_trial=settings.job_estimated_tokens_per_trial,
            credential_id=request.credential_id,
            judge_credential_id=request.judge_credential_id,
            gateway_route_lifecycle=services.gateway_route_lifecycle,
            may_spend_owner_keys=may_spend_owner_keys(principal, services.settings),
            lane_refusal=services.settings.runner.lane_refusal,
            model_admission=admission,
        )
    except SpendRefused as exc:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED, detail=str(exc)
        ) from exc
    except JobSubmissionRefused as exc:
        code = status.HTTP_404_NOT_FOUND if str(exc).startswith("no ") else 409
        raise HTTPException(status_code=code, detail=str(exc)) from exc
    except CredentialForbidden as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="a credential belongs to the user who registered it",
        ) from exc
    except CredentialNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"no credential {exc}"
        ) from exc
    return await _read(session, job, principal)


@router.get(
    "/{job_id}/logs",
    response_model=list[JobLogRead],
    summary="Retained Harbor logs, including failures before trial creation",
)
async def get_job_logs(
    principal: CurrentUser, session: DbSession, services: CoreServices, job_id: UUID
) -> list[JobLogRead]:
    """Read phase logs under the same ownership and privacy rules as job polls."""
    job = await _readable_job(session, principal, job_id)

    async def read() -> list[JobLogRead]:
        """Every phase's log."""
        phases = list(
            await session.scalars(
                sa.select(JobProviderPhase).where(JobProviderPhase.job_id == job_id)
            )
        )
        try:
            scrub_log: Scrubber | None
            if getattr(job, "source_agent_job_id", None) is None:
                scrub_log, _fingerprint = await credential_scrubber(
                    session, services.secrets, job
                )
            else:
                scrub_log = await build_run_scrubber_for_job(
                    session, services.secrets, job
                )
        except Exception:
            logging.getLogger(__name__).warning(
                "Job log credentials unavailable job=%s", job_id
            )
            return [JobLogRead(phase="execution", status="unavailable")]
        if scrub_log is None:
            logging.getLogger(__name__).warning(
                "Job log credentials unavailable job=%s", job_id
            )
            return [JobLogRead(phase="execution", status="unavailable")]
        # A bucket read can take a second; it needs no database connection.
        await session.close()
        return await read_job_logs(
            job,
            phases,
            services.settings,
            services.secrets,
            scrub_log,
            default_storage=services.storage,
        )

    # A read owns a storage client and a thread, so a cancelled request drains it.
    # Review note (2026-12-25): a bound on reads at once was asked for twice. The old
    # one had no recorded incident (Code rules 12, 14) and would refuse a third open
    # live log; what stays unbounded is named in TM-15.
    return await await_without_cancelling(asyncio.create_task(read()))
