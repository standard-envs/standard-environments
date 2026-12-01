"""Dedicated authentication bridge for the optional Zero read replica."""

from fastapi import APIRouter, Response

from ge_api.deps import ApiConfig, CoreServices, DbSession, SessionUser
from ge_api.services.sync_reads import issue_token, permissions_generation

router = APIRouter(prefix="/sync", tags=["sync"])


@router.post("/token")
async def token(
    principal: SessionUser,
    settings: ApiConfig,
    response: Response,
    session: DbSession,
    services: CoreServices,
) -> dict[str, str | int]:
    """Exchange a signed-in session for a five-minute replica token, the permission list
    generation it was minted under, and the key prefix the owner's page shows."""
    response.headers["Cache-Control"] = "no-store"
    generation = await permissions_generation(session, principal.user_id)
    return {
        **issue_token(principal, settings),
        "permissions_generation": generation,
        "api_key_prefix": services.settings.identity.api_key_prefix,
    }
