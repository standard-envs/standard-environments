"""Canonical dataset publications, read-only (SPEC 7.1, ticket 116 M2).

Three routes, one idea: **a dataset is addressable by its own id.** Before
these, the curated corpus could only be named by `?provenance=
benchmark_reference` on `GET /tasks`, which is the same filter for every
publication -- correct while exactly one exists and wrong the moment a second
lands, with no error anywhere to say so.

Read-only on purpose. Publication is `harbor-dataset import`'s job and runs in
one transaction with the membership and component triggers that validate it;
there is no partial write here that a route could usefully expose.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status

from ge_api import leaderboard_admission
from ge_api.db.tables import CanonicalDatasetPublication
from ge_api.deps import ApiConfig, CoreServices, CurrentUser, DbSession, OptionalUser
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
    BenchmarkLeaderboardPage,
    DatasetComponentRead,
    DatasetDetail,
    DatasetFacets,
    DatasetLeaderboardGroup,
    DatasetLeaderboardGroupsRead,
    DatasetLeaderboardGroupWrite,
    DatasetLeaderboardPage,
    DatasetPage,
    DatasetRead,
    DatasetRoundKey,
    DatasetTaskCountRead,
    DatasetTaskCountsRequest,
    DatasetTaskRead,
    Page,
    RoundCompletionRead,
)
from ge_api.services.analyze_stats import (
    AnalyzeStatsUnavailable,
    mark_dataset_boards,
    read_dataset_new_trials,
    read_dataset_stats,
    read_dataset_status,
)
from ge_api.services.custom_benchmarks import (
    CustomBenchmarkConflict,
    CustomBenchmarkInvalid,
    CustomBenchmarkNotFound,
)
from ge_api.services.dataset_facets import benchmark_facets
from ge_api.services.dataset_filters import PublicationFilters
from ge_api.services.dataset_groups import (
    DatasetGroupForbidden,
    create_dataset_group,
    dataset_group_page,
    delete_dataset_group,
    preview_dataset_group,
    read_dataset_groups,
    update_dataset_group,
)
from ge_api.services.dataset_reads import (
    PublicationRow,
    get_publication,
    list_publication_tasks,
    list_publications,
    membership_counts,
    publication_exists,
)
from ge_api.services.leaderboard_scoring import BenchmarkRevisionNotFound
from ge_api.services.leaderboard_sort import parse_sort
from ge_api.services.round_completion import RoundCompletion, round_completion
from ge_api.services.stored_dataset_rounds import stored_dataset_leaderboard
from ge_api.services.task_reads import task_reads

router = APIRouter(prefix="/datasets", tags=["datasets"])


def _round_key(
    config_digest: str | None,
    round_pool: str | None,
    round_number: int | None,
    *,
    digest_alone: bool = False,
) -> DatasetRoundKey | None:
    """The Library round key a panel sends with a read or plan, if any; 422 when only
    part of it is sent, unless *digest_alone* lets the digest name a panel position."""
    if round_pool is None and round_number is None:
        if config_digest is None or digest_alone:
            return None
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="round_pool and round_number must be supplied with config_digest",
        )
    if round_pool is None or round_number is None:
        # Review finding (string 422 detail) shown invalid:
        # This router's group write and leaderboard routes use string detail too.
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="round_pool and round_number must be supplied together",
        )
    if config_digest is None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="config_digest must be supplied with round_pool and round_number",
        )
    return DatasetRoundKey(
        config_digest=config_digest, round_pool=round_pool, round_number=round_number
    )


def _summary(row: PublicationRow) -> DatasetRead:
    """Publication fields, with `org` from the legacy row it projects.

    `version` is the publication's, not the legacy row's: `datasets.version` is
    nullable and the publication's is `NOT NULL`, and they cannot disagree --
    the FK is on `(dataset_id, name, version)`.
    """
    publication = row.publication
    return DatasetRead(
        dataset_id=publication.dataset_id,
        org=row.dataset.org,
        name=publication.name,
        version=publication.version,
        task_count=row.dataset.task_count,
        scored_run_count=row.scored_run_count,
        matching_task_count=row.matching_task_count,
        description=row.dataset.description,
        license_expression=publication.license_expression,
        source_revision_kind=publication.source_revision_kind,
        source_revision_value=publication.source_revision_value,
        source_published_at=publication.source_published_at,
        created_at=publication.created_at,
    )


def publication_filters(
    q: str = "",
    domain: Annotated[str | list[str] | None, Query()] = None,
    capability: Annotated[str | list[str] | None, Query()] = None,
    category: Annotated[str | list[str] | None, Query(deprecated=True)] = None,
    search_tasks: bool = False,
) -> PublicationFilters:
    def values(value: str | list[str] | None) -> tuple[str, ...]:
        if value is None:
            return ()
        return (value,) if isinstance(value, str) else tuple(value)

    domains = tuple(
        dict.fromkeys(value.strip() for value in values(domain) if value.strip())
    )
    capabilities = tuple(
        dict.fromkeys(
            value.strip()
            for value in (*values(capability), *values(category))
            if value.strip()
        )
    )
    return PublicationFilters(q.strip(), domains, capabilities, search_tasks)


Filters = Annotated[PublicationFilters, Depends(publication_filters)]


@router.get(
    "",
    response_model=DatasetPage,
    summary="List canonical dataset publications",
)
async def list_datasets(
    filters: Filters,
    principal: OptionalUser,
    session: DbSession,
    settings: ApiConfig,
    limit: Annotated[int, Query(ge=1)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> DatasetPage:
    """Current named publications ordered by stored shared scored-run counts.

    Signed-in callers share the signed-in count; visitors read the public count.
    """
    limit = min(limit, settings.max_page_size)
    listing = await list_publications(
        session, principal, limit=limit, offset=offset, filters=filters
    )
    return DatasetPage(
        items=[_summary(row) for row in listing.rows],
        total=listing.total,
        limit=limit,
        offset=offset,
        order_digest=listing.order_digest,
    )


@router.get("/facets", response_model=DatasetFacets)
async def dataset_facets(
    principal: OptionalUser,
    session: DbSession,
    filters: Filters,
) -> DatasetFacets:
    """Count the current benchmarks the viewer may read per domain and capability, under
    the same filters as the list."""
    return await benchmark_facets(principal, session, filters)


@router.get(
    "/{dataset_id}",
    response_model=DatasetDetail,
    summary="One publication, with its provenance",
)
async def get_dataset(
    principal: OptionalUser,
    session: DbSession,
    dataset_id: UUID,
) -> DatasetDetail:
    """The whole provenance record: upstream, converter, Harbor, licence.

    Every field is a column that the import wrote. Nothing is derived, so a
    provenance panel rendered from this cannot claim something the import never
    recorded -- which is the entire value of the record.

    The private component bindings are deliberately absent; see
    `services.dataset_reads`.
    """
    found = await get_publication(session, principal, dataset_id)
    if found is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"no dataset {dataset_id}"
        )
    publication = found.publication
    return DatasetDetail(
        **_summary(
            PublicationRow(
                publication=publication,
                dataset=found.dataset,
                scored_run_count=found.scored_run_count,
            )
        ).model_dump(),
        manifest_digest=publication.manifest_digest,
        manifest_format=publication.manifest_format,
        converter_name=publication.converter_name,
        converter_version=publication.converter_version,
        converter_source_commit=publication.converter_source_commit,
        converter_mapping_digest=publication.converter_mapping_digest,
        harbor_version=publication.harbor_version,
        harbor_source_commit=publication.harbor_source_commit,
        source_upstream=publication.source_upstream,
        source_digest=publication.source_digest,
        license_source=publication.license_source,
        notices=list(publication.notices),
        created_by=publication.created_by,
        components=[
            DatasetComponentRead.model_validate(component)
            for component in found.components
        ],
    )


@router.get(
    "/{dataset_id}/leaderboard",
    response_model=DatasetLeaderboardPage,
    summary="Complete community benchmark rounds",
)
async def get_dataset_leaderboard(
    principal: OptionalUser,
    session: DbSession,
    settings: ApiConfig,
    dataset_id: UUID,
    limit: Annotated[int, Query(ge=1)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
    incomplete_offset: Annotated[int, Query(ge=0)] = 0,
    missing_limit: Annotated[int, Query(ge=1)] = 20,
    missing_offset: Annotated[int, Query(ge=0)] = 0,
    section: Literal["all", "completed", "progress"] = "all",
    config_digest: Annotated[str | None, Query(min_length=1)] = None,
    round_pool: Annotated[str | None, Query(min_length=1)] = None,
    round_number: Annotated[int | None, Query(ge=1)] = None,
) -> DatasetLeaderboardPage:
    """Public complete rounds plus the nearest communal incomplete round; a sent round
    key reads that round at its current place while still incomplete."""
    held_round = _round_key(config_digest, round_pool, round_number)
    return await _read_dataset_leaderboard(
        principal,
        session,
        dataset_id,
        limit=min(limit, settings.max_page_size),
        offset=offset,
        incomplete_offset=incomplete_offset,
        missing_limit=min(missing_limit, settings.max_page_size),
        missing_offset=missing_offset,
        section=section,
        held_round=held_round,
    )


async def _read_dataset_leaderboard(
    principal: OptionalUser,
    session: DbSession,
    dataset_id: UUID,
    *,
    limit: int,
    offset: int = 0,
    incomplete_offset: int = 0,
    missing_limit: int = 20,
    missing_offset: int = 0,
    section: Literal["all", "completed", "progress"] = "all",
    held_round: DatasetRoundKey | None = None,
) -> DatasetLeaderboardPage:
    """Share admission and existence checks across leaderboard routes."""
    # Keep the service's typed keywords; each route clamps its own limits.
    # Another options model would duplicate the contract without adding validation.
    # Visitors share one slot: they are one anonymous caller to this limiter.
    principal_slot = leaderboard_admission.PRINCIPAL_SLOTS.setdefault(
        principal.user_id if principal is not None else "", asyncio.Semaphore(1)
    )
    # Queue before the first read so waiting requests hold no DB connection. The review
    # (PR 1260, restore a deadline and bound the queue) stands as decided: the deadline
    # was removed on every route, and no cap is added without a recorded incident.
    async with leaderboard_admission.admission(principal_slot):
        if not await publication_exists(session, dataset_id):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"no dataset {dataset_id}",
            )
        leaderboard = await stored_dataset_leaderboard(
            session,
            dataset_id,
            limit=limit,
            offset=offset,
            incomplete_offset=incomplete_offset,
            missing_limit=missing_limit,
            missing_offset=missing_offset,
            section=section,
            held_round=held_round,
        )
    return DatasetLeaderboardPage(
        generated_at=(
            leaderboard.stored_at
            if section == "completed" and not leaderboard.building
            else None
        ),
        items=leaderboard.rows,
        total=leaderboard.total,
        limit=limit,
        offset=offset,
        dataset_id=dataset_id,
        task_count=leaderboard.task_count,
        nearest_incomplete_round=leaderboard.nearest_incomplete_round,
        incomplete_round_total=leaderboard.incomplete_round_total,
        incomplete_round_offset=leaderboard.incomplete_round_offset,
        scores_updating=leaderboard.scores_updating,
        scores_stale=leaderboard.scores_stale,
        building=leaderboard.building,
    )


@router.get(
    "/{dataset_id}/leaderboard/snapshot",
    response_model=DatasetLeaderboardPage,
    summary="One bounded snapshot of completed community rounds",
)
async def get_dataset_leaderboard_snapshot(
    principal: OptionalUser,
    session: DbSession,
    settings: ApiConfig,
    dataset_id: UUID,
) -> DatasetLeaderboardPage:
    """Read up to 1,000 completed rounds in one statement, without progress scans."""
    return await _read_dataset_leaderboard(
        principal,
        session,
        dataset_id,
        limit=1000,
        missing_limit=min(20, settings.max_page_size),
        section="completed",
    )


@router.get(
    "/{dataset_id}/analyze",
    # Declared for the contract; the stored JSON goes out as is, without re-validation.
    response_model=AnalyzeBoardRead,
    responses={
        404: {
            "description": "Unknown dataset or group, no board stored yet, or a"
            " covered trial the viewer cannot read"
        },
    },
)
async def read_dataset_analyze_board(
    dataset_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    board: Annotated[AnalyzeBoardQuery, Query()],
) -> Response:
    """A saved group's or a model setup's stored Analyze board on a public dataset,
    with the public groups' judge pairing for a group (none for a setup)."""
    if await session.get(CanonicalDatasetPublication, dataset_id) is None:
        raise HTTPException(404, detail="dataset not found")
    try:
        result = await read_dataset_stats(
            session,
            principal,
            dataset_id,
            board.group_id,
            board.partition_id,
            board.settings_id,
        )
    except AnalyzeStatsUnavailable as exc:
        # As the custom read: the page shows the reason, "no statistics stored".
        raise HTTPException(404, detail=str(exc)) from exc
    return Response(
        content=json.dumps(result, separators=(",", ":")).encode(),
        media_type="application/json",
    )


