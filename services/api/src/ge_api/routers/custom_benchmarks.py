"""Custom benchmarks: another user's answers like a missing one unless shared or
published. Members arrive through forks or exact owned versions, on create or append."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import asdict
from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Query, Request, Response, status
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api import leaderboard_admission
from ge_api.db.tables import CustomBenchmark, StoredBenchmarkRounds
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.db.tables.identity import User
from ge_api.deps import (
    Admin,
    ApiConfig,
    Contributor,
    CoreServices,
    CurrentUser,
    DbSession,
    LiveRelays,
    Storage,
    WorkflowWakerDep,
)
from ge_api.routers.follow_origin_http import (
    FOLLOW_ORIGIN_ERRORS,
    follow_origin_http_error,
    follow_origin_read,
)
from ge_api.routers.round_completion_http import (
    ROUND_COMPLETION_ERRORS,
    admitted_round_read,
    completion_read,
    judge_override,
)
from ge_api.schemas import (
    AnalyzeBoardQuery,
    AnalyzeBoardRead,
    AnalyzeBoardStatus,
    AnalyzeNewTrials,
    BehindForkPage,
    BehindForkRead,
    BehindForkSummary,
    BenchmarkLeaderboardPage,
    BenchmarkLeaderboardSettings,
    BenchmarkLeaderboardSettingsWrite,
    CustomBenchmarkOrder,
    CustomBenchmarkRead,
    CustomBenchmarkRoundsPage,
    CustomBenchmarkTaskCountRead,
    CustomBenchmarkTaskCountsRequest,
    CustomBenchmarkTaskCountsResponse,
    CustomBenchmarkTaskRead,
    CustomBenchmarkWrite,
    DatasetLeaderboardProgressRead,
    DeletionConfirm,
    FollowOriginRead,
    FollowOriginWrite,
    LeaderboardComparisonGroup,
    LeaderboardGroupsRead,
    LeaderboardGroupsSummary,
    LeaderboardGroupsWrite,
    Page,
    RoundCompletionRead,
    TaskRead,
    TaxonomyRegistryRead,
)
from ge_api.services.analyze_stats import (
    AnalyzeStatsUnavailable,
    mark_member_boards,
    mark_saved_groups,
    read_group_new_trials,
    read_group_stats,
    read_group_status,
)
from ge_api.services.benchmark_deletion import (
    delete_benchmark,
    preview_benchmark_deletion,
)
from ge_api.services.benchmark_publishing import set_listed, set_published
from ge_api.services.benchmark_sharing import (
    grant_benchmark,
    require_grant_change,
    require_share_manager,
    share_candidates,
)
from ge_api.services.board_keys import lock_board_keys
from ge_api.services.custom_benchmark_leaderboard import (
    BenchmarkRevisionNotFound,
    benchmark_leaderboard,
    read_leaderboard,
)
from ge_api.services.custom_benchmark_reads import benchmark_read
from ge_api.services.custom_benchmark_run_scores import (
    custom_benchmark_rounds,
    stored_rounds_page,
)
from ge_api.services.custom_benchmarks import (
    BenchmarkFields,
    CustomBenchmarkConflict,
    CustomBenchmarkInvalid,
    CustomBenchmarkNotFound,
    OwnedBenchmark,
    append_owned_tasks,
    archive_custom_benchmark,
    create_custom_benchmark,
    find_exact,
    list_members,
    list_owned,
    list_published,
    load_owned,
    member_counts,
    owned_detail,
    require_live,
    require_runnable,
    set_member_order,
    update_custom_benchmark,
)
from ge_api.services.follow_origin import (
    FollowOriginForbidden,
    FollowOriginMissing,
    FollowOriginRefused,
    write_benchmark_follow_origin,
)
from ge_api.services.fork_run_returns import return_removed_forks
from ge_api.services.fork_updates import behind_forks, has_behind_forks
from ge_api.services.leaderboard_settings import read_settings, write_settings
from ge_api.services.leaderboard_sort import parse_sort
from ge_api.services.round_completion import (
    RoundCompletion,
    complete_gap,
    private_round_gap,
    require_launchable,
)
from ge_api.services.run_groups import RunGroupRefused
from ge_api.services.stored_leaderboard import (
    StoredCoverage,
    benchmark_read_evidence,
    stored_groups_summary,
    viewer_may_read_stored_page,
)
from ge_api.services.task_reads import (
    attach_fork_origin,
    attach_source_benchmark,
    task_reads,
)
from ge_core.ports.identity import Principal
from ge_core.task_taxonomy import BENCHMARK_TAXONOMY_REGISTRY

router = APIRouter(prefix="/custom-benchmarks", tags=["custom-benchmarks"])

_ERRORS: dict[int | str, dict[str, str]] = {
    404: {"description": "No custom benchmark with this id that the caller owns"},
    409: {"description": "The benchmark is archived or the change conflicts"},
    422: {"description": "A field names a value the benchmark cannot hold"},
}


def http_error(exc: Exception) -> HTTPException:
    """Maps a custom benchmark service error to its HTTP status: 404, 409, else 422."""
    if isinstance(exc, CustomBenchmarkNotFound):
        return HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc))
    if isinstance(exc, CustomBenchmarkConflict):
        return HTTPException(status.HTTP_409_CONFLICT, detail=str(exc))
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc))


def benchmark_fields(body: CustomBenchmarkWrite) -> BenchmarkFields:
    """The service's field bundle from a create or update body."""
    return BenchmarkFields(
        name=body.name,
        description=body.description,
        domain_keys=tuple(body.domain_keys),
        capability_keys=tuple(body.capability_keys),
        environment_keys=tuple(body.environment_keys),
        tags=tuple(body.tags),
        visibility=body.visibility,
    )


@router.get(
    "/taxonomy",
    response_model=TaxonomyRegistryRead,
    summary="The controlled taxonomy a custom benchmark's fields choose from",
)
async def read_taxonomy(principal: CurrentUser) -> TaxonomyRegistryRead:
    """The benchmark registry's axes and terms in display order, for the form."""
    return TaxonomyRegistryRead.model_validate(
        BENCHMARK_TAXONOMY_REGISTRY.to_document()
    )


