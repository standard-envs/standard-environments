"""Shared no-op `GatewayRouteLifecycle` methods for worker test doubles."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import SecretStr

if TYPE_CHECKING:
    from ge_core.models.saved_key_routes import SavedKeyRoute


class GatewayRouteLifecycleStubs:
    """No-op stubs for the saved-key, call-record and SE-key lifecycle methods."""

    async def hold_saved_key(
        self, name: str, route: SavedKeyRoute, api_key: SecretStr, *, gateway_id: str
    ) -> None:
        """Unused saved-key registration stub on `GatewayRouteLifecycle`."""

    async def retire_saved_key(self, name: str, *, gateway_id: str) -> None:
        """Unused saved-key retirement stub on `GatewayRouteLifecycle`."""

    async def set_record_switch(
        self, user_id: str, *, on: bool, gateway_id: str
    ) -> None:
        """Unused call-record switch stub on `GatewayRouteLifecycle`."""

    async def mint_se_key(
        self, *, prefix: str, bearer: str, user_id: str, days: int | None
    ) -> None:
        """Unused SE-key mint stub on `GatewayRouteLifecycle`."""

    async def unblock_se_key(self, *, bearer: str) -> None:
        """Unused SE-key unblock stub on `GatewayRouteLifecycle`."""

    async def revoke_se_key(self, prefix: str, *, gateway_id: str) -> None:
        """Unused SE-key revoke stub on `GatewayRouteLifecycle`."""
