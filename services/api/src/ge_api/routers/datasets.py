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
from dataclasses import replace
from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import ValidationError

from ge_api import leaderboard_admission
from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    Dataset,
    Task,
    TaskTaxonomyAssignment,
    TaskTaxonomyRegistryTerm,
)
from ge_api.deps import ApiConfig, CoreServices, CurrentUser, DbSession, OptionalUser
from ge_api.schemas import (
    AnalyzeBoardQuery,
    AnalyzeBoardRead,
    AnalyzeBoardStatus,
    AnalyzeNewTrials,
    BenchmarkLeaderboardPage,
    DatasetComponentRead,
    DatasetDetail,
    DatasetFacets,
    DatasetFacetValue,
    DatasetLeaderboardGroup,
    DatasetLeaderboardGroupsRead,
    DatasetLeaderboardGroupWrite,
    DatasetLeaderboardPage,
    DatasetPage,
    DatasetRead,
    DatasetTaskRead,
    GroupWatch,
    JobEnvSelectors,
    Page,
    RoundCompletionRead,
    RoundRegradeRead,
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
from ge_api.services.dataset_filters import (
    PublicationFilters,
    controlled_filter_keys,
    matching_members,
    publication_conditions,
)
from ge_api.services.dataset_groups import (
    DatasetGroupForbidden,
    create_dataset_group,
    dataset_group_page,
    delete_dataset_group,
    preview_dataset_group,
    read_dataset_groups,
    update_dataset_group,
    watchable_dataset_group,
)
from ge_api.services.dataset_leaderboard import dataset_leaderboard
from ge_api.services.dataset_reads import (
    PublicationRow,
    get_publication,
    list_publication_tasks,
    list_publications,
    publication_exists,
)
from ge_api.services.leaderboard_scoring import BenchmarkRevisionNotFound
from ge_api.services.leaderboard_sort import parse_sort
from ge_api.services.regrade import RegradeEligibilityUnavailable
from ge_api.services.round_completion import (
    JudgeOverride,
    JudgeRouteRefused,
    RoundCompletionRefused,
    round_completion,
)
from ge_api.services.task_reads import task_reads
from ge_api.services.watched_groups import is_watched, set_watched
from ge_core.task_taxonomy import TAXONOMY_REGISTRY, TaxonomyAxis

router = APIRouter(prefix="/datasets", tags=["datasets"])
#: Round completion replays a round on the caller's credentials, so it keeps the 30 s
#: deadline it had before the leaderboard deadline was removed.
_ROUND_COMPLETION_DEADLINE_SECONDS = 30.0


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
    """Current named publications ordered by caller-visible scored runs.

    Publication rows are public; run counts and therefore ordering are principal-scoped.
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
    """Count facets from shared visible members and their pinned legacy labels."""
    queries = []
    members_by_filter: dict[PublicationFilters, sa.CTE] = {}
    for axis in (TaxonomyAxis.DOMAIN, TaxonomyAxis.CAPABILITY):
        scoped = replace(
            filters,
            domains=() if axis is TaxonomyAxis.DOMAIN else filters.domains,
            capabilities=()
            if axis is TaxonomyAxis.CAPABILITY
            else filters.capabilities,
        )
        if scoped not in members_by_filter:
            members_by_filter[scoped] = (
                matching_members(principal, scoped)
                .add_columns(Task.domain, Task.category)
                .join(
                    CanonicalDatasetPublication,
                    CanonicalDatasetPublication.dataset_id
                    == CanonicalDatasetTask.dataset_id,
                )
                .join(
                    Dataset,
                    Dataset.dataset_id == CanonicalDatasetPublication.dataset_id,
                )
                .where(
                    *publication_conditions(principal, scoped, membership_joined=True)
                )
                .cte(f"visible_{axis.value}_benchmark_members")
            )
        members = members_by_filter[scoped]
        controlled_rows = sa.select(
            sa.literal(axis.value).label("axis"),
            TaskTaxonomyRegistryTerm.term_key,
            TaskTaxonomyRegistryTerm.label,
            members.c.dataset_id,
        ).select_from(members)
        controlled_rows = controlled_rows.join(
            TaskTaxonomyAssignment,
            TaskTaxonomyAssignment.task_id == members.c.task_id,
        ).join(
            TaskTaxonomyRegistryTerm,
            sa.and_(
                TaskTaxonomyRegistryTerm.taxonomy_version
                == TaskTaxonomyAssignment.taxonomy_version,
                TaskTaxonomyRegistryTerm.axis == TaskTaxonomyAssignment.axis,
                TaskTaxonomyRegistryTerm.term_key == TaskTaxonomyAssignment.term_key,
            ),
        )
        controlled_rows = controlled_rows.where(
            TaskTaxonomyAssignment.taxonomy_version == TAXONOMY_REGISTRY.version,
            TaskTaxonomyAssignment.axis == axis.value,
        )
        terms = TAXONOMY_REGISTRY.terms_for(axis)
        legacy_value = (
            members.c.domain if axis is TaxonomyAxis.DOMAIN else members.c.category
        )
        legacy_key = sa.case(
            *(
                (sa.or_(legacy_value == term.key, legacy_value == term.label), term.key)
                for term in terms
            ),
            else_=sa.cast(legacy_value, sa.String),
        )
        legacy_label = sa.case(
            *(
                (
                    sa.or_(legacy_value == term.key, legacy_value == term.label),
                    term.label,
                )
                for term in terms
            ),
            else_=sa.cast(legacy_value, sa.String),
        )
        legacy_rows = (
            sa.select(
                sa.literal(axis.value).label("axis"),
                legacy_key.label("term_key"),
                legacy_label.label("label"),
                members.c.dataset_id,
            )
            .select_from(members)
            .where(
                legacy_value.is_not(None),
                sa.func.btrim(legacy_value) != "",
                ~sa.exists().where(
                    TaskTaxonomyAssignment.task_id == members.c.task_id,
                    TaskTaxonomyAssignment.taxonomy_version
                    == TAXONOMY_REGISTRY.version,
                    TaskTaxonomyAssignment.axis == axis.value,
                ),
            )
        )
        facet_rows = sa.union_all(
            controlled_rows.distinct(), legacy_rows.distinct()
        ).subquery(f"{axis.value}_facet_rows")
        queries.append(
            sa.select(
                facet_rows.c.axis,
                facet_rows.c.term_key,
                facet_rows.c.label,
                sa.func.count(sa.distinct(facet_rows.c.dataset_id)).label(
                    "benchmark_count"
                ),
            ).group_by(
                facet_rows.c.axis,
                facet_rows.c.term_key,
                facet_rows.c.label,
            )
        )
    rows = await session.execute(
        sa.union_all(*queries).order_by(
            "axis",
            sa.desc("benchmark_count"),
            "label",
        )
    )
    values: dict[str, list[DatasetFacetValue]] = {
        "domain": [],
        "capability": [],
    }
    for axis, key, label, total in rows:
        values[axis].append(
            DatasetFacetValue(
                key=key,
                label=label,
                value=label,
                benchmark_count=total,
            )
        )
    for axis, selected in (
        (TaxonomyAxis.DOMAIN, filters.domains),
        (TaxonomyAxis.CAPABILITY, filters.capabilities),
    ):
        present = {item.key for item in values[axis.value]}
        for key in controlled_filter_keys(axis, selected):
            term = TAXONOMY_REGISTRY.term(axis, key)
            if term is not None and key not in present:
                values[axis.value].append(
                    DatasetFacetValue(
                        key=key,
                        label=term.label,
                        value=term.label,
                        benchmark_count=0,
                    )
                )
                present.add(key)
    return DatasetFacets(
        domains=values["domain"],
        capabilities=values["capability"],
        categories=values["capability"],
    )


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
) -> DatasetLeaderboardPage:
    """Public complete rounds plus the nearest communal round this viewer can open."""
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
        leaderboard = await dataset_leaderboard(
            session,
            principal,
            dataset_id,
            limit=limit,
            offset=offset,
            incomplete_offset=incomplete_offset,
            missing_limit=missing_limit,
            missing_offset=missing_offset,
            **({"section": section} if section != "all" else {}),
        )
    return DatasetLeaderboardPage(
        generated_at=datetime.now(UTC) if section == "completed" else None,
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
    summary="Run-group requests that complete one incomplete round exactly",
)
async def get_round_completion(
    principal: CurrentUser,
    session: DbSession,
    settings: ApiConfig,
    services: CoreServices,
    dataset_id: UUID,
    config_digest: Annotated[str, Query(min_length=1, max_length=128)],
    incomplete_offset: Annotated[int, Query(ge=0)] = 0,
    judge: Annotated[list[str] | None, Query(max_length=8)] = None,
    judge_credential_id: UUID | None = None,
) -> RoundCompletionRead:
    """The round at this panel position replayed on the caller's credentials,
    under another judge when `judge` is given; 409 says why it cannot match."""
    override = _judge_override(judge, judge_credential_id)
    principal_slot = leaderboard_admission.PRINCIPAL_SLOTS.setdefault(
        principal.user_id, asyncio.Semaphore(1)
    )
    try:
        async with asyncio.timeout(_ROUND_COMPLETION_DEADLINE_SECONDS):
            async with leaderboard_admission.admission(principal_slot):
                if not await publication_exists(session, dataset_id):
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail=f"no dataset {dataset_id}",
                    )
                completion = await round_completion(
                    session,
                    principal,
                    dataset_id,
                    config_digest=config_digest,
                    incomplete_offset=incomplete_offset,
                    page_size=settings.max_page_size,
                    harness_versions_enabled=services.settings.harness_versions_enabled,
                    storage=services.storage,
                    judge=override,
                )
    except JudgeRouteRefused as exc:
        # The page offers another judge for this one; any other refusal stays a string.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"reason": str(exc), "judge_replaceable": True},
        ) from exc
    except RoundCompletionRefused as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    except TimeoutError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="round completion query exceeded its deadline",
            headers={"Retry-After": "1"},
        ) from exc
    except RegradeEligibilityUnavailable as exc:
        # An unreadable task bundle is an outage to retry, never a rerun of the task.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
            headers={"Retry-After": "5"},
        ) from exc
    return RoundCompletionRead(
        progress=completion.progress,
        requests=completion.requests,
        regrades=[
            RoundRegradeRead(task_id=item.task_id, trial_id=item.trial_id)
            for item in completion.regrades
        ],
    )


def _judge_override(
    selectors: list[str] | None, credential_id: UUID | None
) -> JudgeOverride | None:
    """The completion's chosen judge, validated like a launch's `env`; None keeps
    the round's own judge."""
    if not selectors:
        if credential_id is not None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="judge_credential_id needs judge selectors",
            )
        return None
    env: dict[str, str] = {}
    for selector in selectors:
        name, separator, value = selector.partition("=")
        if not separator or not name or not value or name in env:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"judge selector {selector!r} is not one NAME=value",
            )
        env[name] = value
    try:
        validated = JobEnvSelectors.from_mapping(env).as_mapping()
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"not a reviewed judge: {exc.errors()[0]['msg']}",
        ) from exc
    return JudgeOverride(env=validated, credential_id=credential_id)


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
    reads = await task_reads(session, (row.task for row in rows))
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


