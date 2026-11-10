"""LiteLLM allocation lifecycle with plaintext confined to SecretStore."""

from __future__ import annotations

from collections.abc import Sequence
from uuid import UUID

from pydantic import SecretStr

from ge_core.adapters.litellm_proxy import (
    ByokModelRegistration,
    GatewayCatchAllRegistration,
    LiteLlmProxyClient,
    VirtualKeyRequest,
)
from ge_core.models.saved_key_routes import (
    REVOKED_CREDENTIAL_VALUE,
    SE_KEY_NAMESPACE,
    SavedKeyRoute,
    se_key_allowlist,
)
from ge_core.ports.gateway_route import (
    GatewayRoute,
    GatewayRouteRequest,
    GatewayRuntime,
    GatewayUsage,
    LoginModelRegistration,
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

    @property
    def gateway_ids(self) -> frozenset[str]:
        """Every gateway this deployment can still reach, retired ones included."""
        return frozenset(self._proxies)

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
        """Mint the job's key; an own-key route's key serves the real model name
        from the login's entry and can ask for nothing else."""
        key_alias = f"ge-job-{request.job_id}"
        # A durable intent exists before this call. Clearing its deterministic
        # alias recovers a key minted before a previous worker died.
        await self._proxy.revoke_virtual_key_alias(key_alias)
        grant = None
        try:
            grant = await self._proxy.mint_virtual_key(
                VirtualKeyRequest(
                    job_id=request.job_id,
                    user_id=request.user_id,
                    model=request.model,
                    extra_models=request.extra_models,
                    aliases=(
                        {request.model: request.deployment_alias}
                        if request.deployment_alias is not None
                        else {}
                    ),
                )
            )
            secret_ref = self.secret_ref(request.job_id)
            await self._secrets.put_at(secret_ref, grant.secret.get_secret_value())
        except BaseException:
            if grant is not None:
                await self._proxy.revoke_virtual_key(grant.token_id)
            raise
        return GatewayRoute(
            job_id=request.job_id,
            gateway_id=self.gateway_id,
            key_alias=grant.key_alias,
            token_id=grant.token_id,
            secret_ref=secret_ref,
        )

    async def register_login_model(self, registration: LoginModelRegistration) -> None:
        """Create or update one login's lasting entry for one model."""
        await self._proxy.add_model(
            ByokModelRegistration(
                alias=registration.alias,
                upstream_model=registration.upstream_model,
                api_base=registration.api_base,
                api_key=registration.api_key,
                input_cost_per_token=registration.input_cost_per_token,
                output_cost_per_token=registration.output_cost_per_token,
                cache_read_input_token_cost=registration.cache_read_input_token_cost,
                cache_creation_input_token_cost=(
                    registration.cache_creation_input_token_cost
                ),
                cache_markers=registration.cache_markers,
                additional_drop_params=list(registration.drop_params) or None,
                cache_control_injection_points=(
                    None
                    if registration.cache_control_injection_points is None
                    else [
                        dict(point)
                        for point in registration.cache_control_injection_points
                    ]
                ),
            )
        )

    async def forget_login_model(self, alias: str) -> None:
        """Remove one login's entry; a missing entry is already removed."""
        await self._proxy.delete_model(alias)

    async def hold_saved_key(self, route: SavedKeyRoute, api_key: SecretStr) -> None:
        """Create or overwrite the named credential; its entries follow at once."""
        await self._proxy.set_named_credential(route.credential_name, api_key)

    async def open_saved_key(self, route: SavedKeyRoute, scope: str, name: str) -> None:
        """Give one SE key this saved key under this name; safe to repeat."""
        for model_name, entry_id in route.entries(scope, name):
            await self._proxy.add_model(
                GatewayCatchAllRegistration(
                    entry_id=entry_id,
                    model_name=model_name,
                    upstream_model=f"{route.litellm_provider}/*",
                    api_base=route.api_base,
                    credential_name=route.credential_name,
                )
            )

    async def close_saved_key(
        self, route: SavedKeyRoute, scope: str, name: str
    ) -> None:
        """Remove one SE key's entries for this name; missing counts as removed."""
        for _, entry_id in route.entries(scope, name):
            await self._proxy.delete_model(entry_id)

    async def retire_saved_key(self, route: SavedKeyRoute) -> None:
        """Blank the credential; a deleted one would fall back to the platform key."""
        await self._proxy.set_named_credential(
            route.credential_name, SecretStr(REVOKED_CREDENTIAL_VALUE)
        )

    async def mint_se_key(
        self, *, scope: str, bearer: str, user_id: str, days: int | None
    ) -> str:
        """Allow this SE key every saved key under its scope; returns its token id."""
        grant = await self._proxy.mint_scoped_key(
            alias=f"{SE_KEY_NAMESPACE}{scope}",
            models=[se_key_allowlist(scope)],
            max_budget_usd=None,
            duration=f"{days}d" if days is not None else None,
            metadata={"ge_user_id": user_id, "ge_se_key_scope": scope},
            key=bearer,
        )
        return grant.token_id

    async def revoke_gateway_key(self, token_id: str, *, gateway_id: str) -> None:
        """Revoke a key where it was minted; a missing key is already revoked."""
        await self._proxy_for(gateway_id).revoke_virtual_key(token_id)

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
        """Revoke the job's key and drop its stored copy; entries outlive jobs."""
        self._validate_route_identity(route)
        proxy = self._proxy_for(route.gateway_id)
        if route.token_id is not None:
            await proxy.revoke_virtual_key(route.token_id)
        else:
            await proxy.revoke_virtual_key_alias(route.key_alias)
        await self._secrets.delete(route.secret_ref)
