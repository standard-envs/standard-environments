"""Published analyses of a round, a run group or chosen jobs: upload, list and read."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import datetime
from typing import Annotated
from uuid import UUID

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel

from ge_api.analysis_targets import ANALYZE_PLUGIN, AnalysisStatus
from ge_api.comparison_limits import comparison_admission_slots
from ge_api.db.tables import Analysis, AnalysisTarget, CompletedRound, RunGroup, User
from ge_api.deps import (
    Admin,
    ApiConfig,
    CoreServices,
    CurrentUser,
    DbSession,
    ModelCatalogs,
    Storage,
    UploadSlot,
    WorkflowCanceller,
    WorkflowCancellerDep,
    WorkflowWakerDep,
    analysis_delete_slot,
)
from ge_api.plugin_run_files import PluginRunFiles
from ge_api.schemas import (
    AnalysisDetailRead,
    AnalysisFileRead,
    AnalysisFilesPage,
    AnalysisJobsRead,
    AnalysisRead,
    DeletionConfirm,
    PluginLaunchOptionsRead,
    PluginRunLaunch,
    TaskFileRead,
)
from ge_api.services.analyses import (
    ENTRY_FILE,
    MAX_ANALYSIS_JOBS,
    AnalysisFacts,
    AnalysisRefused,
    AnalysisTargetMissing,
    AnalysisTargetSpec,
    analysis_facts,
    analysis_file_page,
    list_analyses,
    may_read_analysis_file,
    may_read_analysis_metrics,
    read_analysis_file,
    readable_history_jobs,
    resolve_target,
    store_analysis,
    target_spec,
)
from ge_api.services.analysis_deletion import delete_analysis, preview_analysis_deletion
from ge_api.services.analysis_target_context import jobs_target_context
from ge_api.services.bundle_stream import UploadRefused
from ge_api.services.custom_benchmarks import CustomBenchmarkNotFound, load_owned
from ge_api.services.dataset_leaderboard import contributor_label
from ge_api.services.dataset_reads import publication_exists
from ge_api.services.plugin_runs import (
    BALANCE_EXHAUSTED,
    PluginRunRefused,
    cancel_plugin_run,
    launch_options,
    launch_plugin_run,
)
from ge_api.services.task_tree import (
    TaskFileNotFound,
    TaskFileTooLarge,
    TaskFileUnsupported,
    TaskTreeUnavailable,
)
from ge_core.bundle import MAX_BUNDLE_DECOMPRESSED_BYTES
from ge_core.ports.identity import Principal, Role
from ge_core.run_plugins import plugin_run_workflow_id
from ge_core.storage_stream import TooLarge

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/analyses", tags=["datasets"])
#: The detail and file routes under their first name, kept for readers of #783.
legacy_router = APIRouter(prefix="/round-analyses", tags=["datasets"])

#: A packed report compresses well; this bounds the wire before the body ends.
# Review (PR 1139), shown invalid: the principal removed the report size limit on
# 2026-10-21, and `_capped` streams the body into CAS without holding it, so the
# shared bundle limit is the bound a report keeps; it is not raised past it.
MAX_ANALYSIS_UPLOAD_BYTES = MAX_BUNDLE_DECOMPRESSED_BYTES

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
DatasetQuery = Annotated[UUID | None, Query(description="A published dataset")]
CustomBenchmarkQuery = Annotated[UUID | None, Query(description="A custom benchmark")]
CursorQuery = Annotated[
    str | None,
    Query(description="Cursor '<created_at>|<analysis_id>' from a previous page"),
]


def _parse_cursor(raw: str | None) -> tuple[datetime, UUID] | None:
    """Parse an opaque '<iso-timestamp>|<uuid>' keyset cursor, or raise 422."""
    if raw is None:
        return None
    stamp, sep, raw_id = raw.partition("|")
    if not sep:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="cursor must be '<created_at>|<analysis_id>'",
        )
    try:
        created_at = datetime.fromisoformat(stamp)
        analysis_id = UUID(raw_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="cursor must be '<created_at>|<analysis_id>'",
        ) from exc
    if created_at.tzinfo is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="cursor timestamp must include a timezone offset",
        )
    return created_at, analysis_id


async def _require_benchmark_read(
    session: DbSession,
    principal: Principal,
    *,
    dataset_id: UUID | None,
    custom_benchmark_id: UUID | None,
) -> None:
    """Enforce the benchmark's own read gate before any report lookup."""
    if dataset_id is not None:
        if not await publication_exists(session, dataset_id):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"no dataset {dataset_id}",
            )
        return
    assert custom_benchmark_id is not None
    try:
        await load_owned(session, principal, custom_benchmark_id, edit=False)
    except CustomBenchmarkNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc


