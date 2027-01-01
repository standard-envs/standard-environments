"""Owner-only catalog and draft routes for the hosted Eval Planner."""

from __future__ import annotations

import re
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Body, Depends, HTTPException, Query, status
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StrictBool

from ge_api.deps import (
    CoreServices,
    CurrentUser,
    DbSession,
    Github,
    OptionalGithub,
    Refinement,
    SessionUser,
    get_github_app,
    require_refinement,
)
from ge_api.routers.refinement import _own
from ge_api.routers.refinement_repo_scan import (
    MAX_REPOS,
    SCAN_RESPONSES,
    RepoSelection,
    distinct_selections,
    scanned_repos,
)
from ge_api.services.live_changes import notify_refinement
from ge_api.services.refinement_claim import OwnedWorkflows
from ge_api.services.refinement_service import VERSION_CONFLICT_CODES
from ge_api.services.repo_tree_scan import ScannedRepoTree
from ge_api.services.traces import opens_workflow
from ge_core.ports.identity import Principal

router = APIRouter(
    prefix="/refinement/eval-planner",
    tags=["refinement"],
    dependencies=[Depends(require_refinement)],
    responses={
        404: {"description": "Resource not found or refinement is not set up"},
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


async def _owned_workflow(
    workflow_id: UUID, principal: Principal, session: DbSession
) -> OwnedWorkflows:
    """Name a workflow only when the caller owns it."""
    if await opens_workflow(session, principal, workflow_id) is not True:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Workflow not found")
    return OwnedWorkflows(principal.user_id, (workflow_id,))


@router.get("/traces")
async def eval_planner_traces(
    workflow_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    refinement: Refinement,
    lane: str | None = None,
    run: str | None = None,
    q: str = "",
    limit: Annotated[int, Query(ge=1)] = 20,
) -> dict[str, Any]:
    """Find imported traces for one owned workflow."""
    claim = await _owned_workflow(workflow_id, principal, session)
    await session.commit()
    params: dict[str, str | int | list[str]] = {
        "workflow_id": str(workflow_id),
        "q": _search_text(q),
        "limit": limit,
    }
    if lane is not None:
        params["lane"] = _search_text(lane)
    if run is not None:
        params["run"] = _search_text(run)
    return await refinement.read(
        principal.user_id,
        claim,
        "/v1/eval-planner/traces",
        params,
        missing="Workflow not found",
        may_act=False,
        unprocessable=True,
    )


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
    claim: OwnedWorkflows | None = None,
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
        claim or _own(user_id),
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


@router.post("/plans/{plan_id}/scope", responses=_CONFLICT)
async def scope_eval_plan(
    plan_id: PlanId,
    body: dict[str, Any],
    principal: SessionUser,
    session: DbSession,
    refinement: Refinement,
) -> dict[str, Any]:
    """Save the scope, naming an owned workflow when selected."""
    claim = None
    workflow = body.get("workflow_id")
    if workflow is not None:
        try:
            if not isinstance(workflow, str):
                raise ValueError
            workflow_id = UUID(workflow)
        except ValueError:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT, "Invalid workflow"
            ) from None
        claim = await _owned_workflow(workflow_id, principal, session)
        await session.commit()
        body = {**body, "workflow_id": str(workflow_id)}
    return await _press(
        principal.user_id,
        session,
        refinement,
        f"/v1/eval-planner/plans/{plan_id}/scope",
        body,
        missing=MISSING,
        claim=claim,
    )


@router.post("/plans/{plan_id}/convert", responses=_CONFLICT)
async def convert_eval_plan(
    plan_id: PlanId,
    body: dict[str, Any],
    principal: SessionUser,
    session: DbSession,
    refinement: Refinement,
) -> dict[str, Any]:
    """Recompute a draft's conversion."""
    return await _press(
        principal.user_id,
        session,
        refinement,
        f"/v1/eval-planner/plans/{plan_id}/convert",
        body,
        missing=MISSING,
    )


@router.post("/plans/{plan_id}/checks", responses=_CONFLICT)
async def check_eval_plan(
    plan_id: PlanId,
    body: dict[str, Any],
    principal: SessionUser,
    session: DbSession,
    refinement: Refinement,
) -> dict[str, Any]:
    """Record a check on a draft."""
    return await _press(
        principal.user_id,
        session,
        refinement,
        f"/v1/eval-planner/plans/{plan_id}/checks",
        body,
        missing=MISSING,
    )


@router.post("/plans/{plan_id}/brief", responses=_CONFLICT)
async def brief_eval_plan(
    plan_id: PlanId,
    principal: CurrentUser,
    refinement: Refinement,
    body: Annotated[dict[str, Any] | None, Body()] = None,
) -> dict[str, Any]:
    """Render a draft's handoff brief without saving it."""
    return await refinement.preview(
        principal.user_id,
        f"/v1/eval-planner/plans/{plan_id}/brief",
        body,
        missing=MISSING,
    )


@router.post("/plans/{plan_id}/scaffold-preview", responses=_CONFLICT)
async def scaffold_eval_plan(
    plan_id: PlanId,
    principal: CurrentUser,
    refinement: Refinement,
    body: Annotated[dict[str, Any] | None, Body()] = None,
) -> dict[str, Any]:
    """Render the builder scaffold without saving it."""
    return await refinement.preview(
        principal.user_id,
        f"/v1/eval-planner/plans/{plan_id}/scaffold-preview",
        body,
        missing=MISSING,
    )


@router.post("/plans/{plan_id}/gym-preview", responses=_CONFLICT)
async def gym_eval_plan(
    plan_id: PlanId,
    principal: CurrentUser,
    refinement: Refinement,
    body: Annotated[dict[str, Any] | None, Body()] = None,
) -> dict[str, Any]:
    """Render gym files without saving them."""
    return await refinement.preview(
        principal.user_id,
        f"/v1/eval-planner/plans/{plan_id}/gym-preview",
        body,
        missing=MISSING,
    )


class PlannerSource(RepoSelection):
    """One repository or folder that the owner wants to scan."""

    role: str | None = None

    def identity(self) -> tuple[UUID, None, str | None]:
        """Planner matches a source by connection and folder across branch changes."""
        return self.repo_source_id, None, self.folder or None

    def payload(self, tree: ScannedRepoTree) -> dict[str, Any]:
        """The service adds the folder to the logical path and accepts no links."""
        return {**super().payload(tree), "folder": tree.folder, "symlinks": []}


class BlankPlan(BaseModel):
    """Leave validation of blank draft metadata to the service."""

    model_config = ConfigDict(extra="allow")
    sources: None = None


class PlanScan(BaseModel):
    """Scan a nonempty set of connected sources for one owner action."""

    model_config = ConfigDict(extra="forbid")
    request_id: UUID
    sources: Annotated[
        list[PlannerSource],
        Field(min_length=1, max_length=MAX_REPOS),
        AfterValidator(distinct_selections),
    ]
    auto_convert: StrictBool = True


class CreateScannedPlan(PlanScan):
    """Initial draft metadata and scope for a repository scan."""

    name: str = ""
    plan_id: Annotated[str, Field(pattern=f"^{PLAN_ID.pattern}$")] | None = None
    description: str = ""
    base_gym: str | None = None
    goal: str | None = None
    preset: str | None = None


class RescanPlan(PlanScan):
    """Replace the sources of the draft version the owner read."""

    expected_version: int = Field(strict=True, ge=0)


_SCAN_RESPONSES = {
    **_CONFLICT,
    **SCAN_RESPONSES,
    409: {**_CONFLICT[409], "description": "Repository unavailable or draft conflict"},
}


async def _scan_plan(
    body: PlanScan,
    principal: SessionUser,
    session: DbSession,
    services: CoreServices,
    github: Github,
    refinement: Refinement,
    plan_id: str | None = None,
) -> dict[str, Any]:
    """Send the complete set of pinned sources under the acting owner's claim."""
    path = "/v1/eval-planner/plans"
    if plan_id is not None:
        path += f"/{plan_id}/rescan"
    async with scanned_repos(
        principal, session, services, github, body.sources
    ) as sources:
        data = body.model_dump(mode="json", exclude={"sources"}, exclude_unset=True)
        return await _press(
            principal.user_id,
            session,
            refinement,
            path,
            {**data, "sources": sources},
            missing=MISSING,
        )


@router.post("/plans", responses=_SCAN_RESPONSES)
async def create_eval_plan(
    body: BlankPlan | CreateScannedPlan,
    principal: SessionUser,
    session: DbSession,
    refinement: Refinement,
    services: CoreServices,
    github: OptionalGithub,
) -> dict[str, Any]:
    """Create a blank draft or scan connected GitHub repositories."""
    if isinstance(body, BlankPlan):
        return await _press(
            principal.user_id,
            session,
            refinement,
            "/v1/eval-planner/plans",
            body.model_dump(exclude={"sources"}),
        )
    return await _scan_plan(
        body, principal, session, services, await get_github_app(github), refinement
    )


@router.post("/plans/{plan_id}/rescan", responses=_SCAN_RESPONSES)
async def rescan_eval_plan(
    plan_id: PlanId,
    body: RescanPlan,
    principal: SessionUser,
    session: DbSession,
    refinement: Refinement,
    services: CoreServices,
    github: Github,
) -> dict[str, Any]:
    """Rescan connected GitHub repositories for a versioned draft."""
    return await _scan_plan(
        body, principal, session, services, github, refinement, plan_id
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
