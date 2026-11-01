"""Independent model-group settings, previews and ranked leaderboard pages."""

import asyncio
from collections.abc import Callable, Coroutine
from typing import Annotated, Any, Literal
from uuid import UUID

import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.routing import APIRoute

from ge_api import leaderboard_admission
from ge_api.db.tables import CustomBenchmark, LeaderboardModelSettings
from ge_api.deps import ApiConfig, CurrentUser, DbSession
from ge_api.leaderboard_model_schemas import (
    MAX_MODEL_GROUP_REQUEST_BYTES,
    LeaderboardModelPage,
    LeaderboardModelSettingsRead,
    LeaderboardModelSettingsWrite,
)
from ge_api.routers.custom_benchmarks import http_error
from ge_api.services.benchmark_access import benchmark_access
from ge_api.services.custom_benchmarks import (
    CustomBenchmarkConflict,
    CustomBenchmarkInvalid,
    CustomBenchmarkNotFound,
    load_owned,
    require_live,
)
from ge_api.services.dataset_groups import DatasetGroupForbidden
from ge_api.services.dataset_reads import publication_exists
from ge_api.services.leaderboard_model_groups import (
    ModelGroupOwner,
    model_group_context,
    model_group_page,
    prepare_personal_model_settings,
    read_model_settings,
    write_model_settings,
)
from ge_api.services.leaderboard_scoring import BenchmarkRevisionNotFound
from ge_api.services.leaderboard_sort import parse_sort


class ModelGroupRoute(APIRoute):
    """Bound setup writes before FastAPI buffers and parses their JSON."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        """Apply the shared preview/save body cap without changing read routes."""
        handler = super().get_route_handler()

        async def bounded(request: Request) -> Response:
            """Count streamed bytes even without an honest Content-Length."""
            if request.method in {"POST", "PUT"}:
                detail = "Model group requests must be at most 5 MiB."
                declared = request.headers.get("content-length", "")
                significant = declared.lstrip("0") if declared.isdecimal() else ""
                maximum = str(MAX_MODEL_GROUP_REQUEST_BYTES)
                if len(significant) > len(maximum) or (
                    len(significant) == len(maximum) and significant > maximum
                ):
                    raise HTTPException(413, detail)
                chunks: list[bytes] = []
                size = 0
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > MAX_MODEL_GROUP_REQUEST_BYTES:
                        raise HTTPException(413, detail)
                    chunks.append(chunk)
                request._body = b"".join(chunks)
            return await handler(request)

        return bounded


router = APIRouter(tags=["leaderboard-model-groups"], route_class=ModelGroupRoute)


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
    limit: int = 50,
    offset: int = 0,
    sort: str | None = None,
):
    """Apply existing owner permissions, admission and serialized optimistic writes."""
    slot = leaderboard_admission.PRINCIPAL_SLOTS.setdefault(
        principal.user_id, asyncio.Semaphore(1)
    )
    try:
        parsed = parse_sort(sort.split(",") if sort else [])
        async with leaderboard_admission.admission(slot):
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
            can_edit = True
            if benchmark is not None:
                can_edit = bool(
                    await session.scalar(
                        sa.select(
                            sa.exists().where(
                                CustomBenchmark.benchmark_id == owner_id,
                                benchmark_access(principal, edit=True),
                            )
                        )
                    )
                )
            owner = ModelGroupOwner(owner_id, principal, benchmark, kind, can_edit)
            if save:
                if not owner.editable():
                    raise DatasetGroupForbidden(
                        "only an admin can change public model groups"
                    )
                audience = principal.user_id if dataset and kind == "custom" else ""
                await session.execute(
                    sa.select(
                        sa.func.pg_advisory_xact_lock(
                            sa.func.hashtext(
                                f"model-groups:{owner_id}:{kind}:{audience}"
                            )
                        )
                    )
                )
                await session.execute(
                    sa.select(LeaderboardModelSettings.id)
                    .where(owner.holds())
                    .with_for_update()
                )
            context = await model_group_context(session, owner)
            # Review 4432548044: private callers fix compatible operation flags.
            # FastAPI requires each save/preview's typed body before dispatch.
            if save and body is not None:
                context = await write_model_settings(session, context, body)
                if owner.personal():
                    context = await prepare_personal_model_settings(session, owner)
                result = await read_model_settings(session, context)
                await session.commit()
                return result
            if settings:
                return await read_model_settings(session, context)
            if owner.personal() and body is None:
                context = await prepare_personal_model_settings(session, owner)
            return await model_group_page(
                session, context, body=body, limit=limit, offset=offset, sort=parsed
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


@router.get(
    "/datasets/{owner_id}/leaderboard/model-groups/settings",
    response_model=LeaderboardModelSettingsRead,
)
async def dataset_settings(
    owner_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    kind: Literal["custom", "public"] = "custom",
):
    """Read the dataset's public setup or this user's own setup."""
    return await _operation(
        owner_id, principal, session, dataset=True, kind=kind, settings=True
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
    kind: Literal["custom", "public"] = "custom",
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
    kind: Literal["custom", "public"] = "custom",
    limit: Annotated[int, Query(ge=1)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    sort: Annotated[str | None, Query()] = None,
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
    kind: Literal["custom", "public"] = "custom",
):
    """Preview the chosen dataset audience without changing its saved setup."""
    return await _operation(
        owner_id, principal, session, dataset=True, kind=kind, body=body
    )
