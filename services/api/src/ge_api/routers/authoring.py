from __future__ import annotations

import asyncio
import tomllib
from collections.abc import Sequence
from typing import Annotated, Any
from uuid import UUID

import sqlalchemy as sa
from fastapi import APIRouter, Query, Response, status

from ge_api.authoring_schemas import (
    AuthenticationErrorRead,
    AuthoringCompileRead,
    AuthoringCompileRequest,
    AuthoringDraftDetailRead,
    AuthoringDraftRead,
    AuthoringErrorRead,
    AuthoringFileRead,
    AuthoringFileWrite,
    AuthoringPreviewRead,
    AuthoringRevisionRead,
    AuthoringTaskSchemaRead,
    AuthoringTreeEntryRead,
    AuthoringTreeRead,
    DraftConfigPatch,
    DraftCriteriaRead,
    DraftCriterionUpdate,
    DraftGateRunRead,
    DraftGateRunRequest,
    DraftRevisionGateRead,
    DraftValidityGateRead,
    DraftWorkspaceRead,
    ForkAuthoringDraftCreate,
    NewAuthoringDraftCreate,
    PrivateVersionCreate,
    TaskCriteriaRead,
    TaskForkLineageRead,
    TaskVerifierModesRead,
    TaskWorkspaceRead,
)
from ge_api.db.base import uuid_array
from ge_api.db.tables import (
    Submission,
)
from ge_api.deps import (
    ApiConfig,
    Contributor,
    CoreServices,
    CurrentUser,
    DbSession,
    LiveRelays,
    Storage,
)
from ge_api.schemas import JobEnvSelectors, TaskRead
from ge_api.services.authored_runs import (
    authored_revision_run_statuses,
    authored_task_run_status,
)
from ge_api.services.authoring import (
    AuthoringActionRefused,
    AuthoringConflict,
    AuthoringDraft,
    AuthoringNotFound,
    DraftRevisionGate,
    compile_draft,
    create_or_resume_draft,
    create_or_resume_fork_draft,
    create_or_resume_new_draft,
    get_draft,
    list_draft_tree,
    list_drafts,
    patch_draft_config,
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
    gate_requires_judge,
)
from ge_api.services.gate_read import read_task_validity_gate
from ge_api.services.private_versions import save_private_version
from ge_api.services.task_reads import task_read as serialize_task
from ge_api.services.task_reads import task_reads
from ge_api.services.task_workspace import parsed_task_toml
from ge_api.services.task_workspace import read_task_workspace as load_task_workspace
from ge_cli_core.models.job_env import safe_job_env_selectors
from ge_core.harbor.authoring_schema import task_authoring_schema
from ge_core.live.task_log import task_live_log
from ge_core.models.review import ReviewState
from ge_core.models.task import GateCredentialPolicy
from ge_core.ports.meter import SpendRefused
from ge_core.task_judge import names_no_judge_selector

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
_FORK_ERRORS = {
    **_NEW_DRAFT_ERRORS,
    402: {
        "model": AuthoringErrorRead,
        "description": "The fork creation policy refused the request",
    },
}


@router.get(
    "/authoring/task-schema",
    response_model=AuthoringTaskSchemaRead,
    responses=_READ_ERRORS,
    summary="Read the pinned Harbor task schema for authoring",
)
async def read_authoring_task_schema(principal: CurrentUser) -> AuthoringTaskSchemaRead:
    del principal
    return AuthoringTaskSchemaRead.model_validate(task_authoring_schema())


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


async def _draft_detail_responses(
    session: DbSession, drafts: Sequence[AuthoringDraft]
) -> list[AuthoringDraftDetailRead]:
    """Each draft's detail, from one query for submissions and one for run statuses."""
    if not drafts:
        return []
    # Whole rows: a Submission is 13 small scalar columns, one per draft revision.
    submissions = {
        submission.draft_revision_id: submission
        for submission in await session.scalars(
            sa.select(Submission).where(
                Submission.draft_revision_id
                == sa.any_(uuid_array(draft.current_revision_id for draft in drafts))
            )
        )
    }
    statuses = await authored_revision_run_statuses(
        session,
        [(d.current_revision_id, d.harbor_digest, d.contributor_id) for d in drafts],
    )
    details = []
    for draft in drafts:
        submission = submissions.get(draft.current_revision_id)
        details.append(
            AuthoringDraftDetailRead(
                **_draft_response(draft).model_dump(),
                contributor_id=draft.contributor_id,
                updated_at=draft.updated_at,
                state=(
                    submission.state if submission is not None else ReviewState.DRAFT
                ),
                submission_id=(
                    submission.submission_id if submission is not None else None
                ),
                author_run_status=statuses[draft.current_revision_id],
            )
        )
    return details