@router.get(
    "/{dataset_id}/analyze/status",
    response_model=AnalyzeBoardStatus,
    responses={
        404: {"description": "Unknown dataset or group, or no board stored yet"}
    },
)
async def read_dataset_analyze_status(
    dataset_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    board: Annotated[AnalyzeBoardQuery, Query()],
) -> AnalyzeBoardStatus:
    """A dataset group's or model setup's board ids, score flags and regrade counts,
    under the board read's rule, for a page that has the board from elsewhere."""
    if await session.get(CanonicalDatasetPublication, dataset_id) is None:
        raise HTTPException(404, detail="dataset not found")
    try:
        result = await read_dataset_status(
            session,
            principal,
            dataset_id,
            board.group_id,
            board.partition_id,
            board.settings_id,
        )
    except AnalyzeStatsUnavailable as exc:
        raise HTTPException(404, detail=str(exc)) from exc
    return AnalyzeBoardStatus.model_validate(result)


@router.get(
    "/{dataset_id}/analyze/new-trials",
    response_model=AnalyzeNewTrials,
    responses={
        404: {"description": "Unknown dataset or group, or no board stored yet"}
    },
)
async def read_dataset_analyze_new_trials(
    dataset_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    board: Annotated[AnalyzeBoardQuery, Query()],
) -> AnalyzeNewTrials:
    """A dataset group's or model setup's trials no report this viewer reads has read,
    under the board read's rule, and which of them a launch of theirs may name."""
    if await session.get(CanonicalDatasetPublication, dataset_id) is None:
        raise HTTPException(404, detail="dataset not found")
    try:
        result = await read_dataset_new_trials(
            session,
            principal,
            dataset_id,
            board.group_id,
            board.partition_id,
            board.settings_id,
        )
    except AnalyzeStatsUnavailable as exc:
        raise HTTPException(404, detail=str(exc)) from exc
    return AnalyzeNewTrials.model_validate(result)


