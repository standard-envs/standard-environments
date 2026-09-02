"""Durable identity for a platform-owned model gateway allocation."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from math import isfinite
from typing import Protocol
from uuid import UUID


class GatewayProtocol(StrEnum):
    OPENAI_COMPATIBLE = "openai_compatible"
    ANTHROPIC_COMPATIBLE = "anthropic_compatible"
    UNPROVEN = "unproven"


@dataclass(frozen=True)
class GatewayProtocolDefinition:
    harbor_provider: str
    harbor_model_prefix: str | None
    reported_model_prefix: str | None
    api_key_env: str
    base_url_env: str
    base_url_suffix: str

    def harbor_model(self, gateway_model: str) -> str:
        if self.harbor_model_prefix is None:
            return gateway_model
        return f"{self.harbor_model_prefix}/{gateway_model}"

    def reported_model(self, gateway_model: str) -> str:
        if self.reported_model_prefix is None:
            return gateway_model
        return gateway_model.removeprefix(f"{self.reported_model_prefix}/")

    def runtime_env(self, *, key: str, base_url: str) -> dict[str, str]:
        return {
            self.api_key_env: key,
            self.base_url_env: f"{base_url}{self.base_url_suffix}",
        }


GATEWAY_PROTOCOL_DEFINITIONS = {
    GatewayProtocol.OPENAI_COMPATIBLE: GatewayProtocolDefinition(
        harbor_provider="openai",
        harbor_model_prefix="openai",
        reported_model_prefix=None,
        api_key_env="OPENAI_API_KEY",
        base_url_env="OPENAI_BASE_URL",
        base_url_suffix="/v1",
    ),
    GatewayProtocol.ANTHROPIC_COMPATIBLE: GatewayProtocolDefinition(
        harbor_provider="anthropic",
        harbor_model_prefix=None,
        reported_model_prefix="openrouter",
        api_key_env="ANTHROPIC_API_KEY",
        base_url_env="ANTHROPIC_BASE_URL",
        base_url_suffix="",
    ),
}


def gateway_protocol_definition(
    protocol: GatewayProtocol,
) -> GatewayProtocolDefinition:
    try:
        return GATEWAY_PROTOCOL_DEFINITIONS[protocol]
    except KeyError:
        raise ValueError(
            f"gateway protocol {protocol.value} is not executable"
        ) from None


@dataclass(frozen=True)
class GatewayRoutePlan:
    gateway_model: str
    harbor_model: str
    protocol: GatewayProtocol

    def __post_init__(self) -> None:
        definition = gateway_protocol_definition(self.protocol)
        if self.harbor_model != definition.harbor_model(self.gateway_model):
            raise ValueError("gateway route plan model mapping is incoherent")


@dataclass(frozen=True)
class GatewayRouteRequest:
    job_id: UUID
    user_id: str
    model: str
    max_budget_usd: float
    #: Further gateway models the same key may reach (a self-hosted judge).
    extra_models: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.user_id or not self.model:
            raise ValueError("gateway route user and model must be nonempty")
        if any(not model for model in self.extra_models):
            raise ValueError("gateway route extra models must be nonempty")
        if not isfinite(self.max_budget_usd) or self.max_budget_usd <= 0:
            raise ValueError("gateway route budget must be finite and positive")


@dataclass(frozen=True)
class GatewayRoute:
    job_id: UUID
    gateway_id: str
    key_alias: str
    secret_ref: str
    token_id: str | None = None

    def __post_init__(self) -> None:
        if not self.gateway_id or not self.key_alias or not self.secret_ref:
            raise ValueError("gateway route identity fields must be nonempty")
        if self.token_id is not None and not self.token_id:
            raise ValueError("gateway route token ID must be nonempty when present")


@dataclass(frozen=True, repr=False)
class GatewayRuntime:
    key: str
    base_url: str
    protocol: GatewayProtocol = GatewayProtocol.OPENAI_COMPATIBLE

    def __post_init__(self) -> None:
        if not self.key or not self.base_url:
            raise ValueError("gateway runtime key and base URL must be nonempty")

    def as_env(self) -> dict[str, str]:
        return gateway_protocol_definition(self.protocol).runtime_env(
            key=self.key, base_url=self.base_url
        )

    def __repr__(self) -> str:
        return f"GatewayRuntime(base_url={self.base_url!r}, key=set)"


class GatewayRouteLifecycle(Protocol):
    @property
    def gateway_id(self) -> str: ...

    def secret_ref(self, job_id: UUID) -> str: ...

    async def prepare(self, request: GatewayRouteRequest) -> GatewayRoute: ...

    async def runtime(self, route: GatewayRoute) -> GatewayRuntime: ...

    async def release(self, route: GatewayRoute) -> None: ...
