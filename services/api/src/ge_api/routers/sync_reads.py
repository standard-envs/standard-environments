"""Dedicated authentication bridge for the optional Zero read replica."""

from fastapi import APIRouter, HTTPException, Request, Response

from ge_api.deps import ApiConfig, CoreServices, CurrentUser, DbSession
from ge_api.performance import record_user
from ge_api.services.sync_reads import (
    SyncAuthorizationRequest,
    issue_token,
    readable_group_lists,
    readable_pages,
    readable_resources,
    token_subject,
)

router = APIRouter(prefix="/sync", tags=["sync"])


@router.post("/token")
async def token(
    principal: CurrentUser, settings: ApiConfig, response: Response
) -> dict[str, str | int]:
    """Exchange a signed-in session for a five-minute replica-only token."""
    response.headers["Cache-Control"] = "no-store"
    return issue_token(principal, settings)


@router.post("/authorize")
async def authorize(
    body: SyncAuthorizationRequest,
    request: Request,
    response: Response,
    settings: ApiConfig,
    services: CoreServices,
    session: DbSession,
) -> dict:
    """Answer which asked resources and stored pages the current identity may read now,
    writing and locking nothing; a marked board on a screen asks for its rebuild."""
    subject = token_subject(request.headers.get("authorization", ""), settings)
    principal = await services.identity.principal_for(subject)
    if principal is None:
        raise HTTPException(401, "replicated read identity is no longer active")
    record_user(principal.user_id)
    allowed = await readable_resources(session, principal, body.resources)
    allowed += await readable_group_lists(session, principal, body.group_lists)
    response.headers["Cache-Control"] = "no-store"
    return {
        "user_id": principal.user_id,
        "allowed": [resource.model_dump(mode="json") for resource in allowed],
        "pages": await readable_pages(session, principal, body.pages),
    }
