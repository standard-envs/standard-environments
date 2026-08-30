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

    @property
    def gateway_id(self) -> str:
        return self._proxy.base_url

    async def prepare(self, request: GatewayRouteRequest) -> GatewayRoute:
        key_alias = f"ge-job-{request.job_id}"
        # A durable intent exists before this call. Clearing its deterministic
        # alias recovers a key minted before a previous worker died.
        await self._proxy.revoke_virtual_key_alias(key_alias)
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
            gateway_id=self.gateway_id,
            key_alias=grant.key_alias,
            token_id=grant.token_id,
            secret_ref=secret_ref,
        )

    async def runtime(self, route: GatewayRoute) -> GatewayRuntime:
        if route.gateway_id != self.gateway_id:
            raise ValueError("gateway route manager is unavailable")
        if route.secret_ref is None:
            raise ValueError("gateway route is not active")
        key = await self._secrets.get(route.secret_ref)
        return self._proxy.runtime(key)

    async def release(self, route: GatewayRoute) -> None:
        if route.gateway_id != self.gateway_id:
            raise ValueError("gateway route manager is unavailable")
        if route.token_id is not None:
            await self._proxy.revoke_virtual_key(route.token_id)
        else:
            await self._proxy.revoke_virtual_key_alias(route.key_alias)
        if route.secret_ref is not None:
            await self._secrets.delete(route.secret_ref)
