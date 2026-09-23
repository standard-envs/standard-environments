"""Submit and read immutable multi-task run groups (Ticket 154)."""

from __future__ import annotations

import asyncio
import base64
import binascii
import logging
import struct
import time
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, status

from ge_api.deps import (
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
    Page,
    RunGroupAttemptExecutionRead,
    RunGroupCohortRead,
    RunGroupLaneRead,
    RunGroupLaneReadinessRead,
    RunGroupLineagePage,
    RunGroupOperatorRetryRead,
    RunGroupOperatorRetryRequest,
    RunGroupOperatorRetryStateRead,
    RunGroupRead,
    RunGroupResultRecoveryRead,
    RunGroupSubmitRequest,
)
from ge_api.services.credentials import (
    CredentialForbidden,
    CredentialNotFound,
    CredentialPreflight,
    CredentialSelectionAmbiguous,
    CredentialUnusable,
)
from ge_api.services.harness_releases import (
    HarnessVersionRefused,
    freeze_harness_versions,
)
from ge_api.services.jobs import JobSubmissionRefused, submit_task_job
from ge_api.services.run_group_lanes import (
    lane_for,
    lane_readiness,
    require_docker_lane,
    requires_runner_rebuild,
)
from ge_api.services.run_group_retries import (
    list_run_group_attempt_execution_history,
    read_run_group_operator_retry_state,
    recover_run_group_results,
    replacement_estimates,
    retry_run_group_failures,
)
from ge_api.services.run_groups import (
    RunGroupCohortIneligible,
    RunGroupNotFound,
    RunGroupRefused,
    cancel_run_group,
    finalize_run_group,
    list_run_groups,
    prepare_run_group,
    read_run_group,
    read_run_group_cohort,
)
from ge_api.services.runner_image_builds import (
    ensure_runner_image_build,
    rebuilding_message,
)
from ge_api.services.sandbox import (
    ImagePublishPending,
    SandboxPreflightPending,
    resolve_run_group_sandboxes,
)
from ge_core.config import RunnerEnvironment
from ge_core.ports.meter import SpendRefused, enforce_ceiling
from ge_core.ports.model_gateway import ModelTarget
from ge_core.retry_policy import SystemErrorKind
from ge_core.runner_contract import worker_runner_contract_digest

