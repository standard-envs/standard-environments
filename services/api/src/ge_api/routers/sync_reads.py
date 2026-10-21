"""Dedicated authentication bridge for the optional Zero read replica."""

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from ge_api.deps import ApiConfig, CoreServices, CurrentUser, DbSession
from ge_api.services.comparison_reads import register_comparisons, renew_comparisons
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
    comparisons = (
        await register_comparisons(session, principal, body.comparisons, before)
        if body.comparisons
        else []
    )
    epoch = await authorization_epoch(session, lock=True)
    if epoch != before:
        raise HTTPException(503, "authorization changed; retry the read")
    allowed = await grant_resources(
        session, principal, body.resources, epoch, services.storage
    )
    response.headers["Cache-Control"] = "no-store"
    return {
        "user_id": principal.user_id,
        "epoch": epoch,
        "allowed": [resource.model_dump(mode="json") for resource in allowed],
        **({"comparisons": comparisons} if body.comparisons else {}),
    }


class ComparisonRenewal(BaseModel):
    """Mounted keys only; callers cannot renew another viewer's prepared data."""

    requestKeys: list[str] = Field(max_length=8)


@router.post("/comparisons/renew")
async def renew_comparison_reads(
    body: ComparisonRenewal,
    principal: CurrentUser,
    response: Response,
    settings: ApiConfig,
    services: CoreServices,
    session: DbSession,
) -> dict:
    """Keep active subscriptions live without an expensive page GET or render gate."""
    from ge_api.services.sync_reads import signing_key

    signing_key(settings)
    if any(len(key) > 4096 for key in body.requestKeys):
        raise HTTPException(422, "comparison request key too long")
    before = await authorization_epoch(session)
    current = await services.identity.principal_for(principal.user_id)
    if current is None:
        raise HTTPException(401, "replicated read identity is no longer active")
    renewed = await renew_comparisons(session, current, body.requestKeys, before)
    if await authorization_epoch(session, lock=True) != before:
        raise HTTPException(503, "authorization changed; retry the read")
    response.headers["Cache-Control"] = "no-store"
    if {row["request_key"] for row in renewed} != set(body.requestKeys):
        response.status_code = 404
        return {"detail": "comparison no longer available"}
    return {"renewed": [row["request_key"] for row in renewed]}
