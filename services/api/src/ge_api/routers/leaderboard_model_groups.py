"""Independent model-group settings, previews and ranked leaderboard pages."""

from typing import Annotated
from uuid import UUID

import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import CustomBenchmark, LeaderboardModelSettings
from ge_api.deps import ApiConfig, CoreServices, CurrentUser, DbSession
from ge_api.leaderboard_model_schemas import (
    LeaderboardModelDefault,
    LeaderboardModelPage,
    LeaderboardModelSettingsRead,
    LeaderboardModelSettingsWrite,
    LeaderboardModelSummary,
    ModelGroupAudience,
)
from ge_api.routers.custom_benchmarks import http_error
from ge_api.routers.leaderboard_filters import LeaderboardFilters
from ge_api.routers.round_completion_http import (
    ROUND_COMPLETION_ERRORS,
    completion_preview,
    judge_override,
    round_read,
)
from ge_api.schemas import (
    DatasetLeaderboardProgressRead,
    RoundCompletionRead,
    RoundCompletionRefusalRead,
)
from ge_api.services.benchmark_access import (
    benchmark_access,
    may_launch,
    member_benchmark,
)
from ge_api.services.custom_benchmarks import (
    CustomBenchmarkConflict,
    CustomBenchmarkInvalid,
    CustomBenchmarkNotFound,
    load_owned,
    require_live,
)
from ge_api.services.dataset_groups import DatasetGroupForbidden
from ge_api.services.dataset_reads import publication_exists
from ge_api.services.leaderboard_facets import FacetFilter
from ge_api.services.leaderboard_model_groups import (
    ModelGroupOwner,
    default_audience,
    model_group_context,
    model_group_page,
    read_model_settings,
    read_model_summary,
    saved_setup_ids,
    write_model_settings,
)
from ge_api.services.leaderboard_scoring import BenchmarkRevisionNotFound
from ge_api.services.leaderboard_sort import parse_sort
from ge_api.services.round_completion import (
    RoundCompletion,
    complete_gap,
    model_group_round_gap,
    require_launchable,
)
from ge_core.ports.identity import Principal

router = APIRouter(tags=["leaderboard-model-groups"])


async def _owner(
    session: AsyncSession,
    principal: Principal,
    owner_id: UUID,
    *,
    dataset: bool,
    kind: str = "custom",
    save: bool = False,
) -> ModelGroupOwner:
    """The dataset audience's or benchmark's setup owner, under existing permissions;
    a save locks a live benchmark it may edit."""
    benchmark = None
    if dataset:
        if not await publication_exists(session, owner_id):
            raise CustomBenchmarkNotFound("no such dataset")
    else:
        benchmark = await load_owned(
            session, principal, owner_id, edit=save, for_update=save
        )
        if save:
            require_live(benchmark)
    can_edit, member = True, False
    if benchmark is not None:
        can_edit, member = (
            await session.execute(
                sa.select(
                    benchmark_access(principal, edit=True), member_benchmark(principal)
                ).where(CustomBenchmark.benchmark_id == owner_id)
            )
        ).one()
    return ModelGroupOwner(owner_id, principal, benchmark, kind, can_edit, member)


async def _operation(
    owner_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    *,
    dataset: bool,
    kind: str = "custom",
    body: LeaderboardModelSettingsWrite | None = None,
    save: bool = False,
    settings: bool = False,
    summary: bool = False,
    limit: int = 50,
    offset: int = 0,
    sort: str | None = None,
    filters: FacetFilter | None = None,
):
    """Apply existing owner permissions and serialized optimistic writes."""
    try:
        parsed = parse_sort(sort.split(",") if sort else [])
        owner = await _owner(
            session, principal, owner_id, dataset=dataset, kind=kind, save=save
        )
        if save:
            if not owner.editable():
                raise DatasetGroupForbidden(
                    "only an admin can change public model groups"
                )
            audience = principal.user_id if dataset and kind == "custom" else ""
            await session.execute(
                sa.select(
                    sa.func.pg_advisory_xact_lock(
                        sa.func.hashtext(f"model-groups:{owner_id}:{kind}:{audience}")
                    )
                )
            )
            held = sa.select(LeaderboardModelSettings.id).where(owner.holds())
            # No setup lock: a build stamps only the definition it read. Marking may
            # still wait out a build's clear_mark-to-commit, with this row held.
            await session.execute(held.with_for_update())
        context = await model_group_context(session, owner)
        # Review 4432548044: private callers fix compatible operation flags.
        # FastAPI requires each save/preview's typed body before dispatch.
        if save and body is not None:
            context = await write_model_settings(session, context, body)
            result = await read_model_settings(session, context)
            await session.commit()
            return result
        if settings:
            return await read_model_settings(session, context)
        if summary:
            return read_model_summary(context)
        return await model_group_page(
            session,
            context,
            body=body,
            limit=limit,
            offset=offset,
            sort=parsed,
            filters=filters,
        )
    except DatasetGroupForbidden as exc:
        raise HTTPException(403, detail=str(exc)) from exc
    except BenchmarkRevisionNotFound as exc:
        raise HTTPException(409, detail=str(exc)) from exc
    except (
        CustomBenchmarkNotFound,
        CustomBenchmarkConflict,
        CustomBenchmarkInvalid,
    ) as exc:
        raise http_error(exc) from exc
    except ValueError as exc:
        raise HTTPException(422, detail=str(exc)) from exc