class _UploadTooLarge(ValueError):
    """The request body passed `MAX_ANALYSIS_UPLOAD_BYTES`."""


def _spec(
    round_id: UUID | None,
    group_id: UUID | None,
    job_ids: list[UUID] | None,
    max_jobs: int | None = MAX_ANALYSIS_JOBS,
    *,
    analysis_ids: list[UUID] | None = None,
    baseline_analysis_id: UUID | None = None,
    trial_ids: list[UUID] | None = None,
) -> AnalysisTargetSpec:
    """The one target the query names, or 422."""
    try:
        return target_spec(
            round_id=round_id,
            group_id=group_id,
            job_ids=job_ids or [],
            max_jobs=max_jobs,
            analysis_ids=analysis_ids or [],
            baseline_analysis_id=baseline_analysis_id,
            trial_ids=trial_ids or [],
        )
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
    shared_read: bool = False,
) -> CompletedRound | RunGroup | list:
    """Resolve the target or raise its 404. Jobs history only needs verified IDs."""
    try:
        if shared_read and not finished_only and spec.kind is AnalysisTarget.JOBS:
            return await readable_history_jobs(session, spec, principal)
        return await resolve_target(
            session,
            spec,
            principal,
            finished_only=finished_only,
            shared_read=shared_read,
        )
    except AnalysisTargetMissing as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc


async def _author(session: DbSession, row: Analysis) -> str | None:
    """The publisher's display name, or None when unset or the user is gone."""
    if row.submitted_by is None:
        return None
    return await session.scalar(
        sa.select(User.display_name).where(User.user_id == row.submitted_by)
    )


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
        stale=row.analysis_id in facts.stale,
        membership_digest=row.membership_digest,
        group_id=row.group_id,
        source_analysis_ids=facts.source_ids.get(row.analysis_id, []),
        previous_analysis_id=row.previous_analysis_id,
        baseline_analysis_id=row.baseline_analysis_id,
        job_ids=facts.job_ids.get(row.analysis_id, []),
        trial_ids=facts.trial_ids.get(row.analysis_id, []),
        file_count=row.file_count,
        unpacked_bytes=row.unpacked_bytes,
        producer=row.producer,
        model=row.model,
        status=row.status,
        can_cancel=row.analysis_id in facts.cancellable,
        can_delete=row.analysis_id in facts.deletable,
        agent=row.agent,
        error=row.error,
        input_tokens=row.input_tokens,
        cached_input_tokens=row.cached_input_tokens,
        output_tokens=row.output_tokens,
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
    key_prefix: str,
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
            key_prefix=key_prefix,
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
    limit: int | None,
    only: AnalysisStatus | None = None,
    *,
    comparisons: bool = False,
    before: tuple[datetime, UUID] | None = None,
) -> list[AnalysisRead]:
    """The target's newest analyses the caller may read, of status *only* if given."""
    await _target(session, spec, principal, shared_read=True)
    listed = await list_analyses(
        session,
        spec,
        principal,
        limit=limit,
        only=only,
        comparisons=comparisons,
        before=before,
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
    services: CoreServices,
    producer: Annotated[str, Query(min_length=1, max_length=200)],
    round_id: RoundQuery = None,
    group_id: GroupQuery = None,
    job_ids: JobQuery = None,
    model: Annotated[str | None, Query(min_length=1, max_length=200)] = None,
    revision: Annotated[int | None, Query(ge=1)] = None,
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
        key_prefix=services.settings.identity.api_key_prefix,
    )


