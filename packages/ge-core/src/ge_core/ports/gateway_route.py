"""Durable identity for a platform-owned model gateway allocation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable
from uuid import UUID


@dataclass(frozen=True)
class GatewayRouteRequest:
    job_id: UUID
    user_id: str
    model: str
    max_budget_usd: float


@dataclass(frozen=True, repr=False)
class GatewayRoute:
    job_id: UUID
    token_id: str
    secret_ref: str
    base_url: str

    def __repr__(self) -> str:
        return (
            f"GatewayRoute(job_id={self.job_id!r}, token_id={self.token_id!r}, "
            f"secret_ref={self.secret_ref!r}, base_url={self.base_url!r})"
        )


@runtime_checkable
class GatewayRouteLifecycle(Protocol):
    async def prepare(self, request: GatewayRouteRequest) -> GatewayRoute: ...

    async def runtime_env(self, route: GatewayRoute) -> dict[str, str]: ...

    async def release(self, route: GatewayRoute) -> None: ...
