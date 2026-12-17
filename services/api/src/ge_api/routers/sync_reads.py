"""Dedicated authentication bridge for the optional Zero read replica."""

from fastapi import APIRouter, Response

from ge_api.deps import ApiConfig, CoreServices, DbSession, SessionUser
from ge_api.services.sync_reads import issue_token, permissions_generation
from ge_core.ports.identity import Capability

router = APIRouter(prefix="/sync", tags=["sync"])


@router.post("/token")
async def token(
    principal: SessionUser,
    settings: ApiConfig,
    response: Response,
    session: DbSession,
    services: CoreServices,
) -> dict[str, str | int | bool]:
    """Exchange a session for a five-minute replica token, the scope it was minted for,
    the permission list generation it was minted under, and the owner's key prefix."""
    response.headers["Cache-Control"] = "no-store"
    generation = await permissions_generation(session, principal.user_id)
    return {
        **issue_token(principal, settings),
        # Compared with the page's viewer: the stored grant, not admin's implicit one.
        "user_id": principal.user_id,
        "role": principal.role.value,
        "can_review": Capability.CAN_REVIEW in principal.capabilities,
        "permissions_generation": generation,
        "api_key_prefix": services.settings.identity.api_key_prefix,
    }