@router.get(
    "",
    response_model=list[AnalysisRead],
    summary="A target's or benchmark's published analyses, newest first",
)
async def list_target_analyses(
    principal: CurrentUser,
    session: DbSession,
    round_id: RoundQuery = None,
    group_id: GroupQuery = None,
    job_ids: JobQuery = None,
    dataset_id: DatasetQuery = None,
    custom_benchmark_id: CustomBenchmarkQuery = None,
    # Security review (PR 973), shown invalid: no cap without a measured need.
    # Each row is a launched or uploaded analysis; list_analyses reads pages of 50.
    # The Analyze tab lists and deletes them all.
    limit: Annotated[int | None, Query(ge=1)] = None,
    cursor: CursorQuery = None,
    comparisons: bool = False,
) -> list[AnalysisRead]:
    """One target's or benchmark's analyses the caller may read, newest first."""
    before = _parse_cursor(cursor)
    # `list_analyses` stays one filter-only reader so benchmark history and target
    # lookups share the same `analysis_facts` authorization and cursor pagination.
    if dataset_id is not None or custom_benchmark_id is not None:
        if (
            (dataset_id is not None and custom_benchmark_id is not None)
            or round_id is not None
            or group_id is not None
            or bool(job_ids)
        ):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=(
                    "name one of round_id, group_id, job_id, "
                    "dataset_id or custom_benchmark_id"
                ),
            )
        if comparisons:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="comparisons is only supported for round_id, group_id or job_id",
            )
        await _require_benchmark_read(
            session,
            principal,
            dataset_id=dataset_id,
            custom_benchmark_id=custom_benchmark_id,
        )
        listed = await list_analyses(
            session,
            None,
            principal,
            limit=limit,
            dataset_id=dataset_id,
            custom_benchmark_id=custom_benchmark_id,
            before=before,
        )
        facts = await analysis_facts(session, [row for row, _ in listed], principal)
        return [
            analysis_read(row, name, facts)
            for row, name in listed
            if row.analysis_id in facts.readable
        ]
    spec = _spec(round_id, group_id, job_ids, max_jobs=None)
    return await readable_analyses(
        session, spec, principal, limit, comparisons=comparisons, before=before
    )


@router.post(
    "/by-jobs",
    response_model=list[AnalysisRead],
    summary="A jobs target's analyses, read from the request body",
)
async def list_job_analyses(
    principal: CurrentUser, session: DbSession, body: AnalysisJobsRead
) -> list[AnalysisRead]:
    """The jobs analyses the caller may read, the same list `GET /analyses?job_id=`
    gives, with the jobs named in the body so a long target still arrives."""
    return await readable_analyses(
        session,
        _spec(None, None, body.job_ids, max_jobs=None),
        principal,
        body.limit,
        comparisons=body.comparisons,
        before=_parse_cursor(body.cursor),
    )


#: The status a launch refusal answers with, by its code.
_REFUSAL_STATUS = {
    "unknown_plugin": status.HTTP_404_NOT_FOUND,
    "target_missing": status.HTTP_404_NOT_FOUND,
    "forbidden": status.HTTP_403_FORBIDDEN,
    "off": status.HTTP_403_FORBIDDEN,
    "admins_only": status.HTTP_403_FORBIDDEN,
    BALANCE_EXHAUSTED: status.HTTP_402_PAYMENT_REQUIRED,
}


def _refused(exc: PluginRunRefused) -> HTTPException:
    """The HTTP answer to a launch refusal: its code for the control, and why."""
    return HTTPException(
        status_code=_REFUSAL_STATUS.get(exc.code, status.HTTP_409_CONFLICT),
        detail={"code": exc.code, "message": str(exc)},
    )


@router.get(
    "/launch-options",
    response_model=PluginLaunchOptionsRead,
    responses={204: {"description": "No such plugin, when empty_if_absent is set"}},
    summary="Whether the caller may run a plugin, and on which targets",
)
async def read_launch_options(
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    plugin: Annotated[str, Query(min_length=1, max_length=63)] = ANALYZE_PLUGIN,
    empty_if_absent: bool = False,
) -> PluginLaunchOptionsRead | Response:
    """The plugin's targets and, when the caller may not launch it, why."""
    try:
        options = await launch_options(session, principal, plugin)
    except PluginRunRefused as exc:
        if empty_if_absent and exc.code == "unknown_plugin":
            return Response(status_code=status.HTTP_204_NO_CONTENT)
        raise _refused(exc) from exc
    return PluginLaunchOptionsRead(
        plugin=options.plugin,
        version=options.version,
        targets=[AnalysisTarget(kind) for kind in options.targets],
        refusal=options.refusal,
    )


