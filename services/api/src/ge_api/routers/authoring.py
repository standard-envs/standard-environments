from __future__ import annotations

from typing import Annotated, Any
from uuid import UUID

import sqlalchemy as sa
from fastapi import APIRouter, Query, Response, status

from ge_api.authoring_schemas import (
    AuthenticationErrorRead,
    AuthoringDraftDetailRead,
    AuthoringDraftRead,
    AuthoringErrorRead,
    AuthoringFileRead,
    AuthoringFileWrite,
    AuthoringRevisionRead,
    AuthoringTreeEntryRead,
    AuthoringTreeRead,
    DraftCriteriaRead,
    DraftCriterionUpdate,
    DraftGateRunRead,
    DraftGateRunRequest,
    DraftRevisionGateRead,
    DraftValidityGateRead,
    DraftWorkspaceRead,
    ForkAuthoringDraftCreate,
    NewAuthoringDraftCreate,
    TaskCriteriaRead,
    TaskForkLineageRead,
    TaskWorkspaceRead,
)
from ge_api.db.tables import Submission
from ge_api.deps import (
    ApiConfig,
    Contributor,
    CoreServices,
    CurrentUser,
    DbSession,
    Storage,
)
from ge_api.schemas import JobEnvSelectors, TaskRead, ValidityGateRead
from ge_api.services.authoring import (
    AuthoringActionRefused,
    AuthoringConflict,
    AuthoringDraft,
    AuthoringNotFound,
    DraftRevisionGate,
    create_or_resume_draft,
    create_or_resume_fork_draft,
    create_or_resume_new_draft,
    get_draft,
    list_draft_tree,
    read_draft_file,
    read_draft_revision_gate,
    seed_draft_gate_projection,
    write_draft_file,
)
from ge_api.services.authoring_criteria import (
    DraftCriteriaProjection,
    read_draft_criteria,
    remove_draft_criterion,
    update_draft_criterion,
)
from ge_api.services.credentials import (
    CredentialForbidden,
    CredentialNotFound,
    CredentialRolesConflict,
    CredentialSelectionAmbiguous,
    CredentialUnusable,
)
from ge_api.services.draft_workspace import read_draft_workspace as load_draft_workspace
from ge_api.services.fork_lineage import read_task_forks as load_task_forks
from ge_api.services.gate import (
    GateRunRefused,
    draft_quality_credential_id,
    enqueue_draft_gate_run_idempotent,
)
from ge_api.services.task_workspace import read_task_workspace as load_task_workspace
from ge_core.models.job_env import safe_job_env_selectors
from ge_core.models.review import ReviewState
from ge_core.models.task import GateCredentialPolicy
from ge_core.ports.meter import SpendRefused

router = APIRouter(tags=["authoring"])

MAX_TREE_PAGE = 500

_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    401: {
        "model": AuthenticationErrorRead,
        "description": "Authentication required",
        "headers": {
            "WWW-Authenticate": {
                "schema": {"type": "string"},
            }
        },
    },
    404: {"model": AuthoringErrorRead, "description": "Resource not visible"},
    409: {"model": AuthoringErrorRead, "description": "Authoring conflict"},
    422: {"model": AuthoringErrorRead, "description": "Invalid authoring input"},
    503: {
        "model": AuthoringErrorRead,
        "description": "Layered authoring storage unavailable",
    },
}

_READ_ERRORS = {
    code: response for code, response in _ERROR_RESPONSES.items() if code != 409
}
_NEW_DRAFT_ERRORS = {
    **_ERROR_RESPONSES,
    403: {"model": AuthenticationErrorRead, "description": "Contributor required"},
}
_GATE_ERRORS = {
    **_ERROR_RESPONSES,
    402: {"model": AuthoringErrorRead, "description": "Spending limit exceeded"},
}


def _draft_response(draft: AuthoringDraft) -> AuthoringDraftRead:
    return AuthoringDraftRead(
        draft_id=draft.draft_id,
        base_task_id=draft.base_task_id,
        forked_from_digest=draft.forked_from_digest,
        org=draft.org,
        name=draft.name,
        current=AuthoringRevisionRead(
            revision_id=draft.current_revision_id,
            sequence=draft.sequence,
            manifest_digest=draft.manifest_digest,
            harbor_digest=draft.harbor_digest,
        ),
    )


async def _draft_detail_response(
    session: DbSession, draft: AuthoringDraft
) -> AuthoringDraftDetailRead:
    submission = await session.scalar(
        sa.select(Submission).where(
            Submission.draft_revision_id == draft.current_revision_id
        )
    )
    return AuthoringDraftDetailRead(
        **_draft_response(draft).model_dump(),
        contributor_id=draft.contributor_id,
        updated_at=draft.updated_at,
        state=submission.state if submission is not None else ReviewState.DRAFT,
        submission_id=(submission.submission_id if submission is not None else None),
    )


