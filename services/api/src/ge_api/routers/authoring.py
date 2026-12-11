from __future__ import annotations

import asyncio
import tomllib
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import UUID

import sqlalchemy as sa
from fastapi import APIRouter, Query, Response, status

from ge_api.authoring_schemas import (
    AppSelectionBaseImageRead,
    AppSelectionBaseImagesRead,
    AppSelectionBuildRead,
    AppSelectionRead,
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
    DraftAppSelectionRead,
    DraftAppSelectionRequest,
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
    CatalogApp,
    CatalogAppCredential,
    EnvironmentImage,
    EnvironmentImageContractCheck,
    ImageBuildSpec,
    JobSubmission,
    RegistryComponent,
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
from ge_api.services.app_selection import (
    APP_SELECTION_BASE_MARKER,
    AppSelectionBase,
    AppSelectionItem,
    plan_app_selection,
    restore_app_selection_base,
)
from ge_api.services.authored_runs import (
    authored_revision_run_statuses,
    authored_task_run_status,
)
from ge_api.services.authoring import (
    AuthoringActionRefused,
    AuthoringConflict,
    AuthoringDraft,
    AuthoringNotFound,
    AuthoringValidationError,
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
from ge_api.services.bundles import task_toml_app_slugs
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
from ge_api.services.gate_read import read_task_validity_gate
from ge_api.services.image_compose import ComposeResult, record_composition
from ge_api.services.private_versions import save_private_version
from ge_api.services.task_reads import task_read as serialize_task
from ge_api.services.task_reads import task_reads
from ge_api.services.task_workspace import parsed_task_toml
from ge_api.services.task_workspace import read_task_workspace as load_task_workspace
from ge_cli_core.models.job_env import safe_job_env_selectors
from ge_core.harbor.authoring_schema import task_authoring_schema
from ge_core.models.catalog import (
    ComponentKind,
    ContractVerbStatus,
    ImageBuildStatus,
    ImageOrigin,
    McpTransport,
    SecurityReviewState,
)
from ge_core.models.review import ReviewState
from ge_core.models.task import GateCredentialPolicy
from ge_core.ports.meter import SpendRefused
from ge_core.ports.runner import RunStatus
from ge_core.task_judge import names_no_judge_selector

router = APIRouter(tags=["authoring"])

MAX_TREE_PAGE = 500
_APP_CATALOG_ROOT = Path(__file__).resolve().parents[5] / "catalog" / "mcp"
_REQUIRED_IMAGE_VERBS = frozenset({"entrypoint", "stage", "mcp", "collect", "import"})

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
        criteria=TaskCriteriaRead.model_validate(workspace.criteria),
        can_edit=workspace.can_edit,
        can_save_private=workspace.can_save_private,
        can_run=workspace.can_run,
    )


async def _workspace_base_image_id(session: DbSession, task_toml: str) -> UUID | None:
    try:
        document = tomllib.loads(task_toml)
    except tomllib.TOMLDecodeError:
        return None
    environment = document.get("environment")
    if not isinstance(environment, dict):
        return None
    reference = environment.get("docker_image")
    if not isinstance(reference, str) or not reference:
        return None

    spec = await session.scalar(
        sa.select(ImageBuildSpec).where(ImageBuildSpec.tag == reference)
    )
    if spec is not None and spec.base_digest is not None:
        return await session.scalar(
            sa.select(EnvironmentImage.image_id).where(
                EnvironmentImage.reference == spec.base_reference,
                EnvironmentImage.resolved_digest == spec.base_digest,
                EnvironmentImage.image_origin == ImageOrigin.PLATFORM,
                EnvironmentImage.contract_ok.is_(True),
            )
        )

    matches = list(
        await session.scalars(
            sa.select(EnvironmentImage.image_id).where(
                EnvironmentImage.reference == reference,
                EnvironmentImage.image_origin == ImageOrigin.PLATFORM,
                EnvironmentImage.contract_ok.is_(True),
            )
        )
    )
    return matches[0] if len(matches) == 1 else None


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
        base_image_id=await _workspace_base_image_id(session, workspace.task_toml),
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
        **_NEW_DRAFT_ERRORS,
        200: {
            "model": AuthoringDraftDetailRead,
            "description": "Exact idempotent fork draft resumed",
        },
    },
    summary="Fork one execution-authorized task into a private authoring draft",
)
async def fork_authoring_draft(
    body: ForkAuthoringDraftCreate,
    principal: Contributor,
    session: DbSession,
    storage: Storage,
    response: Response,
    task_id: UUID,
) -> AuthoringDraftDetailRead:
    """Create or resume a private fork draft from an execution-authorized task."""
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
    if path == "task.toml" and APP_SELECTION_BASE_MARKER in body.content:
        raise AuthoringValidationError(
            "task.toml contains reserved app-selection metadata; deselect apps first"
        )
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
    "/app-catalog/base-images",
    response_model=AppSelectionBaseImagesRead,
    responses=_READ_ERRORS,
    summary="List certified base images for the authoring app catalog",
)
async def list_app_selection_base_images(
    principal: CurrentUser,
    session: DbSession,
    origin: Annotated[ImageOrigin | None, Query()] = None,
) -> AppSelectionBaseImagesRead:
    del (
        principal
    )  # The dependency authenticates; certified platform metadata is shared.
    complete_contract = (
        sa.select(sa.func.count(sa.distinct(EnvironmentImageContractCheck.verb)))
        .where(
            EnvironmentImageContractCheck.image_id == EnvironmentImage.image_id,
            EnvironmentImageContractCheck.verb.in_(_REQUIRED_IMAGE_VERBS),
            EnvironmentImageContractCheck.status == ContractVerbStatus.OK,
            EnvironmentImageContractCheck.verb_path.is_not(None),
        )
        .correlate(EnvironmentImage)
        .scalar_subquery()
    )
    conditions = [
        EnvironmentImage.image_origin == ImageOrigin.PLATFORM,
        EnvironmentImage.contract_ok.is_(True),
        EnvironmentImage.resolved_digest.is_not(None),
        complete_contract == len(_REQUIRED_IMAGE_VERBS),
    ]
    if origin is not None:
        conditions.append(EnvironmentImage.image_origin == origin)
    images = list(
        await session.scalars(
            sa.select(EnvironmentImage)
            .where(*conditions)
            .order_by(EnvironmentImage.reference, EnvironmentImage.image_id)
        )
    )
    return AppSelectionBaseImagesRead(
        items=[
            AppSelectionBaseImageRead(
                image_id=image.image_id,
                reference=image.reference,
                origin=image.image_origin,
            )
            for image in images
        ]
    )


