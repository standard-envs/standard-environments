"""LiteLLM allocation lifecycle with plaintext confined to SecretStore."""

from __future__ import annotations

from ge_core.adapters.litellm_proxy import LiteLlmProxyClient, VirtualKeyRequest
from ge_core.ports.gateway_route import (
    GatewayRoute,
    GatewayRouteRequest,
    GatewayRuntime,
)
from ge_core.ports.secrets import SecretStore


class LiteLlmRouteLifecycle:
    def __init__(self, *, proxy: LiteLlmProxyClient, secrets: SecretStore) -> None:
        self._proxy = proxy
        self._secrets = secrets

    async def prepare(self, request: GatewayRouteRequest) -> GatewayRoute:
        grant = await self._proxy.mint_virtual_key(
            VirtualKeyRequest(
                job_id=request.job_id,
                user_id=request.user_id,
                model=request.model,
                max_budget_usd=request.max_budget_usd,
            )
        )
        try:
            secret_ref = await self._secrets.put(grant.secret.get_secret_value())
        except BaseException:
            await self._proxy.revoke_virtual_key(grant.token_id)
            raise
        return GatewayRoute(
            job_id=request.job_id,
            token_id=grant.token_id,
            secret_ref=secret_ref,
            base_url=self._proxy.base_url,
        )

    async def runtime(self, route: GatewayRoute) -> GatewayRuntime:
        key = await self._secrets.get(route.secret_ref)
        return self._proxy.for_base_url(route.base_url).runtime(key)

    async def release(self, route: GatewayRoute) -> None:
        proxy = self._proxy.for_base_url(route.base_url)
        await proxy.revoke_virtual_key(route.token_id)
        await self._secrets.delete(route.secret_ref)
