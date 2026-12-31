"""Ranked benchmark and task searches over the same authorized evidence."""

import hmac
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field, FiniteFloat

from ge_api.deps import ApiConfig, OptionalUser
from ge_api.services import signed_tokens
from ge_api.services.search_v2_projection import SearchSurface
from ge_api.services.search_v2_query import (
    BenchmarkHit,
    InvalidSearchCursor,
    SearchV2Page,
    SearchV2Query,
    StaleSearchCursor,
    TaskHit,
    query_search_v2,
)
from ge_api.services.search_v2_reader import (
    SearchV2RequestRevision,
    SearchV2Unavailable,
)
from ge_api.settings import ApiSettings
from ge_core.ports.identity import Principal


class SearchParams(BaseModel):
    """Repeat values to match any within an axis. Combine axes on one task."""

    q: str = ""
    app_slug: tuple[str, ...] = ()
    mcp: tuple[str, ...] = ()
    domain: tuple[str, ...] = ()
    capability: tuple[str, ...] = ()
    difficulty: tuple[str, ...] = ()
    empirical_difficulty: tuple[str, ...] = ()
    min_runtime_sec: FiniteFloat | None = Field(None, ge=0)
    max_runtime_sec: FiniteFloat | None = Field(None, ge=0)
    limit: int = Field(50, ge=1)
    cursor: str | None = None


class BenchmarkSearchParams(SearchParams):
    """Signed-in clients can load publication summaries through Zero."""

    omit_display_metrics: bool = Field(
        False, description="Return null benchmark summaries when signed in."
    )


class TaskSearchParams(SearchParams):
    """Optionally limit results to the exact versions pinned by a publication."""

    dataset_id: UUID | None = None


class RankedPage[Hit](BaseModel):
    """The ranked page with totals and facet counts across the full match set."""

    items: tuple[Hit, ...]
    total: int
    facets: dict[str, dict[str | float, int]]
    revision: SearchV2RequestRevision
    next_cursor: str | None


class SearchErrorDetail(BaseModel):
    """Tell clients when to restart paging or retry later."""

    code: Literal["invalid_cursor", "stale_cursor", "search_unavailable"]
    message: str


class SearchError(BaseModel):
    """FastAPI error envelope for ranked search."""

    detail: SearchErrorDetail


router = APIRouter(
    prefix="/search",
    tags=["search"],
    responses={
        400: {"model": SearchError, "description": "Invalid or altered cursor."},
        409: {"model": SearchError, "description": "Search changed. Restart paging."},
        503: {"model": SearchError, "description": "Ranked search is unavailable."},
    },
)


def _signing_key(settings: ApiSettings) -> bytes:
    """Derive a search-only key independently of the Zero enable flag."""
    try:
        secret = signed_tokens.signing_key(
            settings.search_cursor_signing_secret or settings.zero_signing_secret,
            unset="Missing key",
            short="Short key",
        )
    except HTTPException as exc:
        raise SearchV2Unavailable() from exc
    return hmac.digest(secret.encode(), b"ge-api/search-v2/cursor/v1", "sha256")


async def _search(
    request: Request,
    settings: ApiSettings,
    principal: Principal | None,
    params: SearchParams,
    surface: SearchSurface,
    dataset_id: UUID | None = None,
    *,
    omit_display_metrics: bool = False,
) -> SearchV2Page:
    """Delegate ranking and access checks to one request-scoped query."""
    query = SearchV2Query(
        surface=surface,
        q=params.q,
        dataset_id=dataset_id,
        apps=params.app_slug,
        mcps=params.mcp,
        domains=params.domain,
        capabilities=params.capability,
        difficulty=params.difficulty,
        empirical_difficulty=params.empirical_difficulty,
        min_runtime_sec=params.min_runtime_sec,
        max_runtime_sec=params.max_runtime_sec,
    )
    holder = getattr(request.app.state, "search_v2_holder", None)
    try:
        if holder is None:
            raise SearchV2Unavailable()
        return await query_search_v2(
            holder,
            request.app.state.sessionmaker,
            query,
            principal=principal,
            limit=min(params.limit, settings.max_page_size),
            signing_key=_signing_key(settings),
            cursor=params.cursor,
            omit_display_metrics=omit_display_metrics,
        )
    except SearchV2Unavailable as exc:
        raise HTTPException(
            503, detail={"code": "search_unavailable", "message": exc.detail}
        ) from exc
    except StaleSearchCursor as exc:
        raise HTTPException(
            409, detail={"code": "stale_cursor", "message": str(exc)}
        ) from exc
    except InvalidSearchCursor as exc:
        raise HTTPException(
            400, detail={"code": "invalid_cursor", "message": str(exc)}
        ) from exc


@router.get("/benchmarks", response_model=RankedPage[BenchmarkHit])
async def search_benchmarks(
    request: Request,
    settings: ApiConfig,
    principal: OptionalUser,
    params: Annotated[BenchmarkSearchParams, Query()],
) -> SearchV2Page:
    """Rank current publications by direct evidence and visible task matches."""
    return await _search(
        request,
        settings,
        principal,
        params,
        SearchSurface.BENCHMARK,
        omit_display_metrics=params.omit_display_metrics,
    )


@router.get("/tasks", response_model=RankedPage[TaskHit])
async def search_tasks(
    request: Request,
    settings: ApiConfig,
    principal: OptionalUser,
    params: Annotated[TaskSearchParams, Query()],
) -> SearchV2Page:
    """Rank visible tasks globally or within a publication's pinned versions."""
    return await _search(
        request, settings, principal, params, SearchSurface.TASK, params.dataset_id
    )