@router.get("", response_model=Page[CustomBenchmarkRead], summary="My live benchmarks")
async def list_custom_benchmarks(
    principal: CurrentUser,
    session: DbSession,
    settings: ApiConfig,
    limit: Annotated[int, Query(ge=1)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    shared: Annotated[
        bool, Query(description="Select benchmarks shared with the caller.")
    ] = False,
    public: Annotated[
        bool,
        Query(description="Select published benchmarks, newest published first."),
    ] = False,
    q: Annotated[
        str | None,
        Query(max_length=200, description="With public: name or description text."),
    ] = None,
    domain: Annotated[
        str | None, Query(max_length=128, description="With public: a domain key.")
    ] = None,
    capability: Annotated[
        str | None,
        Query(max_length=128, description="With public: a capability key."),
    ] = None,
) -> Page[CustomBenchmarkRead]:
    """Page owned live benchmarks, recipient benchmarks when shared=true, or the
    published Community benchmarks when public=true."""
    limit = min(limit, settings.max_page_size)
    if shared and public:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="choose shared or public, not both",
        )
    if public:
        rows, total = await list_published(
            session,
            principal,
            limit=limit,
            offset=offset,
            q=q,
            domain=domain,
            capability=capability,
        )
    else:
        rows, total = await list_owned(
            session, principal, limit=limit, offset=offset, shared=shared
        )
    return Page(
        items=[benchmark_read(row, principal) for row in rows],
        total=total,
        limit=limit,
        offset=offset,
    )


class OwnedTaskReference(BaseModel):
    """An exact portfolio version selected for benchmark membership."""

    task_id: UUID
    digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")


class CustomBenchmarkCreate(CustomBenchmarkWrite):
    """A new benchmark's identity, and the caller's own versions it starts with."""

    tasks: list[OwnedTaskReference] = Field(default_factory=list, max_length=1000)


@router.post(
    "",
    response_model=CustomBenchmarkRead,
    status_code=status.HTTP_201_CREATED,
    responses=_ERRORS,
    summary="Create a private custom benchmark",
)
async def create_benchmark(
    body: CustomBenchmarkCreate, principal: Contributor, session: DbSession
) -> CustomBenchmarkRead:
    """Creates a private benchmark owned by the caller, empty or holding `tasks` in
    order; a refused task refuses the create, so no empty benchmark is left."""
    try:
        benchmark = await create_custom_benchmark(
            session,
            principal,
            benchmark_fields(body),
            [(item.task_id, item.digest) for item in body.tasks],
        )
    except (CustomBenchmarkInvalid, CustomBenchmarkConflict) as exc:
        raise http_error(exc) from exc
    await session.commit()
    return benchmark_read(OwnedBenchmark(benchmark, len(body.tasks)), principal)


@router.get(
    "/{benchmark_id}",
    response_model=CustomBenchmarkRead,
    responses=_ERRORS,
    summary="One of my custom benchmarks, archived included",
)
async def read_benchmark(
    benchmark_id: UUID, principal: CurrentUser, session: DbSession
) -> CustomBenchmarkRead:
    """A benchmark the caller owns (any, for an admin), archived or not; else 404."""
    try:
        row = await owned_detail(session, principal, benchmark_id)
    except CustomBenchmarkNotFound as exc:
        raise http_error(exc) from exc
    return benchmark_read(row, principal)


async def _admin_change(
    session: AsyncSession,
    principal: Principal,
    benchmark_id: UUID,
    change: Awaitable[CustomBenchmark],
) -> CustomBenchmarkRead:
    """Apply an admin's change, then read the benchmark back as the admin sees it."""
    try:
        await change
        row = await owned_detail(session, principal, benchmark_id)
    except (
        CustomBenchmarkNotFound,
        CustomBenchmarkInvalid,
        CustomBenchmarkConflict,
    ) as exc:
        raise http_error(exc) from exc
    await session.commit()
    return benchmark_read(row, principal)


@router.post(
    "/{benchmark_id}/publish",
    response_model=CustomBenchmarkRead,
    responses=_ERRORS,
    summary="Publish a custom benchmark to every signed-in account (admins)",
)
async def publish_benchmark(
    benchmark_id: UUID, principal: Admin, session: DbSession
) -> CustomBenchmarkRead:
    """Opens a live benchmark to every signed-in account: read, run and fork its
    members; refused while a generated member awaits security approval."""
    change = set_published(session, principal, benchmark_id, published=True)
    return await _admin_change(session, principal, benchmark_id, change)


@router.post(
    "/{benchmark_id}/unpublish",
    response_model=CustomBenchmarkRead,
    responses=_ERRORS,
    summary="Make a published custom benchmark private again (admins)",
)
async def unpublish_benchmark(
    benchmark_id: UUID, principal: Admin, session: DbSession
) -> CustomBenchmarkRead:
    """Returns the benchmark to its owner, operators and named recipients."""
    change = set_published(session, principal, benchmark_id, published=False)
    return await _admin_change(session, principal, benchmark_id, change)


@router.post(
    "/{benchmark_id}/list",
    response_model=CustomBenchmarkRead,
    responses=_ERRORS,
    summary="List a published benchmark on the public site (admins)",
)
async def list_benchmark(
    benchmark_id: UUID, principal: Admin, session: DbSession
) -> CustomBenchmarkRead:
    """Shows its card, leaderboard, tasks and graded runs to any visitor."""
    change = set_listed(session, principal, benchmark_id, listed=True)
    return await _admin_change(session, principal, benchmark_id, change)


@router.post(
    "/{benchmark_id}/unlist",
    response_model=CustomBenchmarkRead,
    responses=_ERRORS,
    summary="Take a benchmark off the public site (admins)",
)
async def unlist_benchmark(
    benchmark_id: UUID, principal: Admin, session: DbSession
) -> CustomBenchmarkRead:
    """Removes it and its stored documents from every open page."""
    change = set_listed(session, principal, benchmark_id, listed=False)
    return await _admin_change(session, principal, benchmark_id, change)


