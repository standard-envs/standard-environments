"""Shared HTTP response and error mapping for follow-origin setting routes."""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException, status

from ge_api.schemas import FollowOriginRead
from ge_api.services.follow_origin import (
    FollowOriginForbidden,
    FollowOriginMissing,
    FollowOriginRefused,
    FollowOriginState,
)

FOLLOW_ORIGIN_ERRORS: dict[int | str, dict[str, Any]] = {
    403: {"description": "Only the owner may change this follow-origin setting"},
    404: {"description": "No visible fork or custom benchmark has this id"},
    409: {"description": "This row cannot change its follow-origin setting"},
}


def follow_origin_http_error(exc: Exception) -> HTTPException:
    """Map follow-origin service refusals to 404, 403, or 409."""
    code = {
        FollowOriginMissing: status.HTTP_404_NOT_FOUND,
        FollowOriginForbidden: status.HTTP_403_FORBIDDEN,
        FollowOriginRefused: status.HTTP_409_CONFLICT,
    }.get(type(exc), status.HTTP_409_CONFLICT)
    return HTTPException(code, detail=str(exc))


def follow_origin_read(state: FollowOriginState) -> FollowOriginRead:
    """Serialize `FollowOriginState` to the HTTP response model."""
    return FollowOriginRead(
        follow_origin=state.follow_origin,
        effective_follow_origin=state.effective_follow_origin,
    )