logger = logging.getLogger(__name__)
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
    dataset_id: Annotated[UUID, Query()],
    limit: Annotated[int, Query(ge=1)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[RunGroupRead]:
    limit = min(limit, settings.max_page_size)
    groups, total = await list_run_groups(
        session,
        principal,
        dataset_id=dataset_id,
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
                supports_parallelism=status.lane.supports_parallelism,
                accepts_drafts=status.lane.accepts_drafts,
                sizes_boot_disk=status.lane.sizes_boot_disk,
                ready=status.ready,
                rebuild_required=status.rebuild_required,
                reason="; ".join(status.reasons) or None,
            )
            for status in await lane_readiness(services, session)
        ]
    )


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
    try:
        prepared = await prepare_run_group(session, principal, body)
        if prepared.replayed:
            return await read_run_group(session, prepared.group_id, principal)
        # One launch freezes one release per harness, so every child runs the same.
        try:
            frozen_versions = await freeze_harness_versions(
                session,
                harnesses=(
                    [target.harness for target in body.run.targets]
                    if body.run.targets
                    else body.run.agents
                ),
                requested=body.run.harness_versions,
                enabled=services.settings.harness_versions_enabled,
            )
        except HarnessVersionRefused as exc:
            raise RunGroupRefused(str(exc)) from exc
        # Refuse an oversized fan-out against the lane ceiling before the matrix
        # is expanded or any sandbox resolved (229d).
        is_aws = body.run.sandbox.provider == "awsbatch"
        model_choices: list[str | None] = list(body.run.models or ()) or [None]
        if is_aws:
            num_launches = (
                len(body.run.targets)
                if body.run.targets
                else len(body.run.agents) * len(model_choices)
            )
        else:
            num_launches = 1
        samples = body.run.n_attempts if is_aws else 1
        slots_per_task = num_launches * samples
        lane = lane_for(body.run.sandbox.provider)
        ceiling = lane.slot_ceiling(services.settings)
        slots = len(prepared.tasks) * slots_per_task
        if ceiling is not None and slots > ceiling:
            raise RunGroupRefused(
                f"{slots} physical executions exceed the {lane.provider} lane "
                f"ceiling of {ceiling} (max_group_slots); lower n_attempts, agents, "
                "models or the task selection"
            )
        if body.run.gateway == "litellm" and services.gateway_route_lifecycle is None:
            raise JobSubmissionRefused("LiteLLM gateway is not configured")
        if body.run.sandbox.provider == RunnerEnvironment.DOCKER.value:
            await require_docker_lane(services)
        wanted_runner_contract_digest: str | None = None
        notice: str | None = None
        if body.run.sandbox.provider in (
            RunnerEnvironment.GCPBATCH.value,
            RunnerEnvironment.AWSBATCH.value,
        ):
            contract_check_started = time.monotonic()
            reasons = await lane.readiness(services, session)
            logger.info(
                "run-group preflight stage=contract_check context=%s elapsed_ms=%d",
                lane.provider,
                round((time.monotonic() - contract_check_started) * 1000),
            )
            if reasons:
                # 233c-2b: a launch never refuses solely for a behind-contract
                # image; every other reason refuses exactly as readiness reports.
                digest = (
                    await asyncio.to_thread(worker_runner_contract_digest)
                    if requires_runner_rebuild(reasons)
                    else None
                )
                if digest is None:
                    raise RunGroupRefused("; ".join(reasons))
                build = await ensure_runner_image_build(
                    session,
                    contract_digest=digest,
                    executor=services.settings.runner_image_build_executor,
                    requested_by=principal.user_id,
                    provider=lane.provider,
                )
                wanted_runner_contract_digest = digest
                notice = rebuilding_message(build)
        credential_preflight = CredentialPreflight(
            session,
            services.secrets,
            user_id=principal.user_id,
            enabled=services.settings.secrets.live_probe,
        )
        await credential_preflight(
            [body.run.credential_id, body.run.judge_credential_id]
        )
        resolved_sandboxes = await resolve_run_group_sandboxes(
            body.run.sandbox,
            settings=services.settings,
            tasks=[selected.task for selected in prepared.tasks],
            session=session,
            image_publisher=image_publisher if principal.is_admin else None,
            image_liveness=image_liveness,
            gateway=body.run.gateway,
            storage=services.storage,
            bundle_root=services.settings.bundle_root,
        )
        # A task held on 422's publish wait, or 427's deferred liveness probe,
        # carries no execution plan yet; the uniform-plan check only binds the
        # tasks that actually resolved.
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
                        if key not in {"images", "resources"}
                    )
                ),
            )
            for environment, kwargs in resolved_plans
        }
        if len(shared_sandbox_plans) > 1:
            raise RunGroupRefused("child jobs resolved to different execution plans")

        jobs = []
        job_slots: list[tuple[int, int]] = []
        launches = [body.run]
        if is_aws:
            if body.run.targets:
                launches = [
                    body.run.model_copy(update={"targets": [target], "n_attempts": 1})
                    for target in body.run.targets
                ]
            else:
                launches = [
                    body.run.model_copy(
                        update={
                            "agents": [agent],
                            "models": [model] if model else None,
                            "n_attempts": 1,
                        }
                    )
                    for agent in body.run.agents
                    for model in model_choices
                ]
        for selected, resolved in zip(prepared.tasks, resolved_sandboxes, strict=True):
            pending: ImagePublishPending | None = None
            preflight_pending = False
            if isinstance(resolved, ImagePublishPending):
                pending = resolved
                child_environment = RunnerEnvironment.GCPBATCH.value
                child_kwargs = resolved.environment_kwargs
            elif isinstance(resolved, SandboxPreflightPending):
                preflight_pending = True
                child_environment = RunnerEnvironment.GCPBATCH.value
                child_kwargs = resolved.environment_kwargs
            else:
                child_environment, child_kwargs = resolved
            for target_ordinal, launch in enumerate(launches):
                for sample_ordinal in range(samples):
                    job = await submit_task_job(
                        session,
                        selected.task,
                        meter=services.meter,
                        bundle_root=services.settings.bundle_root,
                        agents=launch.agents,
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
                        harness_registry=harness_registry,
                        catalogs=catalogs,
                        credential_id=launch.credential_id,
                        judge_credential_id=launch.judge_credential_id,
                        credential_preflight=credential_preflight,
                        env=launch.env.as_mapping(),
                        models=launch.models,
                        model_effort=launch.model_effort,
                        agent_options=launch.agent_options,
                        model_catalogs=settings.credential_model_catalogs,
                        n_attempts=launch.n_attempts,
                        submitted_by=principal.user_id,
                        # One logical per-task estimate, shared by its physical slots.
                        estimated_usd=(
                            launch.estimated_usd / slots_per_task
                            if launch.estimated_usd is not None
                            else None
                        ),
                        estimated_tokens_per_trial=settings.job_estimated_tokens_per_trial,
                        blended_usd_per_million_tokens=(
                            settings.job_blended_usd_per_million_tokens
                        ),
                        environment=child_environment,
                        environment_kwargs=child_kwargs,
                        run_group_id=prepared.group_id,
                        runner_contract_digest=wanted_runner_contract_digest,
                        cheaperinference_byok_enabled=(
                            services.settings.cheaperinference_byok_enabled
                        ),
                        pending_image_publish_workflow_id=(
                            pending.workflow_id if pending is not None else None
                        ),
                        pending_image_publish_run_id=(
                            pending.run_id if pending is not None else None
                        ),
                        pending_image_publish_dataset=(
                            pending.dataset if pending is not None else None
                        ),
                        sandbox_preflight_pending=preflight_pending,
                        harness_versions=frozen_versions,
                    )
                    jobs.append(job)
                    job_slots.append((target_ordinal, sample_ordinal))
        group = await finalize_run_group(
            session,
            principal,
            body,
            prepared,
            jobs,
            job_slots=job_slots if is_aws else None,
        )
        await enforce_ceiling(
            services.meter,
            user_id=principal.user_id,
            estimated_usd=sum(job.estimated_usd or 0.0 for job in jobs),
        )
        group_read = await read_run_group(session, group.group_id, principal)
        group_read.notice = notice
        return group_read
    except RunGroupNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except SpendRefused as exc:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED, detail=str(exc)
        ) from exc
    except (
        RunGroupRefused,
        JobSubmissionRefused,
        CredentialSelectionAmbiguous,
        CredentialUnusable,
    ) as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    except CredentialForbidden as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="a credential belongs to the user who registered it",
        ) from exc
    except CredentialNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"no credential {exc}"
        ) from exc