@router.patch(
    "/{benchmark_id}",
    response_model=CustomBenchmarkRead,
    responses=_ERRORS,
    summary="Replace a custom benchmark's name, description, taxonomy and tags",
)
async def update_benchmark(
    benchmark_id: UUID,
    body: CustomBenchmarkWrite,
    principal: Contributor,
    session: DbSession,
) -> CustomBenchmarkRead:
    """Replaces a live benchmark's fields after checking them against the registry."""
    try:
        await update_custom_benchmark(
            session, principal, benchmark_id, benchmark_fields(body)
        )
        row = await owned_detail(session, principal, benchmark_id)
    except (
        CustomBenchmarkNotFound,
        CustomBenchmarkInvalid,
        CustomBenchmarkConflict,
    ) as exc:
        raise http_error(exc) from exc
    await session.commit()
    return benchmark_read(row, principal)


@router.post(
    "/{benchmark_id}/archive",
    response_model=CustomBenchmarkRead,
    responses=_ERRORS,
    summary="Archive a custom benchmark; its runs stay readable",
)
async def archive_benchmark(
    benchmark_id: UUID, principal: Contributor, session: DbSession
) -> CustomBenchmarkRead:
    """Archives a live benchmark; it leaves the list and refuses edits and new runs."""
    try:
        await archive_custom_benchmark(session, principal, benchmark_id)
        row = await owned_detail(session, principal, benchmark_id)
    except (CustomBenchmarkNotFound, CustomBenchmarkConflict) as exc:
        raise http_error(exc) from exc
    await session.commit()
    return benchmark_read(row, principal)


class BenchmarkDeletionPreviewRead(BaseModel):
    """What one delete confirmation removes, and what waits for a later round."""

    preview_token: str
    expires_at: datetime
    deletable: int
    #: Deletable now but past the 200-run cap; a later delete takes them.
    later: int
    still_running: int
    held_back: int
    last_activity_at: datetime


class BenchmarkDeletionConfirm(DeletionConfirm):
    """The preview token one confirmation consumes."""


class BenchmarkDeletionRead(BaseModel):
    """One round's outcome: `deleted`, `archived` until its remaining runs go, or
    `kept` when the benchmark stopped being deletable while its runs went."""

    deleted_job_ids: list[UUID]
    failed_job_ids: list[UUID]
    remaining: int
    outcome: Literal["deleted", "archived", "kept"]


@router.post(
    "/{benchmark_id}/delete/preview",
    response_model=BenchmarkDeletionPreviewRead,
    responses=_ERRORS,
    summary="Preview deleting a custom benchmark and its runs",
)
async def preview_delete_benchmark(
    benchmark_id: UUID, principal: Contributor, session: DbSession
) -> BenchmarkDeletionPreviewRead:
    """Counts the runs one confirmation deletes; nothing changes until confirmed."""
    try:
        preview = await preview_benchmark_deletion(session, principal, benchmark_id)
    except (CustomBenchmarkNotFound, CustomBenchmarkConflict) as exc:
        raise http_error(exc) from exc
    return BenchmarkDeletionPreviewRead(**asdict(preview))


@router.post(
    "/{benchmark_id}/delete",
    response_model=BenchmarkDeletionRead,
    responses=_ERRORS,
    summary="Delete a custom benchmark's previewed runs, then the benchmark",
)
async def confirm_delete_benchmark(
    benchmark_id: UUID,
    body: BenchmarkDeletionConfirm,
    principal: Contributor,
    session: DbSession,
    services: CoreServices,
    relays: LiveRelays,
    wake_workflow: WorkflowWakerDep,
) -> BenchmarkDeletionRead:
    """Deletes the previewed runs; the benchmark goes once none of its runs is left."""
    try:
        result = await delete_benchmark(
            session,
            principal,
            benchmark_id,
            body.preview_token,
            live_relay_store=relays,
            data_root=services.settings.runner_work_dir,
        )
    except (CustomBenchmarkNotFound, CustomBenchmarkConflict) as exc:
        raise http_error(exc) from exc
    except ValueError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    # Review finding shown invalid: no incident asks for a fan-out cap (rule 12), as
    # production held at most 19 chats on a benchmark on 2026-11-28; the wakes run
    # together, each ending at its own one-shot deadline.
    await asyncio.gather(
        *(
            wake_workflow(workflow_id=workflow_id)
            for workflow_id in result.deleted_task_qa_workflow_ids
        )
    )
    return BenchmarkDeletionRead(
        deleted_job_ids=result.deleted_job_ids,
        failed_job_ids=result.failed_job_ids,
        remaining=result.remaining,
        outcome=result.outcome,
    )


# 500 UUIDs in JSON take ~20 KiB; 64 KiB matches blog_comments' JSON cap and stops
# oversized payloads before FastAPI buffers or parses JSON.
_TASK_COUNTS_MAX_BYTES = 64 * 1024


