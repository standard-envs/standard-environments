"""The frps HTTP plugin route; frps sends no auth header, so the operator
secret is the last path segment and an unset token disables the route."""

from __future__ import annotations

import hmac

from fastapi import APIRouter, HTTPException, status

from ge_api.deps import CoreServices, DbSession
from ge_api.services.relay_plugin import decide
from ge_core.relay.plugin_protocol import PluginRequest, PluginResponse

router = APIRouter(prefix="/relay", tags=["relay"], include_in_schema=False)


@router.post("/plugin/{plugin_token}", response_model=PluginResponse)
async def relay_plugin(
    plugin_token: str,
    body: PluginRequest,
    session: DbSession,
    services: CoreServices,
) -> PluginResponse:
    expected = services.settings.relay.plugin_token
    if not expected or not hmac.compare_digest(
        expected.encode("utf-8"), plugin_token.encode("utf-8")
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "not found")
    return await decide(session, services.secrets, body)