@router.get(
    "/{group_id}",
    response_model=RunGroupRead,
    summary="Read one immutable benchmark run group",
)
async def get_run_group(
    principal: CurrentUser, session: DbSession, group_id: UUID
) -> RunGroupRead:
    try:
        return await read_run_group(session, group_id, principal)
    except RunGroupNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc


@router.get(
    "/{group_id}/cohort",
    response_model=RunGroupCohortRead,
    summary="Read receipt-eligible comparable run-group membership",
)
async def get_run_group_cohort(
    principal: CurrentUser,
    session: DbSession,
    settings: ApiConfig,
    group_id: UUID,
    limit: Annotated[int, Query(ge=1)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> RunGroupCohortRead:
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
    group_id: UUID,
) -> RunGroupOperatorRetryStateRead:
    try:
        state = await read_run_group_operator_retry_state(session, group_id, principal)
        return RunGroupOperatorRetryStateRead.model_validate(
            state, from_attributes=True
        )
    except RunGroupNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc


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
    image_liveness: ImageLivenessDep,
    group_id: UUID,
    body: RunGroupOperatorRetryRequest,
) -> RunGroupOperatorRetryRead:
    try:
        # A refused rerun leaves no replacement behind, whatever owns the session.
        async with session.begin_nested():
            result = await retry_run_group_failures(
                session,
                group_id,
                principal,
                idempotency_key=body.idempotency_key,
                reason_codes=(
                    tuple(SystemErrorKind(reason) for reason in body.reason_codes)
                    if body.reason_codes is not None
                    else None
                ),
                max_replacements=body.max_replacements,
                spend_ceiling_usd=body.spend_ceiling_usd,
                now=datetime.now(UTC),
                gateway_route_lifecycle=services.gateway_route_lifecycle,
                image_liveness=image_liveness,
            )
            if not result.replayed and result.replacement_job_ids:
                # The same gate as a first submit: a rerun is new spend (Codex, PR 441).
                replacements = await replacement_estimates(
                    session, result.replacement_job_ids
                )
                for submitted_by, estimated_usd in replacements:
                    await enforce_ceiling(
                        services.meter,
                        user_id=submitted_by,
                        estimated_usd=estimated_usd,
                    )
        return RunGroupOperatorRetryRead(
            group_id=result.group_id,
            affected_count=result.affected_count,
            created_count=result.created_count,
            skipped_count=result.skipped_count,
            replayed=result.replayed,
            replacement_job_ids=list(result.replacement_job_ids),
            skipped_reasons=dict(result.skipped_reasons),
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
        return await cancel_run_group(session, group_id, principal)
    except RunGroupNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