@router.get(
    "/{dataset_id}/leaderboard/completion",
    response_model=RoundCompletionRead,
    responses=ROUND_COMPLETION_ERRORS,
    summary="Run-group requests that complete one incomplete round exactly",
)
async def get_round_completion(
    principal: CurrentUser,
    session: DbSession,
    settings: ApiConfig,
    services: CoreServices,
    dataset_id: UUID,
    config_digest: Annotated[str, Query(min_length=1)],
    incomplete_offset: Annotated[int, Query(ge=0)] = 0,
    round_pool: Annotated[str | None, Query(min_length=1)] = None,
    round_number: Annotated[int | None, Query(ge=1)] = None,
    judge: Annotated[list[str] | None, Query(max_length=8)] = None,
    judge_credential_id: UUID | None = None,
    agent_credential_id: UUID | None = None,
) -> RoundCompletionRead:
    """The round at this panel position replayed on the caller's credentials,
    under another judge or agent credential when given; 409 says why not."""
    override = judge_override(judge, judge_credential_id)
    round_key = _round_key(config_digest, round_pool, round_number, digest_alone=True)

    async def plan() -> RoundCompletion:
        """Plan the completion once the publication is known to exist."""
        if not await publication_exists(session, dataset_id):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"no dataset {dataset_id}",
            )
        return await round_completion(
            session,
            principal,
            dataset_id,
            config_digest=config_digest,
            incomplete_offset=incomplete_offset,
            page_size=settings.max_page_size,
            harness_versions_enabled=services.settings.harness_versions_enabled,
            storage=services.storage,
            judge=override,
            agent_credential_id=agent_credential_id,
            round_key=round_key,
        )

    return completion_read(await admitted_round_read(principal, plan))


