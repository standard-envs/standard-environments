"""Completed benchmark rounds by their stored id, and their published analyses."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Annotated
from uuid import UUID

import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Query, Request, status

from ge_api.db.tables import CompletedRound, RoundAnalysis, User
from ge_api.deps import (
    Contributor,
    CoreServices,
    CurrentUser,
    DbSession,
    Storage,
    UploadSlot,
)
from ge_api.schemas import (
    CompletedRoundRead,
    RoundAnalysisDetailRead,
    RoundAnalysisRead,
    TaskFileRead,
    TaskTreeEntryRead,
)
from ge_api.services.bundle_stream import UploadRefused
from ge_api.services.completed_rounds import round_members
from ge_api.services.dataset_leaderboard import contributor_label
from ge_api.services.round_analyses import (
    ENTRY_FILE,
    MAX_ANALYSIS_UNPACKED_BYTES,
    AnalysisRefused,
    list_round_analyses,
    read_analysis_file,
    read_analysis_tree,
    store_round_analysis,
)
from ge_api.services.task_tree import (
    TaskFileNotFound,
    TaskFileTooLarge,
    TaskFileUnsupported,
    TaskTreeUnavailable,
)
from ge_core.storage_stream import TooLarge

router = APIRouter(prefix="/rounds", tags=["datasets"])
analyses_router = APIRouter(prefix="/round-analyses", tags=["datasets"])

#: A packed report compresses well; this bounds the wire before the body ends.
MAX_ANALYSIS_UPLOAD_BYTES = MAX_ANALYSIS_UNPACKED_BYTES


class _UploadTooLarge(ValueError):
    """The request body passed `MAX_ANALYSIS_UPLOAD_BYTES`."""


async def _round(session: DbSession, round_id: UUID) -> CompletedRound:
    """The stored round, or 404."""
    found = await session.get(CompletedRound, round_id)
    if found is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"no round {round_id}"
        )
    return found


async def _author(session: DbSession, row: RoundAnalysis) -> str | None:
    """The publisher's display name, or None when unset or the user is gone."""
    if row.submitted_by is None:
        return None
    return await session.scalar(
        sa.select(User.display_name).where(User.user_id == row.submitted_by)
    )


def _analysis_read(
    row: RoundAnalysis, round_row: CompletedRound, name: str | None
) -> RoundAnalysisRead:
    """The wire form of one analysis, naming its author by `contributor_label`."""
    return RoundAnalysisRead(
        analysis_id=row.analysis_id,
        round_id=row.round_id,
        round_revision=row.round_revision,
        current_revision=round_row.revision,
        stale=row.round_revision < round_row.revision,
        membership_digest=row.membership_digest,
        file_count=row.file_count,
        unpacked_bytes=row.unpacked_bytes,
        producer=row.producer,
        model=row.model,
        # Only a contributor publishes, so a null publisher is a deleted account.
        author=contributor_label(name, attributed=True),
        created_at=row.created_at,
    )


@router.get(
    "/{round_id}",
    response_model=CompletedRoundRead,
    summary="A completed round's position, revision and member trials",
)
async def read_completed_round(
    principal: CurrentUser, session: DbSession, round_id: UUID
) -> CompletedRoundRead:
    """Signed-in callers only, and only the members whose job the caller may see: the
    members name jobs and run groups, which the public leaderboard does not show."""
    found = await _round(session, round_id)
    return CompletedRoundRead(
        round_id=found.round_id,
        dataset_id=found.dataset_id,
        config_digest=found.config_digest,
        round_pool=found.round_pool,
        round_number=found.round_number,
        revision=found.revision,
        membership_digest=found.membership_digest,
        completed_at=found.completed_at,
        incomplete_since=found.incomplete_since,
        registered_at=found.registered_at,
        members=await round_members(session, found, principal),
    )


