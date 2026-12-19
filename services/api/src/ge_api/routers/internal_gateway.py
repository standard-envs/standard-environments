"""The routes LiteLLM's callbacks call when the gateway lacks a saved key or a
call-record switch; a shared token guards them, and an unset token refuses them."""

from __future__ import annotations

import hmac
from typing import Annotated

from fastapi import APIRouter, Header, HTTPException, Response, status
from pydantic import BaseModel, Field

from ge_api.deps import CoreServices, DbSession
from ge_api.services.se_key_access import hold_on_first_use, settle_record_switch
from ge_core.models.saved_key_routes import SAVED_KEY_NAME_PATTERN

router = APIRouter(
    prefix="/internal/gateway", tags=["internal"], include_in_schema=False
)


class SavedKeyAsk(BaseModel):
    """One SE key call's owner and the saved key its address names."""

    user_id: str = Field(min_length=1, max_length=200)
    name: str = Field(min_length=1, max_length=200, pattern=SAVED_KEY_NAME_PATTERN)


@router.post("/saved-keys", status_code=status.HTTP_204_NO_CONTENT)
async def hold_saved_key(
    body: SavedKeyAsk,
    session: DbSession,
    services: CoreServices,
    token: Annotated[str, Header(alias="x-ge-gateway-token")] = "",
) -> Response:
    """Copy the named saved key into LiteLLM; 404 when its owner has none live."""
    _authorize(services, token)
    lifecycle = services.gateway_route_lifecycle
    if lifecycle is None or not services.settings.cheaperinference_byok_enabled:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "own keys are off")
    held = await hold_on_first_use(
        session, lifecycle, services.secrets, user_id=body.user_id, name=body.name
    )
    if held is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "saved key sync pending"
        )
    if not held:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such saved key")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


class RecordSwitchAsk(BaseModel):
    """One recorded call's owner, whose switch the gateway does not hold."""

    user_id: str = Field(min_length=1)


@router.post("/record-switch", status_code=status.HTTP_204_NO_CONTENT)
async def write_record_switch(
    body: RecordSwitchAsk,
    session: DbSession,
    services: CoreServices,
    token: Annotated[str, Header(alias="x-ge-gateway-token")] = "",
) -> Response:
    """Write the owner's call-record switch into LiteLLM as their row holds it."""
    _authorize(services, token)
    lifecycle = services.gateway_route_lifecycle
    if lifecycle is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "no gateway")
    await settle_record_switch(session, lifecycle, body.user_id, all_gateways=False)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _authorize(services: CoreServices, token: str) -> str:
    """Only the private gateway can call back into the vault."""
    expected = services.settings.meter.gateway_hook_token
    if not expected or not hmac.compare_digest(expected.encode(), token.encode()):
        raise HTTPException(401, "not allowed")
    return expected
