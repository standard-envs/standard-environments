"""Published analyses of a round, a run group or chosen jobs: upload, list and read."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Annotated
from uuid import UUID

import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Query, Request, status

from ge_api.analysis_targets import AnalysisStatus
from ge_api.db.tables import Analysis, AnalysisTarget, CompletedRound, RunGroup, User
from ge_api.deps import (
    ApiConfig,
    CoreServices,
    CurrentUser,
    DbSession,
    ModelCatalogs,
    Storage,
    UploadSlot,
)
from ge_api.schemas import (
    AnalysisDetailRead,
    AnalysisLaunchCreate,
    AnalysisLaunchOptionsRead,
    AnalysisRead,
    TaskFileRead,
    TaskTreeEntryRead,
)
from ge_api.services.analyses import (
    ENTRY_FILE,
    MAX_ANALYSIS_UNPACKED_BYTES,
    AnalysisFacts,
    AnalysisRefused,
    AnalysisTargetMissing,
    AnalysisTargetSpec,
    analysis_facts,
    list_analyses,
    read_analysis_file,
    read_analysis_tree,
    resolve_target,
    store_analysis,
    target_spec,
)
from ge_api.services.analysis_launch import (
    AnalysisLaunchRefused,
    analysis_lane,
    launch_analysis,
    launch_options,
)
from ge_api.services.bundle_stream import UploadRefused
from ge_api.services.dataset_leaderboard import contributor_label
from ge_api.services.task_tree import (
    TaskFileNotFound,
    TaskFileTooLarge,
    TaskFileUnsupported,
    TaskTreeUnavailable,
)
from ge_core.ports.identity import Principal, Role
from ge_core.storage_stream import TooLarge

router = APIRouter(prefix="/analyses", tags=["datasets"])
#: The detail and file routes under their first name, kept for readers of #783.
legacy_router = APIRouter(prefix="/round-analyses", tags=["datasets"])

#: A packed report compresses well; this bounds the wire before the body ends.
MAX_ANALYSIS_UPLOAD_BYTES = MAX_ANALYSIS_UNPACKED_BYTES

_GZIP_BODY = {
    "requestBody": {
        "content": {
            "application/gzip": {"schema": {"type": "string", "format": "binary"}}
        },
        "required": True,
    }
}

RoundQuery = Annotated[UUID | None, Query(description="A completed round")]
GroupQuery = Annotated[UUID | None, Query(description="A run group")]
JobQuery = Annotated[list[UUID] | None, Query(alias="job_id", description="Jobs")]
LaunchQuery = Annotated[
    UUID | None,
    Query(description="The caller's queued in-app analysis this report fills."),
]


class _UploadTooLarge(ValueError):
    """The request body passed `MAX_ANALYSIS_UPLOAD_BYTES`."""


def _spec(
    round_id: UUID | None, group_id: UUID | None, job_ids: list[UUID] | None
) -> AnalysisTargetSpec:
    """The one target the query names, or 422."""
    try:
        return target_spec(round_id=round_id, group_id=group_id, job_ids=job_ids or [])
    except AnalysisRefused as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc


async def _target(
    session: DbSession,
    spec: AnalysisTargetSpec,
    principal: Principal,
    *,
    finished_only: bool = False,
) -> CompletedRound | RunGroup | list:
    """The target's rows, or the 404 its own route gives a caller who cannot read it."""
    try:
        return await resolve_target(
            session, spec, principal, finished_only=finished_only
        )
    except AnalysisTargetMissing as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except AnalysisRefused as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc


async def _author(session: DbSession, row: Analysis) -> str | None:
    """The publisher's display name, or None when unset or the user is gone."""
    if row.submitted_by is None:
        return None
    return await session.scalar(
        sa.select(User.display_name).where(User.user_id == row.submitted_by)
    )


#: What a reader other than the launcher sees of a failed launch: the job's own error
#: can name machine details, and a round analysis is open to everyone signed in.
FAILED_FOR_OTHERS = "the analysis job failed"


def _error(row: Analysis, facts: AnalysisFacts) -> str | None:
    """Why a launch failed; others than its launcher or an admin read a stock line."""
    error = row.error or (
        (facts.ended[row.analysis_id] or "the job ended without a report")
        if row.analysis_id in facts.ended
        else None
    )
    if error is None or row.analysis_id in facts.own_errors:
        return error
    return FAILED_FOR_OTHERS


