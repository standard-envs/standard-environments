"""Authenticated no-store human-review commands nested under existing run groups."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.deps import (
    CoreServices,
    CurrentUser,
    DbSession,
    LaneOutputs,
    OriginalArtifactStorage,
    Storage,
    get_core_settings,
    get_session,
)
from ge_api.human_review_schemas import HumanReviewRead, HumanReviewSave
from ge_api.services.human_review_delivery import (
    EncodedReviewJSON,
    HumanReviewJSONResponse,
)
from ge_api.services.human_reviews import (
    HumanReviewConflict,
    HumanReviewNotFound,
    HumanReviewReadOnly,
    export_human_review,
    open_human_review,
    prepare_human_review,
    read_group_human_reviews,
    read_human_review,
    read_human_review_document,
    read_human_review_history,
    save_human_review,
)
from ge_core.config import Settings
from ge_core.ports.identity import Principal
from ge_core.ports.secrets import SecretStore
from ge_core.ports.storage import ObjectStorage

router = APIRouter(prefix="/run-groups", tags=["human-review"])
_DocumentSession = Annotated[AsyncSession, Depends(get_session, scope="request")]
_ReadSettings = Annotated[Settings, Depends(get_core_settings)]


@contextmanager
def _refusals() -> Iterator[None]:
    """Translate access failures without exposing foreign presentations."""
    try:
        yield
    except HumanReviewNotFound as exc:
        raise HTTPException(
            status_code=404,
            detail=str(exc),
            headers={"Cache-Control": "private, no-store"},
        ) from exc
    except HumanReviewReadOnly as exc:
        raise HTTPException(
            status_code=403,
            detail=str(exc),
            headers={"Cache-Control": "private, no-store"},
        ) from exc
    except HumanReviewConflict as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc),
            headers={"Cache-Control": "private, no-store"},
        ) from exc


def _private(response: Response, result: HumanReviewRead | None = None) -> None:
    """Prevent shared caches and expose the revision as an opaque HTTP validator."""
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Vary"] = "Authorization, Cookie"
    response.headers["X-Content-Type-Options"] = "nosniff"
    if result is not None:
        response.headers["ETag"] = f'"{result.revision}"'


def _document_response(
    session: AsyncSession,
    principal: Principal,
    group_id: UUID,
    task_id: UUID,
    candidate_id: UUID,
    document: str,
    storage: ObjectStorage,
    data_dir: Path,
    secrets: SecretStore,
) -> HumanReviewJSONResponse:
    """Defer owned work until ASGI execution beneath the full delivery boundary."""

    @asynccontextmanager
    async def content() -> AsyncIterator[EncodedReviewJSON]:
        """Translate pre-delivery refusals while retaining the request session."""
        with _refusals():
            async with read_human_review_document(
                session,
                principal,
                group_id,
                task_id,
                candidate_id,
                document,
                storage,
                data_dir=data_dir,
                secrets=secrets,
            ) as encoded:
                yield encoded

    response = HumanReviewJSONResponse(content)
    _private(response)
    return response


@router.get("/{group_id}/human-review")
async def group_human_reviews(
    group_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    response: Response,
) -> dict[str, Any]:
    """Read task capability/readiness in one group-scoped request."""
    with _refusals():
        result = await read_group_human_reviews(session, principal, group_id)
    _private(response)
    return result


@router.get("/{group_id}/human-review/{task_id}", response_model=HumanReviewRead)
async def human_review(
    group_id: UUID,
    task_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    response: Response,
    services: CoreServices,
) -> HumanReviewRead:
    """Read this caller's frozen task presentation without preparing artifacts."""
    with _refusals():
        result = await read_human_review(
            session, principal, group_id, task_id, secrets=services.secrets
        )
    _private(response, result)
    return result


@router.post(
    "/{group_id}/human-review/{task_id}/prepare", response_model=HumanReviewRead
)
async def prepare_review(
    group_id: UUID,
    task_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    response: Response,
    storage: Storage,
    original_storage: OriginalArtifactStorage,
    lane_output_storage: LaneOutputs,
    services: CoreServices,
) -> HumanReviewRead:
    """Idempotently freeze one complete task comparison from retained evidence."""
    with _refusals():
        result = await prepare_human_review(
            session,
            principal,
            group_id,
            task_id,
            storage,
            original_storage=original_storage,
            lane_output_storage=lane_output_storage,
            secrets=services.secrets,
        )
    _private(response, result)
    return result