class _BoundedTaskCountsRoute(APIRoute):
    """Reject oversized task-counts JSON bodies before FastAPI buffers or parses."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        """Enforce `_TASK_COUNTS_MAX_BYTES` on streamed request bytes."""
        handler = super().get_route_handler()

        async def bounded(request: Request) -> Response:
            """Count streamed bytes even if Content-Length is missing or wrong."""
            declared = request.headers.get("content-length", "")
            significant = declared.lstrip("0") if declared.isdecimal() else ""
            maximum = str(_TASK_COUNTS_MAX_BYTES)
            if len(significant) > len(maximum) or (
                len(significant) == len(maximum) and significant > maximum
            ):
                raise HTTPException(
                    status.HTTP_413_CONTENT_TOO_LARGE,
                    "task counts request body exceeds 64 KiB",
                )
            chunks: list[bytes] = []
            size = 0
            async for chunk in request.stream():
                size += len(chunk)
                if size > _TASK_COUNTS_MAX_BYTES:
                    raise HTTPException(
                        status.HTTP_413_CONTENT_TOO_LARGE,
                        "task counts request body exceeds 64 KiB",
                    )
                chunks.append(chunk)
            request._body = b"".join(chunks)
            return await handler(request)

        return bounded


_task_counts_router = APIRouter(route_class=_BoundedTaskCountsRoute)


@_task_counts_router.post(
    "/{benchmark_id}/tasks/counts",
    response_model=CustomBenchmarkTaskCountsResponse,
    responses=_ERRORS
    | {413: {"description": "Task counts request body exceeds 64 KiB"}},
    summary="Viewer-scoped counts and readiness for named members",
)
async def list_benchmark_task_counts(
    benchmark_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    body: CustomBenchmarkTaskCountsRequest,
) -> CustomBenchmarkTaskCountsResponse:
    """One batched read for a custom Tasks page's viewer facts and unrunnable ids."""
    try:
        facts, unrunnable = await member_counts(
            session,
            principal,
            benchmark_id,
            body.task_ids,
            include_unrunnable=body.include_unrunnable,
        )
    except CustomBenchmarkNotFound as exc:
        raise http_error(exc) from exc
    reads = [TaskRead.model_validate(row.task) for row in facts.values()]
    await attach_source_benchmark(session, reads)
    await attach_fork_origin(session, principal, reads)
    return CustomBenchmarkTaskCountsResponse(
        items=[
            CustomBenchmarkTaskCountRead(
                task_id=task_id,
                run_count=row.run_count,
                graded_trial_count=row.graded_trial_count,
                can_run=row.can_run,
                run_readiness=row.run_readiness,
                source_benchmark=read.source_benchmark,
                fork_origin=read.fork_origin,
            )
            for (task_id, row), read in zip(facts.items(), reads, strict=True)
        ],
        unrunnable_task_ids=unrunnable,
    )


router.include_router(_task_counts_router)