@router.get(
    "/{dataset_id}/leaderboard/groups/{group_id}/watch", response_model=GroupWatch
)
async def read_dataset_group_watch(
    principal: CurrentUser, session: DbSession, dataset_id: UUID, group_id: UUID
) -> GroupWatch:
    """Whether a group is watched, for those who may change it."""

    async def read() -> GroupWatch:
        """Read under the group's access rule, with no lock for a launch to hold up."""
        row = await watchable_dataset_group(
            session, dataset_id, group_id, principal, for_update=False
        )
        return GroupWatch(watched=await is_watched(session, row))

    return await _group_call(principal, session, dataset_id, read)


@router.put(
    "/{dataset_id}/leaderboard/groups/{group_id}/watch", response_model=GroupWatch
)
async def write_dataset_group_watch(
    principal: CurrentUser,
    session: DbSession,
    dataset_id: UUID,
    group_id: UUID,
    body: GroupWatch,
) -> GroupWatch:
    """Turn watching a group on or off; each analysis runs as whoever turned it on."""

    async def write() -> GroupWatch:
        """Write under the group's access rule."""
        row = await watchable_dataset_group(session, dataset_id, group_id, principal)
        watched = await set_watched(session, row, principal.user_id, body.watched)
        return GroupWatch(watched=watched)

    return await _group_call(principal, session, dataset_id, write)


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