@router.get(
    "/custom-benchmarks/{owner_id}/leaderboard/model-groups/settings",
    response_model=LeaderboardModelSettingsRead,
)
async def benchmark_settings(
    owner_id: UUID, principal: CurrentUser, session: DbSession
):
    """Read one benchmark's independent model-group setup."""
    return await _operation(owner_id, principal, session, dataset=False, settings=True)


@router.get(
    "/custom-benchmarks/{owner_id}/leaderboard/model-groups/summary",
    response_model=LeaderboardModelSummary,
)
async def benchmark_summary(owner_id: UUID, principal: CurrentUser, session: DbSession):
    """Read one benchmark's saved setup without its editor choices."""
    return await _operation(owner_id, principal, session, dataset=False, summary=True)


@router.put(
    "/custom-benchmarks/{owner_id}/leaderboard/model-groups/settings",
    response_model=LeaderboardModelSettingsRead,
)
async def save_benchmark_settings(
    owner_id: UUID,
    body: LeaderboardModelSettingsWrite,
    principal: CurrentUser,
    session: DbSession,
):
    """Replace one editable live benchmark's model-group setup."""
    return await _operation(
        owner_id, principal, session, dataset=False, body=body, save=True
    )


@router.get(
    "/custom-benchmarks/{owner_id}/leaderboard/model-groups",
    response_model=LeaderboardModelPage,
)
async def benchmark_page(
    owner_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    config: ApiConfig,
    limit: Annotated[int, Query(ge=1)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    sort: Annotated[str | None, Query()] = None,
    filters: LeaderboardFilters = None,
):
    """Read every configured group with global ranks and page ordering."""
    return await _operation(
        owner_id,
        principal,
        session,
        dataset=False,
        limit=min(limit, config.max_page_size),
        offset=offset,
        sort=sort,
        filters=filters,
    )


@router.post(
    "/custom-benchmarks/{owner_id}/leaderboard/model-groups/preview",
    response_model=LeaderboardModelPage,
)
async def preview_benchmark(
    owner_id: UUID,
    body: LeaderboardModelSettingsWrite,
    principal: CurrentUser,
    session: DbSession,
):
    """Score a proposed setup without saving it."""
    return await _operation(owner_id, principal, session, dataset=False, body=body)


async def _opening(
    session: AsyncSession, owners: dict[ModelGroupAudience, ModelGroupOwner]
) -> LeaderboardModelDefault:
    """The audience a leaderboard opens on and each audience's saved setup."""
    return LeaderboardModelDefault(
        audience=await default_audience(session, owners),
        settings_ids=await saved_setup_ids(session, owners),
    )


@router.get(
    "/custom-benchmarks/{owner_id}/leaderboard/model-groups/default",
    response_model=LeaderboardModelDefault,
)
async def benchmark_default(owner_id: UUID, principal: CurrentUser, session: DbSession):
    """Open on the benchmark's model groups once one is saved, else on Standard."""
    try:
        benchmark = await load_owned(session, principal, owner_id, edit=False)
    except CustomBenchmarkNotFound as exc:
        raise http_error(exc) from exc
    owners: dict[ModelGroupAudience, ModelGroupOwner] = {
        "custom": ModelGroupOwner(owner_id, principal, benchmark)
    }
    return await _opening(session, owners)


@router.get(
    "/datasets/{owner_id}/leaderboard/model-groups/default",
    response_model=LeaderboardModelDefault,
)
async def dataset_default(owner_id: UUID, principal: CurrentUser, session: DbSession):
    """Open on the viewer's own model groups, then the public ones, else on Standard."""
    if not await publication_exists(session, owner_id):
        raise http_error(CustomBenchmarkNotFound("no such dataset"))
    owners: dict[ModelGroupAudience, ModelGroupOwner] = {
        "custom": ModelGroupOwner(owner_id, principal, None, "custom"),
        "public": ModelGroupOwner(owner_id, principal, None, "public"),
    }
    return await _opening(session, owners)


@router.get(
    "/datasets/{owner_id}/leaderboard/model-groups/settings",
    response_model=LeaderboardModelSettingsRead,
)
async def dataset_settings(
    owner_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    kind: ModelGroupAudience = "custom",
):
    """Read the dataset's public setup or this user's own setup."""
    return await _operation(
        owner_id, principal, session, dataset=True, kind=kind, settings=True
    )


@router.get(
    "/datasets/{owner_id}/leaderboard/model-groups/summary",
    response_model=LeaderboardModelSummary,
)
async def dataset_summary(
    owner_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    kind: ModelGroupAudience = "custom",
):
    """Read the dataset's public or own setup without its editor choices."""
    return await _operation(
        owner_id, principal, session, dataset=True, kind=kind, summary=True
    )


@router.put(
    "/datasets/{owner_id}/leaderboard/model-groups/settings",
    response_model=LeaderboardModelSettingsRead,
)
async def save_dataset_settings(
    owner_id: UUID,
    body: LeaderboardModelSettingsWrite,
    principal: CurrentUser,
    session: DbSession,
    kind: ModelGroupAudience = "custom",
):
    """Save a private setup, or an admin's public setup."""
    return await _operation(
        owner_id, principal, session, dataset=True, kind=kind, body=body, save=True
    )


@router.get(
    "/datasets/{owner_id}/leaderboard/model-groups", response_model=LeaderboardModelPage
)
async def dataset_page(
    owner_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    config: ApiConfig,
    kind: ModelGroupAudience = "custom",
    limit: Annotated[int, Query(ge=1)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    sort: Annotated[str | None, Query()] = None,
    filters: LeaderboardFilters = None,
):
    """Read the dataset audience's model groups from its eligible round pool."""
    return await _operation(
        owner_id,
        principal,
        session,
        dataset=True,
        kind=kind,
        limit=min(limit, config.max_page_size),
        offset=offset,
        sort=sort,
        filters=filters,
    )


@router.post(
    "/datasets/{owner_id}/leaderboard/model-groups/preview",
    response_model=LeaderboardModelPage,
)
async def preview_dataset(
    owner_id: UUID,
    body: LeaderboardModelSettingsWrite,
    principal: CurrentUser,
    session: DbSession,
    kind: ModelGroupAudience = "custom",
):
    """Preview the chosen dataset audience without changing its saved setup."""
    return await _operation(
        owner_id, principal, session, dataset=True, kind=kind, body=body
    )


async def _round_gap_read(
    session: AsyncSession,
    principal: Principal,
    owner_id: UUID,
    *,
    dataset: bool,
    kind: str,
    model_group_id: UUID,
    round_number: int,
    missing_limit: int,
    missing_offset: int,
) -> DatasetLeaderboardProgressRead:
    """One model group's round as the completion panel lists it."""

    async def gap() -> DatasetLeaderboardProgressRead:
        """Read the group's round from its stored page while settled, else score it."""
        owner = await _owner(session, principal, owner_id, dataset=dataset, kind=kind)
        found = await model_group_round_gap(
            session,
            owner,
            model_group_id=model_group_id,
            round_number=round_number,
            missing_limit=missing_limit,
            missing_offset=missing_offset,
        )
        return found.progress

    try:
        return await round_read(gap)
    except CustomBenchmarkNotFound as exc:
        raise http_error(exc) from exc


async def _completion_read(
    session: AsyncSession,
    principal: Principal,
    services: CoreServices,
    owner_id: UUID,
    *,
    dataset: bool,
    kind: str,
    model_group_id: UUID,
    round_number: int,
    page_size: int,
    harness_version: str | None,
    judge: list[str] | None,
    judge_credential_id: UUID | None,
    agent_credential_id: UUID | None,
    include_refusal: bool,
) -> RoundCompletionRead | RoundCompletionRefusalRead:
    """One model group's round replayed with its model locked, on the caller's
    credentials and under the chosen judge, agent credential and CLI version."""
    override = judge_override(judge, judge_credential_id)

    async def plan() -> RoundCompletion:
        """Find the group's round, then plan the work that fills it."""
        owner = await _owner(session, principal, owner_id, dataset=dataset, kind=kind)
        if owner.benchmark is not None:
            require_launchable(
                owner.benchmark,
                can_launch=may_launch(
                    owner.benchmark, can_edit=owner.can_edit, member=owner.member
                ),
            )
        found = await model_group_round_gap(
            session,
            owner,
            model_group_id=model_group_id,
            round_number=round_number,
            missing_limit=page_size,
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
        return await completion_preview(plan, include_refusal=include_refusal)
    except CustomBenchmarkNotFound as exc:
        raise http_error(exc) from exc


@router.get(
    "/custom-benchmarks/{owner_id}/leaderboard/model-groups/round-gap",
    response_model=DatasetLeaderboardProgressRead,
    responses=ROUND_COMPLETION_ERRORS,
)
async def benchmark_round_gap(
    owner_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    config: ApiConfig,
    model_group_id: UUID,
    round_number: Annotated[int, Query(ge=1)],
    missing_limit: Annotated[int, Query(ge=1)] = 20,
    missing_offset: Annotated[int, Query(ge=0)] = 0,
) -> DatasetLeaderboardProgressRead:
    """The tasks a benchmark model group's next round still misses."""
    return await _round_gap_read(
        session,
        principal,
        owner_id,
        dataset=False,
        kind="custom",
        model_group_id=model_group_id,
        round_number=round_number,
        missing_limit=min(missing_limit, config.max_page_size),
        missing_offset=missing_offset,
    )


@router.get(
    "/custom-benchmarks/{owner_id}/leaderboard/model-groups/completion",
    response_model=RoundCompletionRead | RoundCompletionRefusalRead,
    responses=ROUND_COMPLETION_ERRORS,
)
async def benchmark_round_completion(
    owner_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    config: ApiConfig,
    services: CoreServices,
    model_group_id: UUID,
    round_number: Annotated[int, Query(ge=1)],
    harness_version: Annotated[str | None, Query(max_length=128)] = None,
    judge: Annotated[list[str] | None, Query(max_length=8)] = None,
    judge_credential_id: UUID | None = None,
    agent_credential_id: UUID | None = None,
    include_refusal: bool = False,
) -> RoundCompletionRead | RoundCompletionRefusalRead:
    """Run-group requests that complete a benchmark model group's next round."""
    return await _completion_read(
        session,
        principal,
        services,
        owner_id,
        dataset=False,
        kind="custom",
        model_group_id=model_group_id,
        round_number=round_number,
        page_size=config.max_page_size,
        harness_version=harness_version,
        judge=judge,
        judge_credential_id=judge_credential_id,
        agent_credential_id=agent_credential_id,
        include_refusal=include_refusal,
    )


@router.get(
    "/datasets/{owner_id}/leaderboard/model-groups/round-gap",
    response_model=DatasetLeaderboardProgressRead,
    responses=ROUND_COMPLETION_ERRORS,
)
async def dataset_round_gap(
    owner_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    config: ApiConfig,
    model_group_id: UUID,
    round_number: Annotated[int, Query(ge=1)],
    kind: ModelGroupAudience = "custom",
    missing_limit: Annotated[int, Query(ge=1)] = 20,
    missing_offset: Annotated[int, Query(ge=0)] = 0,
) -> DatasetLeaderboardProgressRead:
    """The tasks a dataset audience's model group still misses in its next round."""
    return await _round_gap_read(
        session,
        principal,
        owner_id,
        dataset=True,
        kind=kind,
        model_group_id=model_group_id,
        round_number=round_number,
        missing_limit=min(missing_limit, config.max_page_size),
        missing_offset=missing_offset,
    )


@router.get(
    "/datasets/{owner_id}/leaderboard/model-groups/completion",
    response_model=RoundCompletionRead | RoundCompletionRefusalRead,
    responses=ROUND_COMPLETION_ERRORS,
)
async def dataset_round_completion(
    owner_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    config: ApiConfig,
    services: CoreServices,
    model_group_id: UUID,
    round_number: Annotated[int, Query(ge=1)],
    kind: ModelGroupAudience = "custom",
    harness_version: Annotated[str | None, Query(max_length=128)] = None,
    judge: Annotated[list[str] | None, Query(max_length=8)] = None,
    judge_credential_id: UUID | None = None,
    agent_credential_id: UUID | None = None,
    include_refusal: bool = False,
) -> RoundCompletionRead | RoundCompletionRefusalRead:
    """Run-group requests that complete a dataset model group's next round."""
    return await _completion_read(
        session,
        principal,
        services,
        owner_id,
        dataset=True,
        kind=kind,
        model_group_id=model_group_id,
        round_number=round_number,
        page_size=config.max_page_size,
        harness_version=harness_version,
        judge=judge,
        judge_credential_id=judge_credential_id,
        agent_credential_id=agent_credential_id,
        include_refusal=include_refusal,
    )
