"""Submit and read immutable multi-task run groups (Ticket 154)."""

from __future__ import annotations

import base64
import binascii
import struct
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
    RunGroupLaneReadinessRead,
    RunGroupLaneStatusRead,
    RunGroupLineagePage,
    RunGroupOperatorRetryRead,
    RunGroupOperatorRetryRequest,
    RunGroupOperatorRetryStateRead,
    RunGroupRead,
    RunGroupSubmitRequest,
)
from ge_api.services.credentials import (
    CredentialForbidden,
    CredentialNotFound,
    CredentialPreflight,
    CredentialSelectionAmbiguous,
    CredentialUnusable,
)
from ge_api.services.jobs import JobSubmissionRefused, submit_task_job
from ge_api.services.run_group_lanes import require_local_docker
from ge_api.services.run_group_retries import (
    list_run_group_attempt_execution_history,
    read_run_group_operator_retry_state,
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
from ge_api.services.sandbox import resolve_run_group_sandboxes
from ge_core.adapters.gcp_batch_runner import preflight_reasons
from ge_core.config import StorageBackend
from ge_core.gcp_batch.manifest import CasLocation
from ge_core.ports.meter import SpendRefused, enforce_ceiling
from ge_core.ports.model_gateway import ModelTarget
from ge_core.retry_policy import SystemErrorKind

router = APIRouter(prefix="/run-groups", tags=["run-groups"])
_LINEAGE_CURSOR = struct.Struct("!IIII")


async def _require_local_docker_lane(services: CoreServices) -> None:
    if services.runner_for("docker") is None:
        raise JobSubmissionRefused(
            "Local Docker is unavailable: no worker serves Docker jobs"
        )
    await require_local_docker()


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
    principal: CurrentUser, services: CoreServices
) -> RunGroupLaneReadinessRead:
    del principal
    docker_reason: str | None = None
    try:
        await _require_local_docker_lane(services)
    except JobSubmissionRefused as exc:
        docker_reason = str(exc)

    settings = services.settings
    task_cas = (
        CasLocation(
            bucket=settings.storage.bucket,
            project=settings.storage.project,
        )
        if settings.storage.backend is StorageBackend.GCS
        and settings.storage.bucket
        and settings.storage.project
        else None
    )
    gcp_reasons = preflight_reasons(
        settings.gcpbatch,
        task_cas=task_cas,
        environment_kwargs={
            "project_id": settings.gcpbatch.project,
            "region": settings.gcpbatch.region,
        },
    )
    return RunGroupLaneReadinessRead(
        awsbatch=RunGroupLaneStatusRead(
            ready=not settings.awsbatch.missing(),
            reason="; ".join(settings.awsbatch.missing()) or None,
        ),
        docker=RunGroupLaneStatusRead(
            ready=docker_reason is None, reason=docker_reason
        ),
        gcpbatch=RunGroupLaneStatusRead(
            ready=not gcp_reasons,
            reason="; ".join(gcp_reasons) if gcp_reasons else None,
        ),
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
        if body.run.gateway == "litellm" and services.gateway_route_lifecycle is None:
            raise JobSubmissionRefused("LiteLLM gateway is not configured")
        if body.run.sandbox.provider == "docker":
            await _require_local_docker_lane(services)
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
            for environment, kwargs in resolved_sandboxes
        }
        if len(shared_sandbox_plans) != 1:
            raise RunGroupRefused("child jobs resolved to different execution plans")

        jobs = []
        job_slots: list[tuple[int, int]] = []
        is_aws = body.run.sandbox.provider == "awsbatch"
        launches = [body.run]
        if is_aws:
            if body.run.targets:
                launches = [
                    body.run.model_copy(update={"targets": [target], "n_attempts": 1})
                    for target in body.run.targets
                ]
            else:
                model_choices: list[str | None] = list(body.run.models or ()) or [None]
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
        for selected, (child_environment, child_kwargs) in zip(
            prepared.tasks, resolved_sandboxes, strict=True
        ):
            for target_ordinal, launch in enumerate(launches):
                for sample_ordinal in range(body.run.n_attempts if is_aws else 1):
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
                        model_catalogs=settings.credential_model_catalogs,
                        n_attempts=launch.n_attempts,
                        submitted_by=principal.user_id,
                        estimated_usd=launch.estimated_usd,
                        estimated_tokens_per_trial=settings.job_estimated_tokens_per_trial,
                        blended_usd_per_million_tokens=(
                            settings.job_blended_usd_per_million_tokens
                        ),
                        environment=child_environment,
                        environment_kwargs=child_kwargs,
                        run_group_id=prepared.group_id,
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
        return await read_run_group(session, group.group_id, principal)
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
        return RunGroupOperatorRetryRead(
            group_id=result.group_id,
            affected_count=result.affected_count,
            created_count=result.created_count,
            skipped_count=result.skipped_count,
            replayed=result.replayed,
            replacement_job_ids=list(result.replacement_job_ids),
        )
    except RunGroupNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except RunGroupRefused as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc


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