def _draft_gate_response(
    state: DraftRevisionGate, *, estimated_usd: float
) -> DraftRevisionGateRead:
    revision = state.revision
    gate = _draft_validity_gate_response(state)
    return DraftRevisionGateRead(
        draft_id=state.draft_id,
        revision_id=revision.revision_id,
        sequence=revision.sequence,
        manifest_digest=revision.manifest_digest,
        harbor_digest=revision.harbor_digest,
        estimated_usd=estimated_usd,
        active_job_id=(state.active_job.job_id if state.active_job else None),
        active_job_status=(state.active_job.status if state.active_job else None),
        active_live_trial_ids=(
            list(state.active_job.live_trial_ids) if state.active_job else []
        ),
        validity_gate=gate,
    )


def _draft_validity_gate_response(
    state: DraftRevisionGate,
) -> DraftValidityGateRead | None:
    return (
        DraftValidityGateRead.model_validate(state.gate).model_copy(
            update={
                "quality_check_status": state.quality_check_status,
                "quality_failed_criteria": list(state.quality_failed_criteria),
            }
        )
        if state.gate is not None
        else None
    )


def _criteria_response(projection: DraftCriteriaProjection) -> DraftCriteriaRead:
    return DraftCriteriaRead.model_validate(projection)


@router.get(
    "/tasks/{task_id}/workspace",
    response_model=TaskWorkspaceRead,
    responses=_READ_ERRORS,
    summary="Read one visible immutable task as an authoring workspace",
)
async def read_task_workspace(
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    services: CoreServices,
    task_id: UUID,
) -> TaskWorkspaceRead:
    workspace = await load_task_workspace(
        session,
        storage,
        services.settings.bundle_root,
        principal,
        task_id,
    )
    return TaskWorkspaceRead(
        task=TaskRead.model_validate(workspace.task),
        validity_gate=(
            ValidityGateRead.model_validate(workspace.validity_gate)
            if workspace.validity_gate is not None
            else None
        ),
        instruction=workspace.instruction,
        task_toml=workspace.task_toml,
        criteria=TaskCriteriaRead.model_validate(workspace.criteria),
        can_edit=workspace.can_edit,
    )


@router.get(
    "/drafts/{draft_id}/workspace",
    response_model=DraftWorkspaceRead,
    responses=_ERROR_RESPONSES,
    summary="Read one coherent visible draft workspace",
)
async def read_draft_workspace(
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    settings: ApiConfig,
    draft_id: UUID,
) -> DraftWorkspaceRead:
    workspace = await load_draft_workspace(session, storage, principal, draft_id)
    gate = _draft_gate_response(
        workspace.gate,
        estimated_usd=(
            settings.gate_estimated_usd + settings.gate_quality_estimated_usd
        ),
    )
    return DraftWorkspaceRead(
        draft=await _draft_detail_response(session, workspace.draft),
        parent_task_id=workspace.parent_task_id,
        revision_id=gate.revision_id,
        sequence=gate.sequence,
        manifest_digest=gate.manifest_digest,
        harbor_digest=gate.harbor_digest,
        forked_from_digest=workspace.draft.forked_from_digest,
        instruction=workspace.instruction,
        task_toml=workspace.task_toml,
        app_slugs=list(workspace.app_slugs),
        criteria=TaskCriteriaRead.model_validate(workspace.criteria),
        estimated_usd=gate.estimated_usd,
        active_job_id=gate.active_job_id,
        active_job_status=gate.active_job_status,
        active_live_trial_ids=gate.active_live_trial_ids,
        validity_gate=gate.validity_gate,
    )


@router.post(
    "/drafts",
    response_model=AuthoringDraftDetailRead,
    responses=_NEW_DRAFT_ERRORS,
    summary="Create or resume a new task authoring draft",
)
async def create_new_authoring_draft(
    body: NewAuthoringDraftCreate,
    principal: Contributor,
    session: DbSession,
    storage: Storage,
) -> AuthoringDraftDetailRead:
    return await _draft_detail_response(
        session,
        await create_or_resume_new_draft(
            session,
            storage,
            principal,
            org=body.org,
            name=body.name,
            description=body.description,
        ),
    )


@router.post(
    "/tasks/{task_id}/drafts",
    response_model=AuthoringDraftDetailRead,
    responses=_ERROR_RESPONSES,
    summary="Create or resume an authoring draft",
)
async def create_authoring_draft(
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    task_id: UUID,
) -> AuthoringDraftDetailRead:
    return await _draft_detail_response(
        session,
        await create_or_resume_draft(session, storage, principal, task_id),
    )


