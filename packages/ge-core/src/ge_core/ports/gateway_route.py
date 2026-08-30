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


@dataclass(frozen=True)
class GatewayRoute:
    job_id: UUID
    gateway_id: str
    key_alias: str
    secret_ref: str
    token_id: str | None = None


@dataclass(frozen=True, repr=False)
class GatewayRuntime:
    key: str
    base_url: str

    def __post_init__(self) -> None:
        if not self.key or not self.base_url:
            raise ValueError("gateway runtime key and base URL must be nonempty")

    def as_env(self) -> dict[str, str]:
        return {
            "ANTHROPIC_API_KEY": self.key,
            "ANTHROPIC_BASE_URL": self.base_url,
            "LITELLM_KEY": self.key,
            "OPENAI_API_KEY": self.key,
            "OPENAI_BASE_URL": f"{self.base_url}/v1",
        }

    def __repr__(self) -> str:
        return f"GatewayRuntime(base_url={self.base_url!r}, key=set)"


@runtime_checkable
class GatewayRouteLifecycle(Protocol):
    @property
    def gateway_id(self) -> str: ...

    def secret_ref(self, job_id: UUID) -> str: ...

    async def prepare(self, request: GatewayRouteRequest) -> GatewayRoute: ...

    async def runtime(self, route: GatewayRoute) -> GatewayRuntime: ...

    async def release(self, route: GatewayRoute) -> None: ...
