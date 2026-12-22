"""What the refinement service knows of the caller's workflows (ADR-0086). Each route
builds its own call: nothing the browser sends becomes an address or a header."""

from __future__ import annotations

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status

from ge_api.deps import CurrentUser, DbSession, Refinement, require_refinement
from ge_api.services.refinement_claim import OwnedWorkflows, for_claims
from ge_api.services.traces import readable_workflow_owners

router = APIRouter(
    prefix="/refinement",
    tags=["refinement"],
    dependencies=[Depends(require_refinement)],
    responses={
        404: {"description": "Workflow not found, or refinement is not set up"},
        503: {"description": "Refinement is unavailable"},
    },
)


async def _one_workflow(
    workflow_id: UUID, principal: CurrentUser, session: DbSession
) -> OwnedWorkflows:
    """The one workflow a claim will name, once the caller is known to read it."""
    found = for_claims(await readable_workflow_owners(session, principal, workflow_id))
    # A slow service must not hold one of the app's few database connections.
    await session.commit()
    if not found:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Workflow not found")
    return found[0]


OneWorkflow = Annotated[OwnedWorkflows, Depends(_one_workflow)]


@router.get(
    "/workflows",
    response_model=list[dict[str, Any]],
    summary="Refinement records of every workflow the caller can read",
)
async def list_refinement(
    principal: CurrentUser, session: DbSession, refinement: Refinement
) -> list[dict[str, Any]]:
    """The service's documents, one for each owner and each 200 of their workflows. One
    that fails fails them all: a missing one would show its workflows as not refined."""
    found = for_claims(await readable_workflow_owners(session, principal))
    await session.commit()
    return await refinement.read_each(principal.user_id, found, "/v1/workflows")


@router.get(
    "/workflows/{workflow_id}",
    response_model=dict[str, Any],
    summary="One workflow's refinement records",
)
async def get_refinement(
    workflow_id: UUID,
    workflow: OneWorkflow,
    principal: CurrentUser,
    refinement: Refinement,
) -> dict[str, Any]:
    """The service's document for one workflow, with empty lists when it has none."""
    return await refinement.read(
        principal.user_id, workflow, f"/v1/workflows/{workflow_id}"
    )


@router.get(
    "/workflows/{workflow_id}/events",
    response_model=dict[str, Any],
    summary="One workflow's refinement events, newest first",
)
async def list_refinement_events(
    workflow_id: UUID,
    workflow: OneWorkflow,
    principal: CurrentUser,
    refinement: Refinement,
    before: UUID | None = None,
    limit: Annotated[int | None, Query(ge=1, le=2**63 - 1)] = None,
) -> dict[str, Any]:
    """A page of the service's events: those older than the event *before*, as many as
    the service chooses when *limit* is absent."""
    # `limit` is any count Postgres takes, not a limit of ours.
    asked = {"before": str(before) if before else None, "limit": limit}
    return await refinement.read(
        principal.user_id,
        workflow,
        f"/v1/workflows/{workflow_id}/events",
        {name: value for name, value in asked.items() if value is not None},
    )