def analysis_read(
    row: Analysis, name: str | None, facts: AnalysisFacts
) -> AnalysisRead:
    """The wire form of one analysis, naming its author by `contributor_label`."""
    current = facts.current_revisions.get(row.round_id) if row.round_id else None
    return AnalysisRead(
        analysis_id=row.analysis_id,
        target_kind=AnalysisTarget(row.target_kind),
        round_id=row.round_id,
        round_revision=row.round_revision,
        current_revision=current,
        stale=current is not None
        and row.round_revision is not None
        and row.round_revision < current,
        membership_digest=row.membership_digest,
        group_id=row.group_id,
        job_ids=facts.job_ids.get(row.analysis_id, []),
        file_count=row.file_count,
        unpacked_bytes=row.unpacked_bytes,
        # A job that ended without filling it, by any path, reads as failed.
        status=(
            AnalysisStatus.FAILED
            if row.analysis_id in facts.ended
            else AnalysisStatus(row.status)
        ),
        job_id=row.job_id,
        agent=row.agent,
        error=_error(row, facts),
        producer=row.producer,
        model=row.model,
        # A null publisher is a deleted account.
        author=contributor_label(name, attributed=True),
        created_at=row.created_at,
    )


async def publish(
    principal: Principal,
    session: DbSession,
    storage: Storage,
    request: Request,
    spec: AnalysisTargetSpec,
    *,
    producer: str,
    model: str | None,
    revision: int | None,
    launch: UUID | None = None,
) -> AnalysisRead:
    """Check the target before the body is read, stream it into CAS, record it."""
    if spec.kind is AnalysisTarget.ROUND and not (
        principal.is_admin or principal.role is Role.CONTRIBUTOR
    ):
        # A round's leaderboard is public to members, so only a contributor adds to it.
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="publishing a round analysis requires the contributor role",
        )
    # No per-owner retention quota (Codex security, PR 814): bundles and skill overlays,
    # the other private uploads, carry the same per-upload cap and upload slots and no
    # quota either; a byte or count budget for user uploads would be one rule for all of
    # them, a structural change for the principal, not a one-route refusal here.
    target = await _target(session, spec, principal, finished_only=True)
    if isinstance(target, CompletedRound):
        if revision is not None and revision > target.revision:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"round {target.round_id} has no revision {revision}",
            )
        # The default is the revision the upload started against, not one the
        # registry reaches while a minutes-long body streams.
        revision = target.revision if revision is None else revision
    try:
        row = await store_analysis(
            session,
            storage,
            spec,
            _capped(request, MAX_ANALYSIS_UPLOAD_BYTES),
            principal=principal,
            producer=producer,
            model=model,
            revision=revision,
            launch=launch,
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
    facts = await analysis_facts(session, [row], principal)
    return analysis_read(row, await _author(session, row), facts)


async def readable_analyses(
    session: DbSession,
    spec: AnalysisTargetSpec,
    principal: Principal,
    limit: int,
    *,
    ready_only: bool = False,
) -> list[AnalysisRead]:
    """The target's newest analyses the caller may read, newest first; *ready_only*
    leaves out launches that have no report."""
    await _target(session, spec, principal)
    listed = await list_analyses(
        session, spec, principal, limit=limit, ready_only=ready_only
    )
    facts = await analysis_facts(session, [row for row, _ in listed], principal)
    return [
        analysis_read(row, name, facts)
        for row, name in listed
        if row.analysis_id in facts.readable
    ]


@router.post(
    "",
    response_model=AnalysisRead,
    status_code=status.HTTP_201_CREATED,
    openapi_extra=_GZIP_BODY,
    summary="Publish an analysis of a round, a run group or chosen jobs",
)
async def publish_analysis(
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    request: Request,
    _slot: UploadSlot,
    producer: Annotated[str, Query(min_length=1, max_length=200)],
    round_id: RoundQuery = None,
    group_id: GroupQuery = None,
    job_ids: JobQuery = None,
    model: Annotated[str | None, Query(min_length=1, max_length=200)] = None,
    revision: Annotated[int | None, Query(ge=1)] = None,
    launch: LaunchQuery = None,
) -> AnalysisRead:
    """The body is the report packed as `.tar.gz` with `SUMMARY.md` at its root.
    Name exactly one target; a run group or job must be one the caller may read."""
    if revision is not None and round_id is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="revision names a round's revision; a run group or jobs have none",
        )
    return await publish(
        principal,
        session,
        storage,
        request,
        _spec(round_id, group_id, job_ids),
        producer=producer,
        model=model,
        revision=revision,
        launch=launch,
    )