async def _certified_selection_base(
    session: DbSession, image_id: UUID
) -> tuple[EnvironmentImage, str, dict[str, str]]:
    image = await session.get(EnvironmentImage, image_id)
    if (
        image is None
        or image.image_origin is not ImageOrigin.PLATFORM
        or image.contract_ok is not True
    ):
        raise AuthoringValidationError("base image is not certified for app selection")
    resolved_digest = image.resolved_digest
    if resolved_digest is None:
        raise AuthoringValidationError("base image is not certified for app selection")
    checks = list(
        await session.scalars(
            sa.select(EnvironmentImageContractCheck).where(
                EnvironmentImageContractCheck.image_id == image.image_id
            )
        )
    )
    paths = {
        check.verb: check.verb_path
        for check in checks
        if check.status is ContractVerbStatus.OK and check.verb_path is not None
    }
    if not paths.keys() >= _REQUIRED_IMAGE_VERBS:
        raise AuthoringValidationError(
            "base image does not expose the complete five-verb contract"
        )
    return image, resolved_digest, paths


async def _verified_selection_items(
    session: DbSession,
    app_ids: list[UUID],
    *,
    wire_state_dumps: bool,
) -> tuple[AppSelectionItem, ...]:
    if len(set(app_ids)) != len(app_ids):
        raise AuthoringValidationError("an app is selected twice")
    if not app_ids:
        return ()
    apps = list(
        await session.scalars(
            sa.select(CatalogApp).where(
                CatalogApp.app_id.in_(app_ids),
                CatalogApp.review_state == SecurityReviewState.APPROVED,
            )
        )
    )
    if len(apps) != len(app_ids):
        raise AuthoringValidationError("one or more selected apps are unavailable")

    requires_secret = await session.scalar(
        sa.select(sa.literal(True)).where(
            sa.exists().where(
                CatalogAppCredential.app_id.in_(app_ids),
                CatalogAppCredential.required.is_(True),
            )
        )
    )
    if requires_secret:
        raise AuthoringActionRefused(
            "apps requiring credentials cannot be selected yet",
            code="required_app_credentials_unsupported",
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )

    components = list(
        await session.scalars(
            sa.select(RegistryComponent).where(
                RegistryComponent.app_id.in_(app_ids),
                RegistryComponent.kind == ComponentKind.CATALOG_APP,
                RegistryComponent.review_state == SecurityReviewState.APPROVED,
                RegistryComponent.superseded_by_component_id.is_(None),
            )
        )
    )
    items: list[AppSelectionItem] = []
    for app in sorted(apps, key=lambda row: row.slug):
        matches = [
            component
            for component in components
            if component.app_id == app.app_id
            and component.name == app.slug
            and component.version == app.version
        ]
        if len(matches) != 1:
            raise AuthoringValidationError(
                "selected app has no unique approved catalog component"
            )
        if app.transport is not McpTransport.STDIO:
            raise AuthoringValidationError(
                "only stdio catalog apps are selector-ready in this release"
            )
        try:
            items.append(
                AppSelectionItem.from_catalog(
                    slug=app.slug,
                    version=app.version,
                    component_root=_APP_CATALOG_ROOT / app.slug,
                    component_digest=matches[0].digest,
                    state_dump_command=(
                        app.state_dump_command
                        if wire_state_dumps and app.is_stateful
                        else None
                    ),
                    state_dump_path=(
                        app.state_dump_path
                        if wire_state_dumps and app.is_stateful
                        else None
                    ),
                )
            )
        except ValueError as exc:
            raise AuthoringValidationError(str(exc)) from exc
    return tuple(items)