@router.get(
    "/{benchmark_id}/tasks",
    response_model=Page[CustomBenchmarkTaskRead],
    responses=_ERRORS,
    summary="A custom benchmark's members, in order",
)
async def list_benchmark_tasks(
    benchmark_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    settings: ApiConfig,
    limit: Annotated[int, Query(ge=1)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[CustomBenchmarkTaskRead]:
    """One page of members in saved order, each with the caller's graded run count."""
    limit = min(limit, settings.max_page_size)
    try:
        rows, total = await list_members(
            session, principal, benchmark_id, limit=limit, offset=offset
        )
    except CustomBenchmarkNotFound as exc:
        raise http_error(exc) from exc
    reads = await task_reads(session, (row.task for row in rows), principal=principal)
    return Page(
        items=[
            CustomBenchmarkTaskRead(
                ordinal=row.membership.ordinal,
                run_count=row.run_count,
                graded_trial_count=row.graded_trial_count,
                can_run=row.can_run,
                task=read,
            )
            for row, read in zip(rows, reads, strict=True)
        ],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/{benchmark_id}/behind-forks",
    response_model=BehindForkPage,
    responses=_ERRORS,
    summary="Members the caller could update from their origin",
)
async def list_behind_forks(
    benchmark_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    settings: ApiConfig,
    limit: Annotated[int, Query(ge=1)] = 500,
    cursor: Annotated[int | None, Query(ge=0, le=2**31 - 1)] = None,
) -> BehindForkPage:
    """One candidate page of the caller's members whose origin has a newer accepted
    version they may run, in member order, with the next scanned ordinal."""
    try:
        behind, next_cursor, revision = await behind_forks(
            session,
            principal,
            benchmark_id,
            limit=min(limit, settings.max_page_size),
            cursor=cursor,
        )
    except CustomBenchmarkNotFound as exc:
        raise http_error(exc) from exc
    return BehindForkPage(
        items=[BehindForkRead(**asdict(fork)) for fork in behind],
        next_cursor=next_cursor,
        revision=revision,
    )


@router.get(
    "/{benchmark_id}/behind-forks/summary",
    response_model=BehindForkSummary,
    responses=_ERRORS,
    summary="Whether any member can update from its origin",
)
async def behind_forks_summary(
    benchmark_id: UUID, principal: CurrentUser, session: DbSession
) -> BehindForkSummary:
    """Check for an updateable owned member without materializing the list."""
    try:
        return BehindForkSummary(
            has_updates=await has_behind_forks(session, principal, benchmark_id)
        )
    except CustomBenchmarkNotFound as exc:
        raise http_error(exc) from exc


@router.get(
    "/{benchmark_id}/rounds",
    response_model=CustomBenchmarkRoundsPage,
    responses=_ERRORS,
    summary="A custom benchmark's rounds: one run group's attempt per target",
)
async def list_benchmark_rounds(
    benchmark_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    settings: ApiConfig,
    group_id: Annotated[UUID | None, Query()] = None,
    limit: Annotated[int, Query(ge=1)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> CustomBenchmarkRoundsPage:
    """Scored rounds of the owner's run groups, complete first; others get 404."""
    limit = min(limit, settings.max_page_size)
    try:
        row = await owned_detail(session, principal, benchmark_id)
    except CustomBenchmarkNotFound as exc:
        raise http_error(exc) from exc
    header = await session.get(StoredBenchmarkRounds, benchmark_id)
    # Captured before the coverage read: a later refresh can see a generation this
    # viewer was not authorized to read.
    authorized_at = None if header is None else header.computed_at
    covered = False
    if header is not None:
        covered = await viewer_may_read_stored_page(
            session,
            principal,
            row.benchmark,
            StoredCoverage(
                header.trial_ids,
                header.run_group_ids,
                header.named_run_group_ids,
                header.task_ids,
                header.page_trial_ids,
            ),
        )
    rounds = None
    if header is not None and covered and authorized_at is not None:
        rounds = await stored_rounds_page(
            session,
            header,
            principal=principal,
            limit=limit,
            offset=offset,
            group_id=group_id,
            authorized_at=authorized_at,
        )
    if rounds is None:
        rounds = await custom_benchmark_rounds(
            session,
            row.benchmark,
            principal,
            limit=limit,
            offset=offset,
            group_id=group_id,
        )
    return CustomBenchmarkRoundsPage(
        items=rounds.rows,
        total=rounds.total,
        limit=limit,
        offset=offset,
        benchmark_id=benchmark_id,
        unattributed_failures=rounds.unattributed,
        scores_updating=rounds.updating,
        scores_stale=rounds.stale,
    )


@router.put(
    "/{benchmark_id}/tasks",
    response_model=CustomBenchmarkRead,
    responses=_ERRORS,
    summary="Reorder or remove existing members",
)
async def order_benchmark_tasks(
    benchmark_id: UUID,
    body: CustomBenchmarkOrder,
    principal: Contributor,
    session: DbSession,
    storage: Storage,
) -> CustomBenchmarkRead:
    """Saves a member order, dropping omitted members.
    409 if the members changed since the client read them."""
    try:
        await set_member_order(
            session, principal, benchmark_id, body.task_ids, body.expected_task_ids
        )
        row = await owned_detail(session, principal, benchmark_id)
    except (
        CustomBenchmarkNotFound,
        CustomBenchmarkInvalid,
        CustomBenchmarkConflict,
    ) as exc:
        raise http_error(exc) from exc
    await session.commit()
    # Read before the returns; a refused or failed return's rollback expires the row.
    response = benchmark_read(row, principal)
    dropped = set(body.expected_task_ids) - set(body.task_ids)
    if dropped:
        await return_removed_forks(session, principal, storage, benchmark_id, dropped)
    return response


class AppendOwnedTasks(BaseModel):
    """Ordered owned task versions to append to a benchmark."""

    tasks: list[OwnedTaskReference] = Field(min_length=1, max_length=1000)


class MatchedBenchmarkRead(BaseModel):
    """The caller's live benchmark holding exactly the asked versions, or none."""

    benchmark: CustomBenchmarkRead | None


@router.post(
    "/match",
    response_model=MatchedBenchmarkRead,
    responses={422: _ERRORS[422]},
    summary="My live benchmark holding exactly these task versions",
)
async def match_benchmark(
    body: AppendOwnedTasks, principal: CurrentUser, session: DbSession
) -> MatchedBenchmarkRead:
    """Exact membership in any order, so a selection reuses the benchmark it made;
    a version that cannot run now is refused with its reason (422)."""
    references = [(item.task_id, item.digest) for item in body.tasks]
    try:
        await require_runnable(session, principal, references)
        row = await find_exact(session, principal, references)
    except CustomBenchmarkInvalid as exc:
        raise http_error(exc) from exc
    return MatchedBenchmarkRead(
        benchmark=None if row is None else benchmark_read(row, principal)
    )


@router.post(
    "/{benchmark_id}/tasks/append",
    response_model=CustomBenchmarkRead,
    responses=_ERRORS,
)
async def append_benchmark_tasks(
    benchmark_id: UUID,
    body: AppendOwnedTasks,
    principal: Contributor,
    session: DbSession,
) -> CustomBenchmarkRead:
    """Append owned task versions, keeping reorder and duplicate retries independent."""
    try:
        await append_owned_tasks(
            session,
            principal,
            benchmark_id,
            [(item.task_id, item.digest) for item in body.tasks],
        )
        row = await owned_detail(session, principal, benchmark_id)
    except (
        CustomBenchmarkNotFound,
        CustomBenchmarkInvalid,
        CustomBenchmarkConflict,
    ) as exc:
        raise http_error(exc) from exc
    return benchmark_read(row, principal)


def leaderboard_response(page: BaseModel) -> Response:
    """Serialize a leaderboard page, stored or live, as JSON."""
    # No response-size cap: the plan removed it (L3) for want of a recorded incident.
    # Rows page to settings.max_page_size; only a live computation holds a slot.
    return Response(
        content=page.model_dump_json().encode(), media_type="application/json"
    )


@router.get(
    "/{benchmark_id}/leaderboard",
    response_model=BenchmarkLeaderboardPage,
    responses={
        **_ERRORS,
    },
)
async def read_benchmark_leaderboard(
    benchmark_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    settings: ApiConfig,
    revision: Annotated[str | None, Query()] = None,
    group_id: UUID | None = None,
    partition_id: str | None = None,
    limit: Annotated[int, Query(ge=1)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    sort: Annotated[
        str | None,
        Query(description="Comma-separated `column:asc|desc`, first key first."),
    ] = None,
) -> Response:
    """Compare complete rounds within one exact private benchmark revision."""
    try:
        sort_keys = parse_sort(sort.split(",") if sort else [])
    except ValueError as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc
    try:
        row = await owned_detail(session, principal, benchmark_id)
        page = await read_leaderboard(
            session,
            row.benchmark,
            principal,
            revision=revision,
            group_id=group_id,
            partition_id=partition_id,
            limit=min(limit, settings.max_page_size),
            offset=offset,
            sort=sort_keys,
        )
        return leaderboard_response(page)
    except CustomBenchmarkNotFound as exc:
        raise http_error(exc) from exc
    except BenchmarkRevisionNotFound as exc:
        raise HTTPException(404, detail=str(exc)) from exc


@router.get(
    "/{benchmark_id}/leaderboard/round-gap",
    response_model=DatasetLeaderboardProgressRead,
    responses={**_ERRORS, **ROUND_COMPLETION_ERRORS},
    summary="The tasks one private Standard row's next round still misses",
)
async def read_private_round_gap(
    benchmark_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    settings: ApiConfig,
    configuration_id: Annotated[str, Query(min_length=1, max_length=256)],
    round_number: Annotated[int, Query(ge=1)],
    group_id: UUID | None = None,
    partition_id: str | None = None,
    missing_limit: Annotated[int, Query(ge=1)] = 20,
    missing_offset: Annotated[int, Query(ge=0)] = 0,
) -> DatasetLeaderboardProgressRead:
    """The row's round as the completion panel lists it; 409 when it is not offered."""

    async def gap() -> DatasetLeaderboardProgressRead:
        """Read the row's round on the current revision."""
        row = await owned_detail(session, principal, benchmark_id)
        found = await private_round_gap(
            session,
            principal,
            row.benchmark,
            configuration_id=configuration_id,
            round_number=round_number,
            group_id=group_id,
            partition_id=partition_id,
            missing_limit=min(missing_limit, settings.max_page_size),
            missing_offset=missing_offset,
        )
        return found.progress

    try:
        return await admitted_round_read(principal, gap)
    except CustomBenchmarkNotFound as exc:
        raise http_error(exc) from exc


@router.get(
    "/{benchmark_id}/leaderboard/completion",
    response_model=RoundCompletionRead,
    responses={**_ERRORS, **ROUND_COMPLETION_ERRORS},
    summary="Run-group requests that complete one private Standard row's round",
)
async def read_private_round_completion(
    benchmark_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    settings: ApiConfig,
    services: CoreServices,
    configuration_id: Annotated[str, Query(min_length=1, max_length=256)],
    round_number: Annotated[int, Query(ge=1)],
    group_id: UUID | None = None,
    partition_id: str | None = None,
    harness_version: Annotated[str | None, Query(max_length=128)] = None,
    judge: Annotated[list[str] | None, Query(max_length=8)] = None,
    judge_credential_id: UUID | None = None,
    agent_credential_id: UUID | None = None,
) -> RoundCompletionRead:
    """The row's round replayed on the caller's credentials, model locked, under another
    judge, agent credential or admitted CLI version when given; 409 says why not."""
    override = judge_override(judge, judge_credential_id)

    async def plan() -> RoundCompletion:
        """Find the row's round, then plan the work that fills it."""
        row = await owned_detail(session, principal, benchmark_id)
        require_launchable(row.benchmark, can_launch=row.launch_granted)
        found = await private_round_gap(
            session,
            principal,
            row.benchmark,
            configuration_id=configuration_id,
            round_number=round_number,
            group_id=group_id,
            partition_id=partition_id,
            missing_limit=settings.max_page_size,
            missing_offset=0,
        )
        return await complete_gap(
            session,
            principal,
            found,
            harness_versions_enabled=services.settings.harness_versions_enabled,
            storage=services.storage,
            judge=override,
            harness_version=harness_version,
            agent_credential_id=agent_credential_id,
        )

    try:
        return completion_read(await admitted_round_read(principal, plan))
    except CustomBenchmarkNotFound as exc:
        raise http_error(exc) from exc


@router.get(
    "/{benchmark_id}/analyze",
    # Declared for the contract; the stored JSON goes out as is, without re-validation.
    response_model=AnalyzeBoardRead,
    responses={**_ERRORS, 404: {"description": "No board stored for the group yet"}},
)
async def read_analyze_board(
    benchmark_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    board: Annotated[AnalyzeBoardQuery, Query()],
) -> Response:
    """A group's or a model setup's stored Analyze board, with the benchmark's judge
    pairing for a group (none for a setup); the page only draws them."""
    # Review finding (PR 1174, bound this read with the leaderboard admission and caps)
    # does not hold: the admission guards live calculation, and this reads stored rows.
    # PR 1383 (cap a setup's groups and pairs): no cap without a measured reason, as for
    # Standard's configurations (analyze_queries PAIRS); only a setup's editors add one.
    try:
        # Review finding (PR 1174, shared viewers refused here) does not hold:
        # `owned_detail` loads with `edit=False`, which admits View and Edit grants.
        row = await owned_detail(session, principal, benchmark_id)
        result = await read_group_stats(
            session,
            principal,
            row.benchmark,
            board.group_id,
            board.partition_id,
            board.settings_id,
        )
    except CustomBenchmarkNotFound as exc:
        raise http_error(exc) from exc
    except AnalyzeStatsUnavailable as exc:
        raise HTTPException(404, detail=str(exc)) from exc
    return Response(
        content=json.dumps(result, separators=(",", ":")).encode(),
        media_type="application/json",
    )


@router.get(
    "/{benchmark_id}/analyze/status",
    response_model=AnalyzeBoardStatus,
    responses={**_ERRORS, 404: {"description": "No board stored for the group yet"}},
)
async def read_analyze_board_status(
    benchmark_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    board: Annotated[AnalyzeBoardQuery, Query()],
) -> AnalyzeBoardStatus:
    """A group partition's or a model setup's board ids, score flags and regrade
    counts under the board read's rule, for a page with the board from elsewhere."""
    try:
        row = await owned_detail(session, principal, benchmark_id)
        result = await read_group_status(
            session,
            principal,
            row.benchmark,
            board.group_id,
            board.partition_id,
            board.settings_id,
        )
    except CustomBenchmarkNotFound as exc:
        raise http_error(exc) from exc
    except AnalyzeStatsUnavailable as exc:
        raise HTTPException(404, detail=str(exc)) from exc
    return AnalyzeBoardStatus.model_validate(result)


@router.get(
    "/{benchmark_id}/analyze/new-trials",
    response_model=AnalyzeNewTrials,
    responses={**_ERRORS, 404: {"description": "No board stored for the group yet"}},
)
async def read_analyze_new_trials(
    benchmark_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    board: Annotated[AnalyzeBoardQuery, Query()],
) -> AnalyzeNewTrials:
    """A group partition's or a model setup's trials no report this viewer reads has
    read, under the board read's rule, and which of them a launch of theirs may name."""
    try:
        row = await owned_detail(session, principal, benchmark_id)
        result = await read_group_new_trials(
            session,
            principal,
            row.benchmark,
            board.group_id,
            board.partition_id,
            board.settings_id,
        )
    except CustomBenchmarkNotFound as exc:
        raise http_error(exc) from exc
    except AnalyzeStatsUnavailable as exc:
        raise HTTPException(404, detail=str(exc)) from exc
    return AnalyzeNewTrials.model_validate(result)


@router.get(
    "/{benchmark_id}/leaderboard/settings",
    response_model=BenchmarkLeaderboardSettings,
    responses={
        **_ERRORS,
    },
)
async def read_leaderboard_settings(
    benchmark_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    source_group_id: UUID | None = None,
) -> Response:
    """Read the saved task selection and current selectable membership."""
    slot = leaderboard_admission.PRINCIPAL_SLOTS.setdefault(
        principal.user_id, asyncio.Semaphore(1)
    )
    try:
        async with leaderboard_admission.admission(slot):
            # Review finding (2026-11-16, a read torn without FOR SHARE) does not hold:
            # `version` digests exactly what this response shows, and a save recomputes
            # it under FOR UPDATE, so a save from a mixed view gets a conflict.
            benchmark = await load_owned(session, principal, benchmark_id, edit=False)
            return leaderboard_response(
                await read_settings(
                    session, benchmark, principal, source_group_id=source_group_id
                )
            )
    except CustomBenchmarkNotFound as exc:
        raise http_error(exc) from exc


@router.put(
    "/{benchmark_id}/leaderboard/settings",
    response_model=BenchmarkLeaderboardSettings,
    responses={
        **_ERRORS,
    },
)
async def update_leaderboard_settings(
    benchmark_id: UUID,
    body: BenchmarkLeaderboardSettingsWrite,
    principal: Contributor,
    session: DbSession,
) -> Response:
    """Save a live benchmark's selection without launching or deleting any runs."""
    slot = leaderboard_admission.PRINCIPAL_SLOTS.setdefault(
        principal.user_id, asyncio.Semaphore(1)
    )
    try:
        async with leaderboard_admission.admission(slot):
            benchmark = await load_owned(
                session, principal, benchmark_id, for_update=True, edit=True
            )
            require_live(benchmark)
            result = await write_settings(session, benchmark, body, principal)
            response = leaderboard_response(result)
        # After leaving the admission slot, as a group save does: the settings pick what
        # an untouched benchmark's board counts.
        await mark_member_boards(session, benchmark)
        await session.commit()
        return response
    except (
        CustomBenchmarkNotFound,
        CustomBenchmarkConflict,
        CustomBenchmarkInvalid,
    ) as exc:
        raise http_error(exc) from exc
    except RunGroupRefused as exc:
        raise HTTPException(409, detail=str(exc)) from exc


@router.get(
    "/{benchmark_id}/leaderboard/groups/summary",
    response_model=LeaderboardGroupsSummary,
)
async def read_leaderboard_groups_summary(
    benchmark_id: UUID, principal: CurrentUser, session: DbSession
) -> Response:
    """Read visible comparison metadata without computing editor choices; the stored
    entries answer a viewer who sees everything they cover, with no admission slot."""
    try:
        benchmark = await load_owned(session, principal, benchmark_id, edit=False)
    except CustomBenchmarkNotFound as exc:
        raise http_error(exc) from exc
    if stored := await stored_groups_summary(session, benchmark, principal):
        return leaderboard_response(stored)
    # Roll back before queueing, so the wait holds no lock or connection.
    await session.rollback()
    return await comparison_group_operation(
        benchmark_id, principal, session, summary_only=True
    )


@router.get("/{benchmark_id}/leaderboard/groups", response_model=LeaderboardGroupsRead)
async def read_leaderboard_groups(
    benchmark_id: UUID, principal: CurrentUser, session: DbSession
) -> Response:
    """Read owner-visible saved comparison groups and configuration choices."""
    return await comparison_group_operation(benchmark_id, principal, session)


@router.put("/{benchmark_id}/leaderboard/groups", response_model=LeaderboardGroupsRead)
async def update_leaderboard_groups(
    benchmark_id: UUID,
    body: LeaderboardGroupsWrite,
    principal: Contributor,
    session: DbSession,
) -> Response:
    """Replace saved comparison settings without mutating source evidence."""
    return await comparison_group_operation(benchmark_id, principal, session, body=body)


@router.post(
    "/{benchmark_id}/leaderboard/groups/preview",
    response_model=BenchmarkLeaderboardPage,
)
async def preview_leaderboard_group(
    benchmark_id: UUID,
    body: LeaderboardComparisonGroup,
    principal: CurrentUser,
    session: DbSession,
) -> Response:
    """Preview independent partitions and exclusion reasons before saving."""
    return await comparison_group_operation(
        benchmark_id, principal, session, preview=body
    )


async def comparison_group_operation(
    benchmark_id: UUID,
    principal: Principal,
    session: AsyncSession,
    *,
    body: LeaderboardGroupsWrite | None = None,
    preview: LeaderboardComparisonGroup | None = None,
    summary_only: bool = False,
) -> Response:
    """Share bounded admission, ownership and optimistic write handling."""
    from ge_api.services.group_owners import benchmark_owner
    from ge_api.services.leaderboard_groups import (
        comparison_leaderboard,
        read_groups,
        saved_groups,
        validate_groups,
        write_groups,
    )

    slot = leaderboard_admission.PRINCIPAL_SLOTS.setdefault(
        principal.user_id, asyncio.Semaphore(1)
    )
    try:
        async with leaderboard_admission.admission(slot):
            # Reads take no lock: `version` digests what a read shows and a save checks
            # it under FOR UPDATE, as for settings; a preview saves nothing.
            benchmark = await load_owned(
                session,
                principal,
                benchmark_id,
                for_update=body is not None,
                edit=body is not None,
            )
            result: BaseModel
            if body is not None:
                require_live(benchmark)
                owner = benchmark_owner(benchmark)
                before = {
                    g.group_id: g
                    for g in saved_groups(await owner.definitions(session))
                }
                result = await write_groups(session, benchmark, principal, body)
                changed = {
                    g.group_id
                    for g in saved_groups(await owner.definitions(session))
                    if before.get(g.group_id) != g
                }
            elif preview is not None:
                validate_groups(
                    await read_groups(session, benchmark, principal), [preview]
                )
                evidence = await benchmark_read_evidence(session, benchmark, principal)
                if preview.legacy:
                    result = await benchmark_leaderboard(
                        session,
                        benchmark,
                        principal,
                        revision=None,
                        limit=50,
                        offset=0,
                        evidence=evidence,
                    )
                else:
                    result = await comparison_leaderboard(
                        session,
                        benchmark,
                        principal,
                        preview,
                        None,
                        50,
                        0,
                        evidence=evidence,
                    )
            else:
                if summary_only:
                    result = await read_groups(
                        session, benchmark, principal, summary_only=True
                    )
                else:
                    result = await read_groups(session, benchmark, principal)
            response = leaderboard_response(result)
            if body is None:
                return response
        # A saved group changes what its board compares; after leaving the admission
        # slot, and only the changed groups, since the benchmark stays write-locked.
        # Review finding (PR 1174, skip when nothing changed) does not hold: a save that
        # only removes a group leaves `changed` empty, and this call still deletes that
        # group's board and re-pairs the judge.
        await mark_saved_groups(session, benchmark, changed)
        await session.commit()
        return response
    except (
        CustomBenchmarkNotFound,
        CustomBenchmarkConflict,
        CustomBenchmarkInvalid,
    ) as exc:
        raise http_error(exc) from exc
    except BenchmarkRevisionNotFound as exc:
        raise HTTPException(404, detail=str(exc)) from exc


class BenchmarkShareRead(BaseModel):
    """One recipient's identity and granted benchmark access."""

    user_id: str
    email: str | None
    display_name: str | None
    can_edit: bool


class BenchmarkShareWrite(BaseModel):
    """One existing account and the requested access level."""

    model_config = {"extra": "forbid"}
    email: str = Field(min_length=3, max_length=320)
    can_edit: bool = False


class BenchmarkShareCandidateRead(BaseModel):
    """One account the Share dialog offers, as its email would be granted."""

    user_id: str
    email: str
    display_name: str | None


@router.get("/{benchmark_id}/share-candidates")
async def read_share_candidates(
    benchmark_id: UUID, principal: CurrentUser, session: DbSession
) -> list[BenchmarkShareCandidateRead]:
    """List grantable accounts only to those who manage this benchmark's recipients."""
    try:
        users = await share_candidates(session, principal, benchmark_id)
    except (CustomBenchmarkNotFound, CustomBenchmarkInvalid) as exc:
        raise http_error(exc) from exc
    return [
        BenchmarkShareCandidateRead(
            user_id=user.user_id, email=user.email or "", display_name=user.display_name
        )
        for user in users
    ]


@router.get("/{benchmark_id}/shares")
async def read_benchmark_shares(
    benchmark_id: UUID, principal: CurrentUser, session: DbSession
) -> list[BenchmarkShareRead]:
    """List recipients only to the owner or an existing operator."""
    try:
        await require_share_manager(session, principal, benchmark_id)
    except CustomBenchmarkNotFound as exc:
        raise http_error(exc) from exc
    rows = await session.execute(
        sa.select(CustomBenchmarkShare, User)
        .join(User, User.user_id == CustomBenchmarkShare.user_id)
        .where(CustomBenchmarkShare.benchmark_id == benchmark_id)
        .order_by(User.email, User.user_id)
    )
    return [
        BenchmarkShareRead(
            user_id=user.user_id,
            email=user.email,
            display_name=user.display_name,
            can_edit=grant.can_edit,
        )
        for grant, user in rows
    ]


@router.put("/{benchmark_id}/shares", status_code=204)
async def put_benchmark_share(
    benchmark_id: UUID,
    body: BenchmarkShareWrite,
    principal: CurrentUser,
    session: DbSession,
) -> None:
    """Grant View/Edit by account email, trimming whitespace and ignoring case."""
    try:
        await grant_benchmark(
            session, principal, benchmark_id, body.email, body.can_edit
        )
        await session.commit()
    except (CustomBenchmarkNotFound, CustomBenchmarkInvalid) as exc:
        raise http_error(exc) from exc


@router.delete("/{benchmark_id}/shares/{user_id}", status_code=204)
async def remove_benchmark_share(
    benchmark_id: UUID, user_id: str, principal: CurrentUser, session: DbSession
) -> None:
    """Revoke only this benchmark's grant; independent task shares remain intact."""
    try:
        await require_grant_change(session, principal, benchmark_id)
    except CustomBenchmarkNotFound as exc:
        raise http_error(exc) from exc
    # Locked before the grant goes: a key write that read it commits first, so the
    # key it stores for the account is there for this statement's drop to take.
    await lock_board_keys(session)
    removed = await session.scalar(
        sa.delete(CustomBenchmarkShare)
        .where(
            CustomBenchmarkShare.benchmark_id == benchmark_id,
            CustomBenchmarkShare.user_id == user_id,
        )
        .returning(CustomBenchmarkShare.user_id)
    )
    if removed is not None:
        from ge_api.services.canonical_task_counts import (
            invalidate_viewer_overrides,
            queue_benchmark_families,
        )
        from ge_api.services.live_changes import notify_comparison_definition

        await invalidate_viewer_overrides(session, removed, benchmark_id=benchmark_id)
        await queue_benchmark_families(session, benchmark_id)
        await notify_comparison_definition(session, benchmark_id, recipients=(removed,))
    await session.commit()


@router.put(
    "/{benchmark_id}/follow-origin",
    response_model=FollowOriginRead,
    responses=FOLLOW_ORIGIN_ERRORS,
    summary="Set or clear a custom benchmark's follow-origin mode",
)
async def put_benchmark_follow_origin(
    benchmark_id: UUID,
    body: FollowOriginWrite,
    principal: CurrentUser,
    session: DbSession,
) -> FollowOriginRead:
    """Owner-only setting (`manual`, `auto`, or `null` to inherit); one conditional
    UPDATE, with no advisory lock and no SELECT FOR UPDATE."""
    try:
        state = await write_benchmark_follow_origin(
            session, principal, benchmark_id, body.follow_origin
        )
    except (
        FollowOriginMissing,
        FollowOriginForbidden,
        FollowOriginRefused,
    ) as exc:
        raise follow_origin_http_error(exc) from exc
    await session.commit()
    return follow_origin_read(state)