@router.get(
    "",
    response_model=list[AnalysisRead],
    summary="A target's published analyses, newest first",
)
async def list_target_analyses(
    principal: CurrentUser,
    session: DbSession,
    round_id: RoundQuery = None,
    group_id: GroupQuery = None,
    job_ids: JobQuery = None,
    # No cursor past 200 (Codex, PR 814, shown edge-case): nothing caps a target's
    # analyses, but each is a manual upload or launch, so reaching 200 is unlikely.
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[AnalysisRead]:
    """The newest *limit* analyses of one target; for jobs, every analysis that read
    any of them, and only those the caller may read."""
    spec = _spec(round_id, group_id, job_ids)
    return await readable_analyses(session, spec, principal, limit)


@router.get(
    "/launch-options",
    response_model=AnalysisLaunchOptionsRead,
    summary="The harnesses an in-app analysis may run on, or why none can",
)
async def get_analysis_launch_options(
    _principal: CurrentUser, session: DbSession, services: CoreServices
) -> AnalysisLaunchOptionsRead:
    """Guidance for the Analyze control; `POST /analyses/launch` re-checks it all."""
    options = await launch_options(session, services.settings)
    _, lane_refusal = analysis_lane(services.settings.runner)
    refusal = options.refusal or lane_refusal
    return AnalysisLaunchOptionsRead(
        agents=list(options.agents),
        plugin_version=options.version,
        runnable=refusal is None,
        blocked_reason=refusal,
    )


@router.post(
    "/launch",
    response_model=AnalysisRead,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Run the analysis plugin in the app on one target",
)
async def launch_target_analysis(
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    services: CoreServices,
    catalogs: ModelCatalogs,
    api_settings: ApiConfig,
    body: AnalysisLaunchCreate,
) -> AnalysisRead:
    """Queue a `ge_analyze` job on the default lane; the analysis is `queued` until
    the job publishes its report, and `failed` if it ends without one."""
    spec = _spec(body.round_id, body.group_id, body.job_ids)
    lane, lane_refusal = analysis_lane(services.settings.runner)
    if lane_refusal:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=lane_refusal)
    try:
        row = await launch_analysis(
            session,
            storage,
            services.settings,
            spec,
            principal,
            agent=body.agent,
            model=body.model,
            credential_id=body.credential_id,
            environment=lane,
            catalogs=catalogs,
            model_catalogs=api_settings.credential_model_catalogs,
        )
    except AnalysisTargetMissing as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AnalysisLaunchRefused as exc:
        code = 403 if exc.code == "forbidden" else 409
        raise HTTPException(
            status_code=code, detail={"code": exc.code, "message": str(exc)}
        ) from exc
    await session.commit()
    facts = await analysis_facts(session, [row], principal)
    return analysis_read(row, await _author(session, row), facts)


async def _analysis(
    session: DbSession, analysis_id: UUID, principal: Principal
) -> tuple[Analysis, AnalysisFacts]:
    """The analysis and its facts, or 404 when it is gone or not the caller's."""
    row = await session.get(Analysis, analysis_id)
    facts = await analysis_facts(session, [row] if row else [], principal)
    if row is None or row.analysis_id not in facts.readable:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"no analysis {analysis_id}",
        )
    return row, facts


@router.get(
    "/{analysis_id}",
    response_model=AnalysisDetailRead,
    summary="One analysis with its file tree",
)
@legacy_router.get(
    "/{analysis_id}",
    response_model=AnalysisDetailRead,
    name="read_round_analysis",
    summary="One analysis with its file tree (first name of /analyses/{id})",
)
async def read_analysis(
    principal: CurrentUser, session: DbSession, storage: Storage, analysis_id: UUID
) -> AnalysisDetailRead:
    """The analysis, its target's benchmark and every file it holds."""
    row, facts = await _analysis(session, analysis_id, principal)
    try:
        entries = await read_analysis_tree(storage, row)
    except TaskTreeUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    read = analysis_read(row, await _author(session, row), facts)
    found_round = (
        await session.get(CompletedRound, row.round_id) if row.round_id else None
    )
    group = await session.get(RunGroup, row.group_id) if row.group_id else None
    return AnalysisDetailRead(
        **read.model_dump(),
        dataset_id=(
            found_round.dataset_id
            if found_round
            else group.dataset_id
            if group
            else None
        ),
        custom_benchmark_id=group.custom_benchmark_id if group else None,
        config_digest=found_round.config_digest if found_round else None,
        round_number=found_round.round_number if found_round else None,
        entry_file=ENTRY_FILE,
        files=[TaskTreeEntryRead.model_validate(entry) for entry in entries],
    )


@router.get(
    "/{analysis_id}/files/content",
    response_model=TaskFileRead,
    summary="One text file of an analysis",
)
@legacy_router.get(
    "/{analysis_id}/files/content",
    response_model=TaskFileRead,
    name="read_round_analysis_file",
    summary="One text file of an analysis (first name of /analyses/{id}/files/content)",
)
async def read_analysis_content(
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    analysis_id: UUID,
    path: str,
) -> TaskFileRead:
    """One bounded, verified UTF-8 file of the analysis."""
    row, _ = await _analysis(session, analysis_id, principal)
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