@router.post(
    "/tasks/{task_id}/fork",
    response_model=AuthoringDraftDetailRead,
    status_code=status.HTTP_201_CREATED,
    responses={
        **_NEW_DRAFT_ERRORS,
        200: {
            "model": AuthoringDraftDetailRead,
            "description": "Exact idempotent fork draft resumed",
        },
    },
    summary="Fork one visible immutable task into a private authoring draft",
)
async def fork_authoring_draft(
    body: ForkAuthoringDraftCreate,
    principal: Contributor,
    session: DbSession,
    storage: Storage,
    response: Response,
    task_id: UUID,
) -> AuthoringDraftDetailRead:
    result = await create_or_resume_fork_draft(
        session,
        storage,
        principal,
        task_id,
        name=body.name,
        org=body.org,
    )
    if not result.created:
        response.status_code = status.HTTP_200_OK
    return await _draft_detail_response(
        session,
        result.draft,
    )


@router.get(
    "/tasks/{task_id}/forks",
    response_model=TaskForkLineageRead,
    responses=_READ_ERRORS,
    summary="List exact fork descendants for the immutable task owner",
)
async def read_task_forks(
    principal: CurrentUser,
    session: DbSession,
    task_id: UUID,
) -> TaskForkLineageRead:
    lineage = await load_task_forks(session, principal, task_id)
    return TaskForkLineageRead.model_validate(lineage, from_attributes=True)


@router.get(
    "/drafts/{draft_id}",
    response_model=AuthoringDraftDetailRead,
    responses=_READ_ERRORS,
    summary="Read the current private authoring draft",
)
async def read_authoring_draft(
    principal: CurrentUser,
    session: DbSession,
    draft_id: UUID,
) -> AuthoringDraftDetailRead:
    return await _draft_detail_response(
        session, await get_draft(session, principal, draft_id)
    )