@router.post("/{group_id}/human-review/{task_id}/open", response_model=HumanReviewRead)
async def open_review(
    group_id: UUID,
    task_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    response: Response,
    services: CoreServices,
) -> HumanReviewRead:
    """Open or reuse the caller's one randomly labelled presentation."""
    with _refusals():
        result = await open_human_review(
            session, principal, group_id, task_id, secret_store=services.secrets
        )
    _private(response, result)
    return result


@router.put(
    "/{group_id}/human-review/{task_id}/decision", response_model=HumanReviewRead
)
async def save_review(
    group_id: UUID,
    task_id: UUID,
    body: HumanReviewSave,
    principal: CurrentUser,
    session: DbSession,
    response: Response,
    services: CoreServices,
) -> HumanReviewRead:
    """Save only the authenticated caller's personal categorical revision."""
    with _refusals():
        result = await save_human_review(
            session, principal, group_id, task_id, body, secret_store=services.secrets
        )
    _private(response, result)
    return result


@router.get(
    "/{group_id}/human-review/{task_id}/candidates/{candidate_id}/documents/{document}",
    response_model=dict[str, Any],
)
async def review_document(
    group_id: UUID,
    task_id: UUID,
    candidate_id: UUID,
    document: Literal["original", "revised", "redline"],
    principal: CurrentUser,
    session: _DocumentSession,
    storage: Storage,
    settings: _ReadSettings,
    services: CoreServices,
) -> Response:
    """Return complete safe srcdoc JSON for an opaque-origin sandboxed iframe."""
    return _document_response(
        session,
        principal,
        group_id,
        task_id,
        candidate_id,
        document,
        storage,
        settings.data_dir,
        services.secrets,
    )


@router.get(
    "/{group_id}/human-review/{task_id}/reveal",
    operation_id="revealHumanReview",
    response_model=dict[str, Any],
)
@router.get(
    "/{group_id}/human-review/{task_id}/export",
    operation_id="exportHumanReview",
    response_model=dict[str, Any],
)
async def reveal_review(
    group_id: UUID,
    task_id: UUID,
    principal: CurrentUser,
    session: _DocumentSession,
    settings: _ReadSettings,
    services: CoreServices,
    collection_id: UUID | None = None,
) -> Response:
    """Reveal/export the caller's history with frozen execution identities."""

    @asynccontextmanager
    async def content() -> AsyncIterator[EncodedReviewJSON]:
        """Translate refusals while retaining export and session ownership."""
        with _refusals():
            async with export_human_review(
                session,
                principal,
                group_id,
                task_id,
                data_dir=settings.data_dir,
                collection_id=collection_id,
                secrets=services.secrets,
            ) as encoded:
                yield encoded

    response = HumanReviewJSONResponse(content)
    _private(response)
    return response


@router.get(
    "/{group_id}/human-review/{task_id}/candidates/{candidate_id}/evidence",
    response_model=dict[str, Any],
)
async def review_evidence(
    group_id: UUID,
    task_id: UUID,
    candidate_id: UUID,
    principal: CurrentUser,
    session: _DocumentSession,
    storage: Storage,
    settings: _ReadSettings,
    services: CoreServices,
) -> Response:
    """Read scrubbed explanations and provenance after a saved outcome."""
    return _document_response(
        session,
        principal,
        group_id,
        task_id,
        candidate_id,
        "evidence",
        storage,
        settings.data_dir,
        services.secrets,
    )


@router.get("/{group_id}/human-review/{task_id}/history")
async def review_history(
    group_id: UUID,
    task_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    response: Response,
) -> dict[str, Any]:
    """Read this caller's earlier presentations and saved categorical decisions."""
    with _refusals():
        result = await read_human_review_history(session, principal, group_id, task_id)
    _private(response)
    return result
