"""LiteLLM allocation lifecycle with plaintext confined to SecretStore."""

from __future__ import annotations

import math
from collections.abc import Sequence
from uuid import UUID

from pydantic import SecretStr

from ge_core.adapters.litellm_proxy import (
    ByokModelRegistration,
    LiteLlmProxyClient,
    VirtualKeyRequest,
)
from ge_core.models.saved_key_routes import (
    RECORD_SWITCH_FIELD,
    RECORD_SWITCH_OFF,
    REVOKED_CREDENTIAL_VALUE,
    SavedKeyRoute,
    record_switch_credential_name,
    se_key_alias,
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
    """Prepare, read, and release job-scoped LiteLLM virtual-key routes."""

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

    def saved_key_write_timeout(self, gateway_id: str) -> float:
        """Return the recorded gateway's whole saved-key write deadline."""
        return self._proxy_for(gateway_id).saved_key_write_timeout

    async def prepare(self, request: GatewayRouteRequest) -> GatewayRoute:
        """Mint the job's key; an own-key route's key serves the real model name
        from the login's entry and can ask for nothing else."""
        key_alias = f"ge-job-{request.job_id}"
        # A durable intent exists before this call. Clearing its deterministic
        # alias recovers a key minted before a previous worker died.
        await self._proxy.revoke_virtual_key_alias(key_alias)
        grant = None
        try:
            aliases = dict(request.aliases)
            if request.deployment_alias is not None:
                aliases[request.model] = request.deployment_alias
            minted = VirtualKeyRequest(
                job_id=request.job_id,
                user_id=request.user_id,
                model=request.model,
                aliases=aliases,
            )
            if request.lifetime is not None:
                # At least one second: what the gateway makes of "0s" is not known.
                seconds = math.ceil(request.lifetime.total_seconds())
                minted.duration = f"{max(1, seconds)}s"
            grant = await self._proxy.mint_virtual_key(minted)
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
                input_cost_per_request=registration.input_cost_per_request,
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

    async def hold_saved_key(
        self,
        name: str,
        route: SavedKeyRoute,
        api_key: SecretStr,
        *,
        gateway_id: str | None = None,
    ) -> None:
        """Create or overwrite the credential *name* with this saved key, its base URL
        and provider, which LiteLLM's hook reads on every call."""
        await self._proxy_for(gateway_id or self.gateway_id).set_named_credential(
            name,
            {"api_key": api_key.get_secret_value(), "api_base": route.api_base},
            info={"ge_entry": route.entry},
        )

    async def retire_saved_key(
        self, name: str, *, gateway_id: str | None = None
    ) -> None:
        """Blank the credential; a deleted one is fetched again on the next call."""
        await self._proxy_for(gateway_id or self.gateway_id).set_named_credential(
            name, {"api_key": REVOKED_CREDENTIAL_VALUE}, info={}
        )

    async def set_record_switch(
        self, user_id: str, *, on: bool, gateway_id: str
    ) -> None:
        """Write the person's switch credential on *gateway_id*; LiteLLM refuses
        one with no values, so the switch is its one value (probe 2026-11-10)."""
        # The callback reads only RECORD_SWITCH_OFF; any other value records (review).
        value = "on" if on else RECORD_SWITCH_OFF
        await self._proxy_for(gateway_id).set_named_credential(
            record_switch_credential_name(user_id),
            {RECORD_SWITCH_FIELD: value},
            info={},
        )

    async def mint_se_key(
        self, *, prefix: str, bearer: str, user_id: str, days: int | None
    ) -> None:
        """Mint the SE key's LiteLLM key blocked; it may name any model because
        LiteLLM's hook serves every call it makes from a saved key or refuses it."""
        await self._proxy.mint_scoped_key(
            alias=se_key_alias(prefix),
            models=[],
            # No cap (review 2026-11-10): an SE key acts as its owner (ADR-0013) on the
            # owner's own saved keys, and a cap needs a measured reason first.
            max_budget_usd=None,
            duration=f"{days}d" if days is not None else None,
            metadata={"ge_user_id": user_id, "ge_se_key": prefix},
            key=bearer,
            # A key LiteLLM makes after a lost answer and the last stop's lookup serves
            # no call (review 2026-11-21); a grant unblocks only a key it confirmed.
            blocked=True,
        )

    async def unblock_se_key(self, *, bearer: str) -> None:
        """Let the SE key minted with `bearer` serve calls, once its grant confirmed
        it; an `sk-` bearer is LiteLLM's own key text."""
        await self._proxy.unblock_virtual_key(bearer)

    async def revoke_se_key(self, prefix: str, *, gateway_id: str) -> None:
        """Revoke an SE key's LiteLLM key by alias, as a job route with no token is
        released; a missing key is already revoked."""
        await self._proxy_for(gateway_id).revoke_virtual_key_alias(se_key_alias(prefix))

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
