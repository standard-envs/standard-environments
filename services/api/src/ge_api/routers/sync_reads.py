"""Dedicated authentication bridge for the optional Zero read replica."""

from fastapi import APIRouter, HTTPException, Request, Response

from ge_api.deps import ApiConfig, CoreServices, CurrentUser, DbSession
from ge_api.performance import record_user
from ge_api.services.sync_reads import (
    SyncAuthorizationRequest,
    issue_token,
    permissions_generation,
    token_subject,
)
from ge_api.services.sync_reads import authorize as sync_authorize

router = APIRouter(prefix="/sync", tags=["sync"])


@router.post("/token")
async def token(
    principal: CurrentUser,
    settings: ApiConfig,
    response: Response,
    session: DbSession,
    services: CoreServices,
) -> dict[str, str | int]:
    """Exchange a signed-in session for a five-minute replica-only token; the generation
    named is a lower bound on the permission list the token's queries will read, and the
    key prefix lets the owner's page show a key's visible start without a REST read."""
    response.headers["Cache-Control"] = "no-store"
    generation = await permissions_generation(session, principal.user_id)
    return {
        **issue_token(principal, settings),
        "permissions_generation": generation,
        "api_key_prefix": services.settings.identity.api_key_prefix,
    }


@router.post("/authorize")
async def authorize(
    body: SyncAuthorizationRequest,
    request: Request,
    response: Response,
    settings: ApiConfig,
    session: DbSession,
) -> dict:
    """Answer which asked resources and stored pages the current identity may read now,
    writing and locking nothing; a marked board on a screen asks for its rebuild."""
    subject = token_subject(request.headers.get("authorization", ""), settings)
    answer = await sync_authorize(session, subject, body)
    if answer is None:
        raise HTTPException(401, "replicated read identity is no longer active")
    record_user(answer["user_id"])
    response.headers["Cache-Control"] = "no-store"
    return answer
