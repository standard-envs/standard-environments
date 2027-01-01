"""Owner-only catalog and draft routes for the hosted Eval Planner."""

from __future__ import annotations

import re
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, status

from ge_api.deps import (
    CurrentUser,
    DbSession,
    Refinement,
    SessionUser,
    require_refinement,
)
from ge_api.routers.refinement import _own
from ge_api.services.live_changes import notify_refinement
from ge_api.services.refinement_service import VERSION_CONFLICT_CODES

router = APIRouter(
    prefix="/refinement/eval-planner",
    tags=["refinement"],
    dependencies=[Depends(require_refinement)],
    responses={
        404: {"description": "Plan not found or refinement is not set up"},
        422: {
            "description": "Request validation errors or a service refusal",
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "required": ["detail"],
                        "properties": {
                            "detail": {
                                "oneOf": [
                                    {"type": "string"},
                                    {
                                        "type": "array",
                                        "items": {
                                            "type": "object",
                                            "required": ["loc", "msg", "type"],
                                            "properties": {
                                                "loc": {
                                                    "type": "array",
                                                    "items": {
                                                        "oneOf": [
                                                            {"type": "string"},
                                                            {"type": "integer"},
                                                        ]
                                                    },
                                                },
                                                "msg": {"type": "string"},
                                                "type": {"type": "string"},
                                            },
                                        },
                                    },
                                ]
                            }
                        },
                    }
                }
            },
        },
        503: {"description": "Refinement is unavailable"},
    },
)
PLAN_ID = re.compile(r"[a-z0-9][a-z0-9_-]*")
MISSING = "Plan not found"
_CONFLICT: dict[int | str, dict[str, Any]] = {
    409: {
        "description": "A stale draft version or a conflicting request",
        "content": {
            "application/json": {
                "schema": {
                    "type": "object",
                    "required": ["detail"],
                    "properties": {
                        "detail": {
                            "oneOf": [
                                {"type": "string"},
                                {
                                    "type": "object",
                                    "required": ["error", "summary"],
                                    "properties": {
                                        "error": {
                                            "type": "string",
                                            "enum": list(VERSION_CONFLICT_CODES),
                                        },
                                        "summary": {"type": "string"},
                                        "version": {"type": "integer"},
                                    },
                                },
                            ]
                        }
                    },
                }
            }
        },
    }
}


def _plan_id(plan_id: str) -> str:
    """Refuse identifiers the planner service cannot use."""
    if PLAN_ID.fullmatch(plan_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, MISSING)
    return plan_id


PlanId = Annotated[str, Depends(_plan_id)]


def _search_text(value: str) -> str:
    """Reject text the planner service cannot store."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "Invalid search"
        ) from None
    if "\0" in value:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Invalid search")
    return value


@router.get("/catalog")
async def eval_planner_catalog(
    principal: CurrentUser, refinement: Refinement
) -> dict[str, Any]:
    """Read the shared planner catalog under the caller's claim."""
    return await refinement.read(
        principal.user_id,
        _own(principal.user_id),
        "/v1/eval-planner/catalog",
        may_act=False,
        unprocessable=True,
    )


@router.get("/catalog/search")
async def eval_planner_search(
    principal: CurrentUser,
    refinement: Refinement,
    q: str = "",
    tier: str = "all",
    backend: str = "all",
    limit: Annotated[int, Query(ge=1)] = 60,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    """Search the catalog with the service's filters."""
    return await refinement.read(
        principal.user_id,
        _own(principal.user_id),
        "/v1/eval-planner/catalog/search",
        {
            "q": _search_text(q),
            "tier": _search_text(tier),
            "backend": _search_text(backend),
            "limit": limit,
            "offset": offset,
        },
        may_act=False,
        unprocessable=True,
    )


@router.get("/plans")
async def eval_planner_plans(
    principal: CurrentUser, refinement: Refinement
) -> dict[str, Any]:
    """List the caller's planner drafts."""
    return await refinement.read(
        principal.user_id,
        _own(principal.user_id),
        "/v1/eval-planner/plans",
        may_act=False,
        unprocessable=True,
    )


@router.get("/plans/{plan_id}")
async def eval_planner_plan(
    plan_id: PlanId, principal: CurrentUser, refinement: Refinement
) -> dict[str, Any]:
    """Read a draft and its version."""
    return await refinement.read(
        principal.user_id,
        _own(principal.user_id),
        f"/v1/eval-planner/plans/{plan_id}",
        missing=MISSING,
        may_act=False,
        unprocessable=True,
    )


async def _press(
    user_id: str,
    session: DbSession,
    refinement: Refinement,
    path: str,
    body: dict[str, Any],
    *,
    missing: str | None = None,
) -> dict[str, Any]:
    """Send a draft action and notify its owner's open pages."""
    told = False

    async def tell(_rounds: list[str]) -> None:
        """Commit the owner's eval notice."""
        nonlocal told
        told = True
        await notify_refinement(session, evals_of=user_id)
        await session.commit()

    document = await refinement.write(
        user_id,
        _own(user_id),
        path,
        body,
        tell,
        missing=missing,
        may_act=True,
        conflict_version=True,
    )
    if not told:
        await tell([])
    return document


@router.post("/plans", responses=_CONFLICT)
async def create_eval_plan(
    body: dict[str, Any],
    principal: SessionUser,
    session: DbSession,
    refinement: Refinement,
) -> dict[str, Any]:
    """Create a planner draft."""
    return await _press(
        principal.user_id, session, refinement, "/v1/eval-planner/plans", body
    )


@router.post("/plans/{plan_id}/update", responses=_CONFLICT)
async def update_eval_plan(
    plan_id: PlanId,
    body: dict[str, Any],
    principal: SessionUser,
    session: DbSession,
    refinement: Refinement,
) -> dict[str, Any]:
    """Save edits against the version the owner read."""
    return await _press(
        principal.user_id,
        session,
        refinement,
        f"/v1/eval-planner/plans/{plan_id}/update",
        body,
        missing=MISSING,
    )


@router.post("/plans/{plan_id}/delete", responses=_CONFLICT)
async def delete_eval_plan(
    plan_id: PlanId,
    body: dict[str, Any],
    principal: SessionUser,
    session: DbSession,
    refinement: Refinement,
) -> dict[str, Any]:
    """Discard a confirmed draft."""
    return await _press(
        principal.user_id,
        session,
        refinement,
        f"/v1/eval-planner/plans/{plan_id}/delete",
        body,
        missing=MISSING,
    )
