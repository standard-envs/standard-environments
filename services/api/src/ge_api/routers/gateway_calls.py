"""Owner-scoped read endpoints for the caller's indexed gateway call records."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query

from ge_api.deps import ApiConfig, CurrentUser, DbSession
from ge_api.schemas import (
    GatewayCallRecordPage,
    GatewayCallRecordRead,
    GatewayCallSessionPage,
)
from ge_api.services.gateway_calls import (
    GatewayCallKeyKind,
    GatewayCallOrder,
    GatewayCallRecordFilters,
    GatewayCallStatus,
    InvalidGatewayCallCursor,
    list_gateway_call_records,
    list_gateway_call_sessions,
)

router = APIRouter(prefix="/settings/gateway-calls", tags=["settings"])
_RESPONSES: dict[int | str, dict[str, Any]] = {
    422: {"description": "Invalid query parameter or pagination cursor"}
}


@router.get(
    "/records",
    response_model=GatewayCallRecordPage,
    summary="List your indexed gateway call records",
    responses=_RESPONSES,
)
async def get_gateway_call_records(
    principal: CurrentUser,
    session: DbSession,
    settings: ApiConfig,
    se_key_prefix: Annotated[str | None, Query()] = None,
    key_kind: Annotated[GatewayCallKeyKind | None, Query()] = None,
    session_id: Annotated[str | None, Query(alias="session")] = None,
    saved_key: Annotated[str | None, Query()] = None,
    model: Annotated[str | None, Query()] = None,
    status: Annotated[GatewayCallStatus | None, Query()] = None,
    started_after: Annotated[datetime | None, Query()] = None,
    created_after: Annotated[datetime | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
    order: Annotated[GatewayCallOrder, Query()] = "desc",
    limit: Annotated[int, Query(ge=1)] = 50,
) -> GatewayCallRecordPage:
    """Return one owner-only page ordered by `(created_at, object_name)`."""
    effective_limit = min(limit, settings.max_page_size)
    filters = GatewayCallRecordFilters(
        se_key_prefix=se_key_prefix,
        key_kind=key_kind,
        session_id=session_id,
        saved_key=saved_key,
        model=model,
        status=status,
        started_after=started_after,
        created_after=created_after,
    )
    try:
        rows, next_cursor = await list_gateway_call_records(
            session,
            principal.user_id,
            filters=filters,
            cursor=cursor,
            order=order,
            limit=effective_limit,
        )
    except InvalidGatewayCallCursor as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return GatewayCallRecordPage(
        items=[GatewayCallRecordRead.model_validate(row) for row in rows],
        limit=effective_limit,
        next_cursor=next_cursor,
    )


@router.get(
    "/sessions",
    response_model=GatewayCallSessionPage,
    summary="List your grouped gateway call sessions",
    responses=_RESPONSES,
)
async def get_gateway_call_sessions(
    principal: CurrentUser,
    session: DbSession,
    settings: ApiConfig,
    se_key_prefix: Annotated[str | None, Query()] = None,
    key_kind: Annotated[GatewayCallKeyKind | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1)] = 50,
) -> GatewayCallSessionPage:
    """Return one owner-only page of sessions grouped by `(se_key_prefix, session)`."""
    effective_limit = min(limit, settings.max_page_size)
    try:
        items, next_cursor = await list_gateway_call_sessions(
            session,
            principal.user_id,
            se_key_prefix=se_key_prefix,
            key_kind=key_kind,
            cursor=cursor,
            limit=effective_limit,
        )
    except InvalidGatewayCallCursor as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return GatewayCallSessionPage(
        items=items, limit=effective_limit, next_cursor=next_cursor
    )
