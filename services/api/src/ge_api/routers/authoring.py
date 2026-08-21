from __future__ import annotations

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Query

from ge_api.authoring_schemas import (
    AuthenticationErrorRead,
    AuthoringDraftRead,
    AuthoringErrorRead,
    AuthoringFileRead,
    AuthoringFileWrite,
    AuthoringRevisionRead,
    AuthoringTreeEntryRead,
    AuthoringTreeRead,
    NewAuthoringDraftCreate,
)
from ge_api.deps import Contributor, CurrentUser, DbSession, Storage
from ge_api.services.authoring import (
    AuthoringDraft,
    create_or_resume_draft,
    create_or_resume_new_draft,
    list_draft_tree,
    read_draft_file,
    write_draft_file,
)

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


def _draft_response(draft: AuthoringDraft) -> AuthoringDraftRead:
    return AuthoringDraftRead(
        draft_id=draft.draft_id,
        base_task_id=draft.base_task_id,
        org=draft.org,
        name=draft.name,
        current=AuthoringRevisionRead(
            revision_id=draft.current_revision_id,
            sequence=draft.sequence,
            manifest_digest=draft.manifest_digest,
            harbor_digest=draft.harbor_digest,
        ),
    )


@router.post(
    "/drafts",
    response_model=AuthoringDraftRead,
    responses=_NEW_DRAFT_ERRORS,
    summary="Create or resume a new task authoring draft",
)
async def create_new_authoring_draft(
    body: NewAuthoringDraftCreate,
    principal: Contributor,
    session: DbSession,
    storage: Storage,
) -> AuthoringDraftRead:
    return _draft_response(
        await create_or_resume_new_draft(
            session,
            storage,
            principal,
            org=body.org,
            name=body.name,
            description=body.description,
        )
    )


@router.post(
    "/tasks/{task_id}/drafts",
    response_model=AuthoringDraftRead,
    responses=_ERROR_RESPONSES,
    summary="Create or resume an authoring draft",
)
async def create_authoring_draft(
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    task_id: UUID,
) -> AuthoringDraftRead:
    return _draft_response(
        await create_or_resume_draft(session, storage, principal, task_id)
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
