"""Owner-scoped read endpoints for the caller's indexed gateway call records."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime
from typing import Annotated, Any, Final

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from ge_api.deps import ApiConfig, CurrentUser, DbSession
from ge_api.schemas import (
    GatewayCallRecordPage,
    GatewayCallRecordRead,
    GatewayCallSessionPage,
)
from ge_api.services.gateway_calls import (
    GatewayCallKeyKind,
    GatewayCallOrder,
    GatewayCallQueryTimedOut,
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
# PR #3857 (2026-12-11, Codex P2/OCR): bound concurrent /records & /sessions reads.
MAX_GATEWAY_CALL_READS_PER_USER: Final = 2
_READ_RETRY_AFTER: Final = "5"


async def _gateway_call_read_slot(
    request: Request, principal: CurrentUser, settings: ApiConfig
) -> AsyncIterator[None]:
    """Bound in-flight gateway-call reads per user and pool share before DB checkout."""
    capacity = settings.database_pool_size + settings.database_max_overflow
    unlimited = settings.database_pool_size == 0 or settings.database_max_overflow == -1
    global_limit: int | None = None if unlimited else capacity // 2
    if global_limit is not None and global_limit < 1:
        raise HTTPException(
            status_code=503,
            detail="gateway call reads unavailable; contact an administrator",
        )
    # Per process by design (matches deps.py / ADR-0013 single uvicorn process).
    in_flight: dict[str, int] | None = getattr(
        request.app.state, "gateway_call_reads_in_flight", None
    )
    if in_flight is None:
        in_flight = {}
        request.app.state.gateway_call_reads_in_flight = in_flight
    user_held = in_flight.get(principal.user_id, 0)
    if user_held >= MAX_GATEWAY_CALL_READS_PER_USER:
        raise HTTPException(
            status_code=429,
            detail=(
                f"at most {MAX_GATEWAY_CALL_READS_PER_USER} gateway call reads "
                "in flight per user; retry shortly"
            ),
            headers={"Retry-After": _READ_RETRY_AFTER},
        )
    if global_limit is not None and sum(in_flight.values()) >= global_limit:
        raise HTTPException(
            status_code=429,
            detail="gateway call reads are busy; retry shortly",
            headers={"Retry-After": _READ_RETRY_AFTER},
        )
    in_flight[principal.user_id] = user_held + 1
    try:
        yield
    finally:
        left = in_flight.get(principal.user_id, 1) - 1
        if left > 0:
            in_flight[principal.user_id] = left
        else:
            in_flight.pop(principal.user_id, None)


@router.get(
    "/records",
    response_model=GatewayCallRecordPage,
    summary="List your indexed gateway call records",
    responses=_RESPONSES,
    dependencies=[Depends(_gateway_call_read_slot)],
)
async def get_gateway_call_records(
    principal: CurrentUser,
    session: DbSession,
    settings: ApiConfig,
    se_key_prefix: Annotated[str | None, Query()] = None,
    key_kind: Annotated[GatewayCallKeyKind | None, Query()] = None,
    session_id: Annotated[str | None, Query(alias="session")] = None,
    run_summary_id: Annotated[str | None, Query()] = None,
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
        run_summary_id=run_summary_id,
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
    except GatewayCallQueryTimedOut as exc:
        raise HTTPException(
            status_code=503,
            detail=str(exc),
            headers={"Retry-After": _READ_RETRY_AFTER},
        ) from exc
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
    dependencies=[Depends(_gateway_call_read_slot)],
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
    except GatewayCallQueryTimedOut as exc:
        raise HTTPException(
            status_code=503,
            detail=str(exc),
            headers={"Retry-After": _READ_RETRY_AFTER},
        ) from exc
    return GatewayCallSessionPage(
        items=items, limit=effective_limit, next_cursor=next_cursor
    )