async def _enqueue_image_build_once(
    session: DbSession,
    *,
    spec: ImageBuildSpec,
    submitted_by: str,
    lane_refusal: Callable[[str], str | None],
) -> None:
    existing = await session.scalar(
        sa.select(sa.literal(True)).where(
            sa.exists().where(
                JobSubmission.kind == "image_build",
                JobSubmission.status.in_((RunStatus.PENDING, RunStatus.RUNNING)),
                JobSubmission.harbor_job_config["spec_digest"].as_string()
                == spec.spec_digest,
            )
        )
    )
    if existing:
        return
    if refusal := lane_refusal("docker"):
        raise AuthoringActionRefused(
            refusal, code="lane_refused", status_code=status.HTTP_409_CONFLICT
        )
    session.add(
        JobSubmission(
            kind="image_build",
            submitted_by=submitted_by,
            status=RunStatus.PENDING,
            environment="docker",
            harbor_job_config={
                "image_build_spec_id": str(spec.spec_id),
                "spec_digest": spec.spec_digest,
            },
            max_attempts=3,
        )
    )
    await session.flush()


@router.put(
    "/drafts/{draft_id}/apps",
    response_model=DraftAppSelectionRead,
    status_code=status.HTTP_202_ACCEPTED,
    responses=_ERROR_RESPONSES,
    summary="Replace a draft's catalog app selection atomically",
)
async def replace_draft_app_selection(
    body: DraftAppSelectionRequest,
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    services: CoreServices,
    draft_id: UUID,
) -> DraftAppSelectionRead:
    visible = await get_draft(session, principal, draft_id, for_update=True)
    if visible.current_revision_id != body.expected_revision_id:
        raise AuthoringConflict(
            "draft changed since it was read; reload before selecting apps",
            current_revision_id=visible.current_revision_id,
        )
    base_image, base_digest, verbs = await _certified_selection_base(
        session, body.base_image_id
    )
    items = await _verified_selection_items(
        session,
        body.app_ids,
        wire_state_dumps=body.wire_state_dumps,
    )
    current_file = await read_draft_file(
        session, storage, principal, draft_id, "task.toml"
    )

    if not items:
        try:
            current_bytes = current_file.content.encode("utf-8")
            has_inverse = any(
                line.startswith(APP_SELECTION_BASE_MARKER)
                for line in current_file.content.splitlines()
            )
            if not has_inverse and task_toml_app_slugs(current_file.content):
                raise ValueError(
                    "cannot deselect apps because inverse metadata is missing"
                )
            restored = restore_app_selection_base(current_bytes)
            content = restored.decode("utf-8")
        except (UnicodeDecodeError, ValueError) as exc:
            raise AuthoringValidationError(str(exc)) from exc
        updated = await write_draft_file(
            session,
            storage,
            principal,
            draft_id,
            "task.toml",
            content,
            expected_revision=visible.current_revision_id,
        )
        return DraftAppSelectionRead(
            draft=_draft_response(updated),
            selection=AppSelectionRead(app_slugs=[]),
            build=AppSelectionBuildRead(
                status="ready",
                spec_digest=None,
                image=base_image.reference,
                error=None,
            ),
        )

    selection_base = AppSelectionBase(
        reference=base_image.reference,
        digest=base_digest,
        stage=verbs["stage"],
        mcp=verbs["mcp"],
        collect=verbs["collect"],
        advertised_mcp_names=(),
    )
    try:
        plan = plan_app_selection(
            current_file.content.encode("utf-8"), selection_base, items
        )
    except ValueError as exc:
        raise AuthoringValidationError(str(exc)) from exc
    updated = await write_draft_file(
        session,
        storage,
        principal,
        draft_id,
        "task.toml",
        plan.task_toml.decode("utf-8"),
        expected_revision=visible.current_revision_id,
    )

    await session.execute(
        sa.text(
            "SELECT pg_advisory_xact_lock(hashtextextended(:digest, 0))"
        ).bindparams(digest=plan.build_spec.digest)
    )
    spec_id = await record_composition(
        session,
        ComposeResult(spec=plan.build_spec),
        author_id=principal.user_id,
    )
    spec = await session.get(ImageBuildSpec, spec_id)
    if spec is None:  # pragma: no cover - record_composition flushed this row
        raise RuntimeError("image build spec was not persisted")
    if spec.status is ImageBuildStatus.PENDING:
        await _enqueue_image_build_once(
            session,
            spec=spec,
            submitted_by=principal.user_id,
            lane_refusal=services.settings.runner.lane_refusal,
        )
    build_status: Literal["ready", "pending", "failed"]
    if spec.status is ImageBuildStatus.BUILT:
        build_status = "ready"
    elif spec.status is ImageBuildStatus.FAILED:
        build_status = "failed"
    elif spec.status is ImageBuildStatus.PENDING:
        build_status = "pending"
    else:  # pragma: no cover - database enum and Python enum are closed together
        raise RuntimeError(f"unsupported image build status: {spec.status}")
    return DraftAppSelectionRead(
        draft=_draft_response(updated),
        selection=AppSelectionRead(app_slugs=list(plan.app_slugs)),
        build=AppSelectionBuildRead(
            status=build_status,
            spec_digest=spec.spec_digest,
            image=spec.tag,
            error=spec.build_error,
        ),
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
    responses=_NEW_DRAFT_ERRORS,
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
    task = await save_private_version(
        session,
        storage,
        principal,
        draft_id,
        expected_revision_id=body.expected_revision_id,
    )
    await session.commit()
    (read,) = await task_reads(session, [task], principal=principal)
    return read
