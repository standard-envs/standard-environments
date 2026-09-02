"""The frps HTTP plugin endpoint (ticket 144). Not a user route.

frps sends no authentication header to plugins (frp 0.71.0
``doc/server_plugin.md``), so the operator secret is the last path segment:
``[[httpPlugins]] path = "/relay/plugin/<GE_RELAY__PLUGIN_TOKEN>"``. A wrong
segment is a 404 like any unknown path, and an unconfigured token disables the
route entirely so a relay cannot be driven by an unauthenticated peer.
"""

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
    if not expected or not hmac.compare_digest(expected, plugin_token):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "not found")
    return await decide(session, services.secrets, body)