async def _comparison_admission(body: PluginRunLaunch) -> AsyncIterator[None]:
    """Acquire before authentication SQL; release after all request sessions close."""
    # Authentication can itself open SQL; moving CurrentUser here would let waiters
    # exhaust the pool. Authentication refusals unwind this slot immediately.
    if body.analysis_ids:
        async with comparison_admission_slots():
            yield
    else:
        yield


@router.post(
    "/launch",
    dependencies=[Depends(_comparison_admission)],
    response_model=AnalysisRead,
    status_code=status.HTTP_201_CREATED,
    summary="Run an in-app plugin over a round, a run group or chosen jobs",
)
async def launch_analysis(
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    settings: ApiConfig,
    catalogs: ModelCatalogs,
    body: PluginRunLaunch,
) -> AnalysisRead:
    """Queue the analysis for a plugin run on the launcher's own pick, or the card's on
    an Admins-only plugin; the same target still queued returns that launch."""
    # Review (Codex, PR 827), by design: no job, file or byte cap on a launch. The
    # principal asked that selecting a whole run analyze all of it; whoever pays limits
    # use with their own credential's ceiling, and the walk is bounded per trial by its
    # stored manifest.
    spec = _spec(
        body.round_id,
        body.group_id,
        body.job_ids,
        max_jobs=None,
        analysis_ids=body.analysis_ids,
        baseline_analysis_id=body.baseline_analysis_id,
        trial_ids=body.trial_ids,
    )
    try:
        row = await launch_plugin_run(
            session,
            services,
            settings,
            spec,
            principal,
            body.plugin,
            catalogs=catalogs,
            previous_analysis_id=body.previous_analysis_id,
        )
    except PluginRunRefused as exc:
        raise _refused(exc) from exc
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
    """The analysis and its target's benchmark; its files page at /files."""
    row, facts = await _analysis(session, analysis_id, principal)
    read = analysis_read(row, await _author(session, row), facts)
    context = (
        await session.get(Analysis, row.baseline_analysis_id)
        if row.baseline_analysis_id
        else row
    )
    found_round = (
        await session.get(CompletedRound, context.round_id)
        if context and context.round_id
        else None
    )
    group = (
        await session.get(RunGroup, context.group_id)
        if context and context.group_id
        else None
    )
    target_context = (
        await jobs_target_context(
            session,
            principal,
            facts.job_ids.get(row.analysis_id, []),
            facts.trial_ids.get(row.analysis_id, []),
        )
        if row.target_kind == AnalysisTarget.JOBS
        else None
    )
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
        task_id=target_context.task_id if target_context else None,
        task_name=target_context.task_name if target_context else None,
        target_agent=target_context.target_agent if target_context else None,
        target_model=target_context.target_model if target_context else None,
        entry_file=ENTRY_FILE,
    )


@router.get(
    "/{analysis_id}/files",
    response_model=AnalysisFilesPage,
    summary="A page of an analysis's files by path",
)
@legacy_router.get(
    "/{analysis_id}/files",
    response_model=AnalysisFilesPage,
    name="list_round_analysis_files",
    summary="A page of an analysis's files (first name of /analyses/{id}/files)",
)
async def list_analysis_files(
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    analysis_id: UUID,
    after: str | None = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 1000,
) -> AnalysisFilesPage:
    """Files after path *after*, read from rows; evidence only for its readers."""
    row, _ = await _analysis(session, analysis_id, principal)
    try:
        page = await analysis_file_page(
            session,
            storage,
            row,
            after=after,
            limit=limit + 1,
            narrative_only=not may_read_analysis_metrics(row, principal),
        )
    except TaskFileNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except TaskTreeUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    return AnalysisFilesPage(
        files=[AnalysisFileRead.model_validate(found) for found in page[:limit]],
        next=page[limit - 1].path if len(page) > limit else None,
    )


async def _cancel(
    session: DbSession,
    row: Analysis,
    principal: Principal,
    cancel_workflow: WorkflowCanceller,
) -> None:
    """Mark *row* cancelled, then tell its workflow so a long stage stops now."""
    try:
        await cancel_plugin_run(session, row, principal)
    except PluginRunRefused as exc:
        raise _refused(exc) from exc
    await session.commit()
    try:
        await cancel_workflow(workflow_id=plugin_run_workflow_id(row.analysis_id))
    except Exception:  # noqa: BLE001 -- the row is the record; the next step reads it
        logger.warning(
            "could not reach the workflow of cancelled run %s",
            row.analysis_id,
            exc_info=True,
        )


