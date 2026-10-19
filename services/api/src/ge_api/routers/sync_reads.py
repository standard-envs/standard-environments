"""Dedicated authentication bridge for the optional Zero read replica."""

from fastapi import APIRouter, HTTPException, Request, Response

from ge_api.deps import ApiConfig, CoreServices, CurrentUser, DbSession
from ge_api.services.sync_reads import (
    SyncAuthorizationRequest,
    authorization_epoch,
    grant_resources,
    issue_token,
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
    """Re-resolve current identity and issue revocable grants from existing policies."""
    subject = token_subject(request.headers.get("authorization", ""), settings)
    before = await authorization_epoch(session)
    principal = await services.identity.principal_for(subject)
    if principal is None:
        raise HTTPException(401, "replicated read identity is no longer active")
    epoch = await authorization_epoch(session, lock=True)
    if epoch != before:
        raise HTTPException(503, "authorization changed; retry the read")
    allowed = await grant_resources(session, principal, body.resources, epoch)
    response.headers["Cache-Control"] = "no-store"
    return {
        "user_id": principal.user_id,
        "epoch": epoch,
        "allowed": [resource.model_dump(mode="json") for resource in allowed],
    }