async def _draft_detail_response(
    session: DbSession, draft: AuthoringDraft
) -> AuthoringDraftDetailRead:
    """One draft's detail, built by the list's code with a one-item list."""
    # No missing-revision guard: authoring._snapshot is the only AuthoringDraft
    # builder and copies the id and digest from the joined current revision.
    return (await _draft_detail_responses(session, [draft]))[0]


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
    """A task's read-only workspace, projected from its stored manifest."""
    workspace = await load_task_workspace(session, storage, principal, task_id)
    config, verifier_modes = await asyncio.to_thread(
        parsed_task_toml, workspace.task_toml
    )
    task_read = await serialize_task(session, workspace.task, principal=principal)
    task_read.author_run_status = await authored_task_run_status(
        session, workspace.task
    )
    return TaskWorkspaceRead(
        task=task_read,
        validity_gate=await read_task_validity_gate(session, task_id),
        instruction=workspace.instruction,
        task_toml=workspace.task_toml,
        config=config,
        verifier_modes=(
            None
            if verifier_modes is None
            else TaskVerifierModesRead.model_validate(verifier_modes)
        ),
        live_log=task_live_log(config or {}),
        criteria=TaskCriteriaRead.model_validate(workspace.criteria),
        can_edit=workspace.can_edit,
        can_save_private=workspace.can_save_private,
        can_run=workspace.can_run,
        can_run_gate=workspace.can_run_gate,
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
    schema = task_authoring_schema()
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
        config=tomllib.loads(workspace.task_toml),
        tree=AuthoringTreeRead(
            entries=[
                AuthoringTreeEntryRead.model_validate(entry) for entry in workspace.tree
            ],
            total=len(workspace.tree),
            limit=len(workspace.tree),
            offset=0,
        ),
        diagnostics=[],
        schema_digest=schema["schema_digest"],
    )


@router.get(
    "/drafts",
    response_model=list[AuthoringDraftDetailRead],
    responses=_READ_ERRORS,
    summary="List the caller's own authoring drafts, newest first",
)
async def list_authoring_drafts(
    principal: CurrentUser,
    session: DbSession,
) -> list[AuthoringDraftDetailRead]:
    """My Tasks' drafts strip: drafts are private authoring state, never
    Task rows, so the task listing cannot surface them — this can."""
    return await _draft_detail_responses(session, await list_drafts(session, principal))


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
        **_FORK_ERRORS,
        200: {
            "model": AuthoringDraftDetailRead,
            "description": "Exact idempotent fork draft resumed",
        },
    },
    summary="Create a private draft from a runnable task or published fork",
)
async def fork_authoring_draft(
    body: ForkAuthoringDraftCreate,
    principal: Contributor,
    session: DbSession,
    storage: Storage,
    response: Response,
    task_id: UUID,
) -> AuthoringDraftDetailRead:
    """Create or resume a private draft from a runnable task or published fork."""
    try:
        result = await create_or_resume_fork_draft(
            session,
            storage,
            principal,
            task_id,
            name=body.name,
            org=body.org,
        )
    except SpendRefused as exc:
        raise AuthoringActionRefused(
            str(exc),
            code="spend_refused",
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
        ) from exc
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


@router.patch(
    "/drafts/{draft_id}/config",
    response_model=AuthoringDraftRead,
    responses=_ERROR_RESPONSES,
    summary="Apply one structured edit to the draft's task.toml",
)
async def patch_authoring_config(
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    draft_id: UUID,
    body: DraftConfigPatch,
) -> AuthoringDraftRead:
    """The authoring form's write path: field-level edits, not raw TOML.

    tomlkit round-trips the file, so form saves and raw-file edits coexist;
    the revision, identity, and concurrency rules are `write_draft_file`'s,
    unchanged.
    """
    draft = await patch_draft_config(session, storage, principal, draft_id, body)
    return _draft_response(draft)