@router.post("/{analysis_id}/operator-cancel", status_code=202)
async def operator_cancel_analysis(
    principal: Admin,
    session: DbSession,
    cancel_workflow: WorkflowCancellerDep,
    analysis_id: UUID,
) -> dict[str, bool]:
    """Let operators stop spending without disclosing private analysis metadata."""
    row = await session.get(Analysis, analysis_id)
    if row is None:
        raise HTTPException(404, "no analysis")
    await _cancel(session, row, principal, cancel_workflow)
    return {"accepted": True}


@router.post(
    "/{analysis_id}/cancel",
    response_model=AnalysisRead,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Cancel the plugin run writing an analysis",
)
async def cancel_analysis(
    principal: CurrentUser,
    session: DbSession,
    cancel_workflow: WorkflowCancellerDep,
    analysis_id: UUID,
) -> AnalysisRead:
    """Stop the run and its machine; the analysis is filed as cancelled."""
    row, facts = await _analysis(session, analysis_id, principal)
    await _cancel(session, row, principal, cancel_workflow)
    # The facts were read before the cancel; the analysis can no longer be cancelled.
    facts = replace(
        facts,
        cancellable=facts.cancellable - {row.analysis_id},
        deletable=facts.deletable | {row.analysis_id},
    )
    return analysis_read(row, await _author(session, row), facts)


class AnalysisDeletionPreviewRead(BaseModel):
    """What one delete confirmation removes: the analysis, the comparisons built on
    it, and how many follow-ups keep their report but lose the link to it."""

    preview_token: str
    analysis_ids: list[UUID]
    comparisons: int
    cleared_followups: int


class AnalysisDeletionRead(BaseModel):
    """The analyses one confirmation deleted."""

    deleted_analysis_ids: list[UUID]


@router.post(
    "/{analysis_id}/delete/preview",
    response_model=AnalysisDeletionPreviewRead,
    summary="Preview deleting an analysis and the comparisons built on it",
)
async def preview_delete_analysis(
    principal: CurrentUser, session: DbSession, analysis_id: UUID
) -> AnalysisDeletionPreviewRead:
    """Lists what one confirmation deletes; nothing changes until confirmed."""
    row, _ = await _analysis(session, analysis_id, principal)
    try:
        preview = await preview_analysis_deletion(session, row, principal)
    except PluginRunRefused as exc:
        raise _refused(exc) from exc
    return AnalysisDeletionPreviewRead(
        preview_token=preview.preview_token,
        analysis_ids=preview.analysis_ids,
        comparisons=preview.comparisons,
        cleared_followups=preview.cleared_followups,
    )


@router.post(
    "/{analysis_id}/delete",
    response_model=AnalysisDeletionRead,
    dependencies=[Depends(analysis_delete_slot)],
    summary="Delete a previewed analysis, its comparisons and their files",
)
async def confirm_delete_analysis(
    principal: CurrentUser,
    session: DbSession,
    files: PluginRunFiles,
    wake_workflow: WorkflowWakerDep,
    analysis_id: UUID,
    body: DeletionConfirm,
) -> AnalysisDeletionRead:
    """Delete the previewed set and wake its workflows after commit; refuse
    stale sets."""
    row, _ = await _analysis(session, analysis_id, principal)
    try:
        deleted = await delete_analysis(
            session, row, principal, body.preview_token, files
        )
    except PluginRunRefused as exc:
        raise _refused(exc) from exc
    # Review finding shown invalid: no incident asks for a fan-out cap (rule 12), as
    # production had deleted no analysis by 2026-11-28; the wakes run together, each
    # ending at its own one-shot deadline.
    await asyncio.gather(
        *(
            wake_workflow(workflow_id=plugin_run_workflow_id(deleted_id))
            for deleted_id in deleted
        )
    )
    return AnalysisDeletionRead(deleted_analysis_ids=deleted)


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
    if not may_read_analysis_file(row, principal, path):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="no analysis file"
        )
    try:
        found = await read_analysis_file(session, storage, row, path)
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
