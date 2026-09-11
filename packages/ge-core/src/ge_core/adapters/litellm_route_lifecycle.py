"""LiteLLM allocation lifecycle with plaintext confined to SecretStore."""

from __future__ import annotations

from collections.abc import Sequence
from uuid import UUID

from ge_core.adapters.litellm_proxy import (
    ByokModelRegistration,
    LiteLlmProxyClient,
    VirtualKeyRequest,
)
from ge_core.ports.gateway_route import (
    GatewayRoute,
    GatewayRouteRequest,
    GatewayRuntime,
    GatewayUsage,
)
from ge_core.ports.secrets import ReservedSecretStore


class LiteLlmRouteLifecycle:
    def __init__(
        self,
        *,
        proxy: LiteLlmProxyClient,
        secrets: ReservedSecretStore,
        retired_proxies: Sequence[LiteLlmProxyClient] = (),
    ) -> None:
        self._proxy = proxy
        self._secrets = secrets
        self._proxies = {
            candidate.base_url: candidate for candidate in (*retired_proxies, proxy)
        }

    @property
    def gateway_id(self) -> str:
        return self._proxy.base_url

    def secret_ref(self, job_id: UUID) -> str:
        return self._secret_ref_for(self.gateway_id, job_id)

    def _secret_ref_for(self, gateway_id: str, job_id: UUID) -> str:
        return self._secrets.reference_for(f"gateway:{gateway_id}:{job_id}")

    def _validate_route_identity(self, route: GatewayRoute) -> None:
        if route.key_alias != f"ge-job-{route.job_id}" or route.secret_ref != (
            self._secret_ref_for(route.gateway_id, route.job_id)
        ):
            raise ValueError("gateway route identity is invalid")

    def _proxy_for(self, gateway_id: str) -> LiteLlmProxyClient:
        try:
            return self._proxies[gateway_id]
        except KeyError:
            raise ValueError("gateway route manager is unavailable") from None

    async def prepare(self, request: GatewayRouteRequest) -> GatewayRoute:
        key_alias = f"ge-job-{request.job_id}"
        # A durable intent exists before this call. Clearing its deterministic
        # alias recovers a key minted before a previous worker died.
        await self._proxy.revoke_virtual_key_alias(key_alias)
        grant = None
        try:
            if request.deployment_alias is not None:
                await self._proxy.delete_model(request.deployment_alias)
                assert request.upstream_api_key is not None
                assert request.upstream_model is not None
                assert request.upstream_api_base is not None
                assert request.credential_id is not None
                assert request.input_cost_per_token is not None
                assert request.output_cost_per_token is not None
                await self._proxy.add_model(
                    ByokModelRegistration(
                        alias=request.deployment_alias,
                        upstream_model=request.upstream_model,
                        api_base=request.upstream_api_base,
                        api_key=request.upstream_api_key,
                        input_cost_per_token=request.input_cost_per_token,
                        output_cost_per_token=request.output_cost_per_token,
                        cache_read_input_token_cost=(
                            request.cache_read_input_token_cost
                        ),
                        cache_creation_input_token_cost=(
                            request.cache_creation_input_token_cost
                        ),
                    )
                )
            grant = await self._proxy.mint_virtual_key(
                VirtualKeyRequest(
                    job_id=request.job_id,
                    user_id=request.user_id,
                    model=request.deployment_alias or request.model,
                    max_budget_usd=request.max_budget_usd,
                    extra_models=request.extra_models,
                )
            )
            secret_ref = self.secret_ref(request.job_id)
            await self._secrets.put_at(secret_ref, grant.secret.get_secret_value())
        except BaseException:
            try:
                if grant is not None:
                    await self._proxy.revoke_virtual_key(grant.token_id)
            finally:
                if request.deployment_alias is not None:
                    await self._proxy.delete_model(request.deployment_alias)
            raise
        return GatewayRoute(
            job_id=request.job_id,
            gateway_id=self.gateway_id,
            key_alias=grant.key_alias,
            token_id=grant.token_id,
            secret_ref=secret_ref,
            deployment_alias=request.deployment_alias,
        )

    async def runtime(self, route: GatewayRoute) -> GatewayRuntime:
        self._validate_route_identity(route)
        proxy = self._proxy_for(route.gateway_id)
        if route.token_id is None:
            raise ValueError("gateway route is not active")
        key = await self._secrets.get(route.secret_ref)
        return proxy.runtime(key)

    async def usage(self, route: GatewayRoute) -> GatewayUsage | None:
        self._validate_route_identity(route)
        if route.token_id is None:
            return None
        return await self._proxy_for(route.gateway_id).key_usage(route.token_id)

    async def release(self, route: GatewayRoute) -> None:
        self._validate_route_identity(route)
        proxy = self._proxy_for(route.gateway_id)
        try:
            if route.token_id is not None:
                await proxy.revoke_virtual_key(route.token_id)
            else:
                await proxy.revoke_virtual_key_alias(route.key_alias)
        except BaseException:
            # Model deletion does not depend on key revocation. Attempt it even
            # when LiteLLM's key endpoint is unhealthy, then preserve the key
            # failure so the durable cleanup loop retries the whole release.
            try:
                if route.deployment_alias is not None:
                    await proxy.delete_model(route.deployment_alias)
            finally:
                raise
        if route.deployment_alias is not None:
            await proxy.delete_model(route.deployment_alias)
        await self._secrets.delete(route.secret_ref)
