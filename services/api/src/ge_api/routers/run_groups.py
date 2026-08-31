"""Submit and read immutable multi-task run groups (Ticket 154)."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, HTTPException, status

from ge_api.deps import (
    ApiConfig,
    CoreServices,
    CurrentUser,
    DbSession,
    HarnessRegistry,
    ImagePublisher,
    ModelCatalogs,
)
from ge_api.schemas import RunGroupRead, RunGroupSubmitRequest
from ge_api.services.credentials import (
    CredentialForbidden,
    CredentialNotFound,
    CredentialSelectionAmbiguous,
    CredentialUnusable,
)
from ge_api.services.jobs import JobSubmissionRefused, submit_task_job
from ge_api.services.run_groups import (
    RunGroupNotFound,
    RunGroupRefused,
    prepare_run_group,
    read_run_group,
)
from ge_api.services.sandbox import resolve_sandbox
from ge_core.config import RunnerEnvironment
from ge_core.ports.meter import SpendRefused, enforce_ceiling
from ge_core.ports.model_gateway import ModelTarget

router = APIRouter(prefix="/run-groups", tags=["run-groups"])


def _group_environment(body: RunGroupSubmitRequest, services: CoreServices):
    selection = body.run.sandbox
    if selection is None or selection.provider == "docker":
        return services.settings.runner.environment.value, {}
    kwargs = selection.kwargs()
    for key, value in (
        ("project_id", services.settings.gcpbatch.project),
        ("region", services.settings.gcpbatch.region),
    ):
        if not kwargs.get(key) and value:
            kwargs[key] = value
    return RunnerEnvironment.GCPBATCH.value, kwargs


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
) -> RunGroupRead:
    """Create one group and one Harbor child job per selected task."""
    environment, group_kwargs = _group_environment(body, services)
    try:
        if body.run.gateway == "litellm" and services.gateway_route_lifecycle is None:
            raise JobSubmissionRefused("LiteLLM gateway is not configured")
        prepared = await prepare_run_group(
            session,
            principal,
            body,
            environment=environment,
            environment_kwargs=group_kwargs,
        )
        if prepared.replayed:
            return await read_run_group(session, prepared.group.group_id, principal)
        jobs = []
        for selected in prepared.tasks:
            child_environment, child_kwargs = await resolve_sandbox(
                body.run.sandbox,
                settings=services.settings,
                storage=services.storage,
                task=selected.task,
                bundle_root=services.settings.bundle_root,
                session=session,
                image_publisher=image_publisher if principal.is_admin else None,
            )
            job = await submit_task_job(
                session,
                selected.task,
                meter=services.meter,
                bundle_root=services.settings.bundle_root,
                agents=body.run.agents,
                targets=(
                    [
                        ModelTarget(target.harness, target.provider_model_id)
                        for target in body.run.targets
                    ]
                    if body.run.targets
                    else None
                ),
                model_gateway=services.model_gateway,
                platform_gateway=(
                    services.gateway_route_lifecycle
                    if body.run.gateway == "litellm"
                    else None
                ),
                harness_registry=harness_registry,
                catalogs=catalogs,
                credential_id=body.run.credential_id,
                judge_credential_id=body.run.judge_credential_id,
                env=body.run.env.as_mapping(),
                models=body.run.models,
                model_catalogs=settings.credential_model_catalogs,
                n_attempts=body.run.n_attempts,
                submitted_by=principal.user_id,
                estimated_usd=body.run.estimated_usd,
                estimated_tokens_per_trial=settings.job_estimated_tokens_per_trial,
                blended_usd_per_million_tokens=(
                    settings.job_blended_usd_per_million_tokens
                ),
                environment=child_environment,
                environment_kwargs=child_kwargs,
                run_group_id=prepared.group.group_id,
            )
            jobs.append(job)
        await enforce_ceiling(
            services.meter,
            user_id=principal.user_id,
            estimated_usd=sum(job.estimated_usd or 0.0 for job in jobs),
        )
        return await read_run_group(session, prepared.group.group_id, principal)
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