@router.post(
    "/{dataset_id}/tasks/counts",
    response_model=list[DatasetTaskCountRead],
    summary="Viewer-scoped counts for named members",
)
async def list_dataset_task_counts(
    principal: CurrentUser,
    session: DbSession,
    dataset_id: UUID,
    body: DatasetTaskCountsRequest,
) -> list[DatasetTaskCountRead]:
    """One batched read for a Tasks page's per-task counts, never one per task."""
    if not await publication_exists(session, dataset_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"no dataset {dataset_id}"
        )
    facts = await membership_counts(session, principal, dataset_id, body.task_ids)
    reads = await task_reads(
        session, (task for _, _, task in facts.values()), principal=principal
    )
    return [
        DatasetTaskCountRead(
            task_id=task_id,
            run_count=run_count,
            graded_trial_count=graded,
            run_readiness=read.run_readiness,
            source_benchmark=read.source_benchmark,
            fork_origin=read.fork_origin,
        )
        for (task_id, (run_count, graded, _)), read in zip(
            facts.items(), reads, strict=True
        )
    ]


@router.get(
    "/{dataset_id}/tasks",
    response_model=Page[DatasetTaskRead],
    summary="A publication's membership, in corpus order",
)
async def list_dataset_tasks(
    principal: CurrentUser,
    session: DbSession,
    settings: ApiConfig,
    dataset_id: UUID,
    limit: Annotated[int, Query(ge=1)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[DatasetTaskRead]:
    """Membership in `ordinal` order, joined to the task rows.

    The per-membership facts -- `harbor_name`, `bundle_path`, `step_count`,
    `criterion_count`, `dimensions`, `app_identities` -- live only on
    `canonical_dataset_tasks`. They are what the converter observed about this
    task *as a member of this dataset*, and the task row has no column for any
    of them.

    Filtered by `visible_to`, so `total` here and the publication's
    `task_count` may differ. That is the truthful pair: one says what was
    published, the other says what this caller may see.

    404 for an unknown dataset rather than an empty page, so "no such dataset"
    stays distinguishable from "a dataset none of whose tasks you can see".
    """
    if not await publication_exists(session, dataset_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"no dataset {dataset_id}"
        )
    limit = min(limit, settings.max_page_size)
    rows, total = await list_publication_tasks(
        session, principal, dataset_id, limit=limit, offset=offset
    )
    reads = await task_reads(session, (row.task for row in rows), principal=principal)
    return Page(
        items=[
            DatasetTaskRead(
                ordinal=row.membership.ordinal,
                source_task_id=row.membership.source_task_id,
                harbor_name=row.membership.harbor_name,
                bundle_path=row.membership.bundle_path,
                bundle_manifest_digest=row.membership.bundle_manifest_digest,
                step_count=row.membership.step_count,
                criterion_count=row.membership.criterion_count,
                dimensions=list(row.membership.dimensions),
                app_identities=list(row.membership.app_identities),
                environment_type=row.membership.environment_type,
                verifier_environment_mode=row.membership.verifier_environment_mode,
                run_count=row.run_count,
                graded_trial_count=row.graded_trial_count,
                task=read,
            )
            for row, read in zip(rows, reads, strict=True)
        ],
        total=total,
        limit=limit,
        offset=offset,
    )


async def _group_call[T](
    principal: CurrentUser,
    session: DbSession,
    dataset_id: UUID,
    call: Callable[[], Awaitable[T]],
    *,
    write: UUID | None = None,
) -> T:
    """Run one group operation on a published dataset under the leaderboard's slot,
    mapping its errors; a write's named board recalculates before commit."""
    slot = leaderboard_admission.PRINCIPAL_SLOTS.setdefault(
        principal.user_id, asyncio.Semaphore(1)
    )
    try:
        async with leaderboard_admission.admission(slot):
            if not await publication_exists(session, dataset_id):
                raise HTTPException(
                    status.HTTP_404_NOT_FOUND, detail=f"no dataset {dataset_id}"
                )
            result = await call()
    except DatasetGroupForbidden as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except (CustomBenchmarkNotFound, BenchmarkRevisionNotFound) as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except CustomBenchmarkConflict as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except CustomBenchmarkInvalid as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc
    if write is not None:
        # A removed group's board goes too, and the judge re-pairs either way.
        await mark_dataset_boards(session, dataset_id, {write})
        await session.commit()
    return result


@router.get(
    "/{dataset_id}/leaderboard/groups", response_model=DatasetLeaderboardGroupsRead
)
async def read_dataset_leaderboard_groups(
    principal: CurrentUser, session: DbSession, dataset_id: UUID
) -> DatasetLeaderboardGroupsRead:
    """The dataset's public groups and this viewer's own custom groups, with choices."""
    return await _group_call(
        principal,
        session,
        dataset_id,
        lambda: read_dataset_groups(session, dataset_id, principal),
    )


@router.post(
    "/{dataset_id}/leaderboard/groups",
    response_model=DatasetLeaderboardGroup,
    status_code=status.HTTP_201_CREATED,
)
async def create_leaderboard_group(
    principal: CurrentUser,
    session: DbSession,
    dataset_id: UUID,
    body: DatasetLeaderboardGroupWrite,
) -> DatasetLeaderboardGroup:
    """Save a public group (admins only) or the caller's own custom group."""
    return await _group_call(
        principal,
        session,
        dataset_id,
        lambda: create_dataset_group(session, dataset_id, principal, body),
        write=body.group.group_id,
    )


@router.post(
    "/{dataset_id}/leaderboard/groups/preview",
    response_model=BenchmarkLeaderboardPage,
)
async def preview_dataset_leaderboard_group(
    principal: CurrentUser,
    session: DbSession,
    dataset_id: UUID,
    body: DatasetLeaderboardGroupWrite,
) -> BenchmarkLeaderboardPage:
    """Score an unsaved group over its kind's pool without saving it."""
    return await _group_call(
        principal,
        session,
        dataset_id,
        lambda: preview_dataset_group(session, dataset_id, principal, body),
    )


@router.put(
    "/{dataset_id}/leaderboard/groups/{group_id}",
    response_model=DatasetLeaderboardGroup,
)
async def update_leaderboard_group(
    principal: CurrentUser,
    session: DbSession,
    dataset_id: UUID,
    group_id: UUID,
    body: DatasetLeaderboardGroupWrite,
) -> DatasetLeaderboardGroup:
    """Replace one group read at the sent version; its kind cannot change."""
    return await _group_call(
        principal,
        session,
        dataset_id,
        lambda: update_dataset_group(session, dataset_id, group_id, principal, body),
        write=group_id,
    )


@router.delete(
    "/{dataset_id}/leaderboard/groups/{group_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_leaderboard_group(
    principal: CurrentUser, session: DbSession, dataset_id: UUID, group_id: UUID
) -> Response:
    """Remove one group: a public one only by an admin, a custom one by its creator."""
    await _group_call(
        principal,
        session,
        dataset_id,
        lambda: delete_dataset_group(session, dataset_id, group_id, principal),
        write=group_id,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/{dataset_id}/leaderboard/groups/{group_id}/leaderboard",
    response_model=BenchmarkLeaderboardPage,
)
async def read_leaderboard_group_page(
    principal: CurrentUser,
    session: DbSession,
    settings: ApiConfig,
    dataset_id: UUID,
    group_id: UUID,
    partition_id: str | None = None,
    limit: Annotated[int, Query(ge=1)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    sort: Annotated[
        str | None,
        Query(description="Comma-separated `column:asc|desc`, first key first."),
    ] = None,
) -> BenchmarkLeaderboardPage:
    """One group's ranked page over its kind's pool, as a custom group's page reads."""
    try:
        sort_keys = parse_sort(sort.split(",") if sort else [])
    except ValueError as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc
    return await _group_call(
        principal,
        session,
        dataset_id,
        lambda: dataset_group_page(
            session,
            dataset_id,
            group_id,
            principal,
            partition_id=partition_id,
            limit=min(limit, settings.max_page_size),
            offset=offset,
            sort=sort_keys,
        ),
    )