@router.get(
    "/drafts/{draft_id}/tree",
    response_model=AuthoringTreeRead,
    responses=_READ_ERRORS,
    summary="Browse the current draft tree",
)
async def list_authoring_tree(
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    draft_id: UUID,
    limit: Annotated[int, Query(ge=1, le=MAX_TREE_PAGE)] = 250,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> AuthoringTreeRead:
    entries = await list_draft_tree(session, storage, principal, draft_id)
    page = entries[offset : offset + limit]
    return AuthoringTreeRead(
        entries=[AuthoringTreeEntryRead.model_validate(entry) for entry in page],
        total=len(entries),
        limit=limit,
        offset=offset,
    )


@router.get(
    "/drafts/{draft_id}/files/{path:path}",
    response_model=AuthoringFileRead,
    responses=_READ_ERRORS,
    summary="Read a text file from the current draft revision",
)
async def read_authoring_file(
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    draft_id: UUID,
    path: str,
) -> AuthoringFileRead:
    file = await read_draft_file(session, storage, principal, draft_id, path)
    return AuthoringFileRead.model_validate(file)


@router.put(
    "/drafts/{draft_id}/files/{path:path}",
    response_model=AuthoringDraftRead,
    responses=_ERROR_RESPONSES,
    summary="Append a revision replacing one editable text file",
)
async def write_authoring_file(
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    draft_id: UUID,
    path: str,
    body: AuthoringFileWrite,
) -> AuthoringDraftRead:
    draft = await write_draft_file(
        session,
        storage,
        principal,
        draft_id,
        path,
        body.content,
        expected_revision=body.expected_revision_id,
    )
    return _draft_response(draft)


@router.get(
    "/drafts/{draft_id}/criteria",
    response_model=DraftCriteriaRead,
    responses=_READ_ERRORS,
    summary="Project RewardKit criteria from the current draft revision",
)
async def read_authoring_criteria(
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    draft_id: UUID,
) -> DraftCriteriaRead:
    return _criteria_response(
        await read_draft_criteria(session, storage, principal, draft_id)
    )


@router.patch(
    "/drafts/{draft_id}/criteria/{criterion_id}",
    response_model=DraftCriteriaRead,
    responses=_ERROR_RESPONSES,
    summary="Append a revision updating one RewardKit criterion",
)
async def update_authoring_criterion(
    body: DraftCriterionUpdate,
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    draft_id: UUID,
    criterion_id: str,
) -> DraftCriteriaRead:
    return _criteria_response(
        await update_draft_criterion(
            session,
            storage,
            principal,
            draft_id,
            criterion_id,
            expected_revision=body.expected_revision_id,
            statement=body.statement,
            weight=body.weight,
        )
    )


@router.delete(
    "/drafts/{draft_id}/criteria/{criterion_id}",
    response_model=DraftCriteriaRead,
    responses=_ERROR_RESPONSES,
    summary="Append a revision removing one RewardKit criterion",
)
async def remove_authoring_criterion(
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    draft_id: UUID,
    criterion_id: str,
    expected_revision_id: Annotated[UUID, Query()],
) -> DraftCriteriaRead:
    return _criteria_response(
        await remove_draft_criterion(
            session,
            storage,
            principal,
            draft_id,
            criterion_id,
            expected_revision=expected_revision_id,
        )
    )


@router.post(
    "/drafts/{draft_id}/gate",
    response_model=DraftGateRunRead,
    status_code=status.HTTP_202_ACCEPTED,
    responses=_GATE_ERRORS,
    summary="Run the validity gate on an exact draft revision",
)
async def create_draft_gate_run(
    body: DraftGateRunRequest,
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    services: CoreServices,
    settings: ApiConfig,
    draft_id: UUID,
) -> DraftGateRunRead:
    # Resource privacy precedes global capability errors: another principal
    # must still see a hidden draft as 404 even when platform revalidation is
    # unavailable for every caller.
    visible = await get_draft(session, principal, draft_id)
    if visible.current_revision_id != body.expected_revision_id:
        raise AuthoringConflict(
            "draft changed since it was read; reload before gating",
            current_revision_id=visible.current_revision_id,
        )
    if body.credential_policy is GateCredentialPolicy.PLATFORM_REQUIRED:
        raise AuthoringActionRefused(
            "platform credential revalidation is unavailable; no gate run was queued",
            code="platform_revalidation_unavailable",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    # Callers may raise a conservative estimate, but never lower the server's
    # current admission figure.  ``max_estimated_usd`` is the user's preflight
    # confirmation: an upward settings drift requires a reload and a new click.
    ladder_estimate = max(settings.gate_estimated_usd, body.estimated_usd or 0.0)
    quality_estimate = max(
        settings.gate_quality_estimated_usd,
        body.quality_estimated_usd or 0.0,
    )
    workflow_estimate = ladder_estimate + quality_estimate
    if body.max_estimated_usd is not None and round(workflow_estimate, 12) > round(
        body.max_estimated_usd, 12
    ):
        raise AuthoringActionRefused(
            "gate preflight estimate changed; reload before confirming spend",
            code="gate_run_refused",
            status_code=status.HTTP_409_CONFLICT,
        )
    try:
        credential_id = await draft_quality_credential_id(
            session,
            user_id=principal.user_id,
            credential_id=body.credential_id,
            judge_credential_id=body.judge_credential_id,
        )
        seeded = await seed_draft_gate_projection(
            session,
            storage,
            principal,
            draft_id,
            body.expected_revision_id,
        )
        queued = await enqueue_draft_gate_run_idempotent(
            session,
            draft_id,
            expected_revision_id=body.expected_revision_id,
            principal=principal,
            meter=services.meter,
            bundle_root=services.settings.bundle_root,
            estimated_usd=workflow_estimate,
            quality_estimated_usd=quality_estimate,
            environment=services.settings.runner.environment.value,
            credential_id=credential_id,
            judge_credential_id=body.judge_credential_id,
            env=body.env.as_mapping(),
        )
    except SpendRefused as exc:
        raise AuthoringActionRefused(
            str(exc),
            code="spend_refused",
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
        ) from exc
    except (
        CredentialSelectionAmbiguous,
        CredentialRolesConflict,
        CredentialUnusable,
    ) as exc:
        raise AuthoringActionRefused(
            str(exc),
            code="credential_conflict",
            status_code=status.HTTP_409_CONFLICT,
        ) from exc
    except (CredentialNotFound, CredentialForbidden) as exc:
        raise AuthoringNotFound("credential is not visible") from exc
    except GateRunRefused as exc:
        raise AuthoringActionRefused(
            str(exc),
            code="gate_run_refused",
            status_code=status.HTTP_409_CONFLICT,
        ) from exc

    job = queued.job
    return DraftGateRunRead(
        job_id=job.job_id,
        draft_id=seeded.draft_id,
        revision_id=seeded.revision.revision_id,
        digest=seeded.revision.harbor_digest,
        kind=job.kind,
        status=str(job.status),
        estimated_usd=workflow_estimate,
        quality_estimated_usd=quality_estimate,
        env=JobEnvSelectors.from_mapping(
            safe_job_env_selectors({row.name: row.value for row in job.env})
        ),
    )


@router.get(
    "/drafts/{draft_id}/revisions/{revision_id}/gate",
    response_model=DraftRevisionGateRead,
    responses=_ERROR_RESPONSES,
    summary="Read the validity gate for one exact draft revision",
)
async def get_draft_revision_gate(
    principal: CurrentUser,
    session: DbSession,
    settings: ApiConfig,
    draft_id: UUID,
    revision_id: UUID,
) -> DraftRevisionGateRead:
    return _draft_gate_response(
        await read_draft_revision_gate(
            session,
            principal,
            draft_id,
            revision_id,
        ),
        estimated_usd=(
            settings.gate_estimated_usd + settings.gate_quality_estimated_usd
        ),
    )