@router.post(
    "/drafts/{draft_id}/preview",
    response_model=AuthoringPreviewRead,
    responses=_ERROR_RESPONSES,
    summary="Preview one Harbor-shaped authoring change",
)
async def preview_authoring_compile(
    body: AuthoringCompileRequest,
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    draft_id: UUID,
) -> AuthoringPreviewRead:
    result = await compile_draft(
        session, storage, principal, draft_id, body, persist=False
    )
    return AuthoringPreviewRead(
        task_toml=result.task_toml,
        config=result.config,
        diagnostics=[],
        valid=True,
        would_change=result.changed,
    )


@router.post(
    "/drafts/{draft_id}/compile",
    response_model=AuthoringCompileRead,
    responses=_ERROR_RESPONSES,
    summary="Compile one Harbor-shaped authoring revision",
)
async def save_authoring_compile(
    body: AuthoringCompileRequest,
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    draft_id: UUID,
) -> AuthoringCompileRead:
    result = await compile_draft(
        session, storage, principal, draft_id, body, persist=True
    )
    return AuthoringCompileRead(
        draft=_draft_response(result.draft),
        task_toml=result.task_toml,
        config=result.config,
        diagnostics=[],
        changed=result.changed,
    )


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
    """Queue a gate run of the draft's pinned revision for its owner."""
    # Resource privacy precedes global capability errors: another principal
    # must still see a hidden draft as 404 even when platform revalidation is
    # unavailable for every caller.
    visible = await get_draft(session, principal, draft_id)
    if visible.current_revision_id != body.expected_revision_id:
        raise AuthoringConflict(
            "draft changed since it was read; reload before gating",
            current_revision_id=visible.current_revision_id,
        )
    if body.credential_policy is GateCredentialPolicy.OWNER_KEYS_REQUIRED:
        raise AuthoringActionRefused(
            "revalidation on the owner's keys is unavailable; no gate run was queued",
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
    lane = services.settings.runner.environment.value
    if refusal := services.settings.runner.lane_refusal(lane):
        raise AuthoringActionRefused(
            refusal, code="lane_refused", status_code=status.HTTP_409_CONFLICT
        )
    try:
        credential_id = await draft_quality_credential_id(
            session,
            user_id=principal.user_id,
            credential_id=body.credential_id,
            judge_credential_id=body.judge_credential_id,
            task_default_judge=names_no_judge_selector(body.env.as_mapping()),
        )
        seeded = await seed_draft_gate_projection(
            session,
            storage,
            principal,
            draft_id,
            body.expected_revision_id,
        )
        requires_judge = await gate_requires_judge(
            storage,
            seeded.revision.manifest_digest,
            env=body.env.as_mapping(),
            judge_credential_id=body.judge_credential_id,
        )
        queued = await enqueue_draft_gate_run_idempotent(
            session,
            draft_id,
            expected_revision_id=body.expected_revision_id,
            principal=principal,
            meter=services.meter,
            estimated_usd=workflow_estimate,
            quality_estimated_usd=quality_estimate,
            environment=services.settings.runner.environment.value,
            credential_id=credential_id,
            judge_credential_id=body.judge_credential_id,
            env=body.env.as_mapping(),
            requires_judge=requires_judge,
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
    live_relays: LiveRelays,
    draft_id: UUID,
    revision_id: UUID,
) -> DraftRevisionGateRead:
    return _draft_gate_response(
        await read_draft_revision_gate(
            session,
            principal,
            draft_id,
            revision_id,
            live_relay_store=live_relays,
        ),
        estimated_usd=(
            settings.gate_estimated_usd + settings.gate_quality_estimated_usd
        ),
    )


@router.post(
    "/drafts/{draft_id}/versions",
    response_model=TaskRead,
    status_code=status.HTTP_201_CREATED,
    responses=_FORK_ERRORS,
    summary="Save an edited private task as its next version, without review",
)
async def save_private_task_version(
    body: PrivateVersionCreate,
    principal: Contributor,
    session: DbSession,
    storage: Storage,
    draft_id: UUID,
) -> TaskRead:
    """The next private version of the caller's fork, from its draft; no review."""
    try:
        task = await save_private_version(
            session,
            storage,
            principal,
            draft_id,
            expected_revision_id=body.expected_revision_id,
        )
    except SpendRefused as exc:
        raise AuthoringActionRefused(
            str(exc),
            code="spend_refused",
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
        ) from exc
    await session.commit()
    (read,) = await task_reads(session, [task], principal=principal)
    return read