@router.post(
    "/{round_id}/analyses",
    response_model=RoundAnalysisRead,
    status_code=status.HTTP_201_CREATED,
    openapi_extra={
        "requestBody": {
            "content": {
                "application/gzip": {"schema": {"type": "string", "format": "binary"}}
            },
            "required": True,
        }
    },
    summary="Publish an analysis of a completed round",
)
async def publish_round_analysis(
    principal: Contributor,
    session: DbSession,
    storage: Storage,
    request: Request,
    round_id: UUID,
    _slot: UploadSlot,
    services: CoreServices,
    producer: Annotated[str, Query(min_length=1, max_length=200)],
    model: Annotated[str | None, Query(min_length=1, max_length=200)] = None,
    revision: Annotated[int | None, Query(ge=1)] = None,
) -> RoundAnalysisRead:
    """The body is the report packed as `.tar.gz` with `SUMMARY.md` at its root;
    it is stored file by file in CAS as it arrives."""
    found = await _round(session, round_id)
    if revision is not None and revision > found.revision:
        # Refused before the body is read; the service checks again after it lands.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"round {round_id} has no revision {revision}",
        )
    # The default is the revision the upload started against, not one the registry
    # reaches while a minutes-long body streams.
    revision = found.revision if revision is None else revision
    try:
        row = await store_round_analysis(
            session,
            storage,
            round_id,
            _capped(request, MAX_ANALYSIS_UPLOAD_BYTES),
            producer=producer,
            model=model,
            revision=revision,
            submitted_by=principal.user_id,
            key_prefix=services.settings.identity.api_key_prefix,
        )
    except _UploadTooLarge as exc:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE, detail=str(exc)
        ) from exc
    except AnalysisRefused as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    except (UploadRefused, TooLarge) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc
    await session.commit()
    return _analysis_read(
        row, await _round(session, round_id), await _author(session, row)
    )


@router.get(
    "/{round_id}/analyses",
    response_model=list[RoundAnalysisRead],
    summary="A completed round's published analyses, newest first",
)
async def list_analyses(
    principal: CurrentUser,
    session: DbSession,
    round_id: UUID,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[RoundAnalysisRead]:
    """The newest *limit* analyses; every signed-in member reads every analysis, as
    they read the leaderboard."""
    found = await _round(session, round_id)
    return [
        _analysis_read(row, found, name)
        for row, name in await list_round_analyses(session, round_id, limit=limit)
    ]


async def _analysis(
    session: DbSession, analysis_id: UUID
) -> tuple[RoundAnalysis, CompletedRound]:
    """The analysis and its round, or 404."""
    row = await session.get(RoundAnalysis, analysis_id)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"no round analysis {analysis_id}",
        )
    return row, await _round(session, row.round_id)


@analyses_router.get(
    "/{analysis_id}",
    response_model=RoundAnalysisDetailRead,
    summary="One round analysis with its file tree",
)
async def read_round_analysis(
    principal: CurrentUser, session: DbSession, storage: Storage, analysis_id: UUID
) -> RoundAnalysisDetailRead:
    """The analysis, its round's position and every file it holds."""
    row, found = await _analysis(session, analysis_id)
    try:
        entries = await read_analysis_tree(storage, row)
    except TaskTreeUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    read = _analysis_read(row, found, await _author(session, row))
    return RoundAnalysisDetailRead(
        **read.model_dump(),
        dataset_id=found.dataset_id,
        config_digest=found.config_digest,
        round_number=found.round_number,
        entry_file=ENTRY_FILE,
        files=[TaskTreeEntryRead.model_validate(entry) for entry in entries],
    )


@analyses_router.get(
    "/{analysis_id}/files/content",
    response_model=TaskFileRead,
    summary="One text file of a round analysis",
)
async def read_round_analysis_file(
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    analysis_id: UUID,
    path: str,
) -> TaskFileRead:
    """One bounded, verified UTF-8 file of the analysis."""
    row, _ = await _analysis(session, analysis_id)
    try:
        found = await read_analysis_file(storage, row, path)
    except TaskFileNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except (TaskFileUnsupported, TaskFileTooLarge) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc
    except TaskTreeUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    return TaskFileRead.model_validate(found)


async def _capped(request: Request, max_bytes: int) -> AsyncIterator[bytes]:
    """The request body as it arrives, refused once it passes *max_bytes*."""
    seen = 0
    async for chunk in request.stream():
        seen += len(chunk)
        if seen > max_bytes:
            raise _UploadTooLarge(f"upload exceeds {max_bytes} bytes")
        yield chunk
