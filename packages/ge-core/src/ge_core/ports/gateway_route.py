"""Durable identity for a platform-owned model gateway allocation."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from math import isfinite
from typing import TYPE_CHECKING, Any, Protocol
from uuid import UUID

from pydantic import SecretStr

from ge_cli_core.gateway_protocol import GatewayProtocol as GatewayProtocol

if TYPE_CHECKING:
    from ge_core.models.saved_key_routes import SavedKeyRoute


@dataclass(frozen=True)
class GatewayChannel:
    """How one harness receives the platform gateway: where the key, endpoint,
    and model land, as distinct from the wire protocol it speaks."""

    harbor_provider: str
    harbor_model_prefix: str | None
    reported_model_prefix: str | None
    api_key_env: str
    base_url_env: str
    base_url_suffix: str
    #: Fixed non-secret variables the harness needs beside the credential.
    extra_env: Mapping[str, str] = field(default_factory=dict)
    #: Harbor `agents[].kwargs`; `{base_url}` and `{gateway_model}` are filled
    #: in at launch so no endpoint is frozen into the retained table.
    agent_kwargs: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (self.harbor_provider, self.api_key_env, self.base_url_env):
            if not name:
                raise ValueError("gateway channel names must be nonempty")
        if self.api_key_env in self.extra_env or self.base_url_env in self.extra_env:
            raise ValueError("gateway channel extra env must not shadow the route")
        object.__setattr__(self, "extra_env", dict(self.extra_env))
        object.__setattr__(
            self, "agent_kwargs", json.loads(json.dumps(self.agent_kwargs))
        )

    def __hash__(self) -> int:
        return hash(json.dumps(self.as_mapping(), sort_keys=True))

    def harbor_model(self, gateway_model: str) -> str:
        if self.harbor_model_prefix is None:
            return gateway_model
        return f"{self.harbor_model_prefix}/{gateway_model}"

    def reported_providers(self, gateway_model: str) -> frozenset[str | None]:
        """Providers Harbor's AgentInfo may record: the channel's own, or for a
        verbatim model the prefix the harness sees (none for a slash-free alias)."""
        if self.harbor_model_prefix is not None:
            return frozenset({self.harbor_provider})
        provider, separator, _ = gateway_model.partition("/")
        return frozenset({self.harbor_provider, provider if separator else None})

    def reported_model(self, gateway_model: str) -> str:
        """What Harbor's AgentInfo names: the Harbor model minus its provider."""
        harbor_model = self.harbor_model(gateway_model)
        _, separator, remainder = harbor_model.partition("/")
        return remainder if separator else harbor_model

    def endpoint(self, base_url: str) -> str:
        return f"{base_url}{self.base_url_suffix}"

    def runtime_env(self, *, key: str, base_url: str) -> dict[str, str]:
        endpoint = self.endpoint(base_url)
        return {
            **{
                name: value.format_map({"base_url": endpoint})
                for name, value in self.extra_env.items()
            },
            self.api_key_env: key,
            self.base_url_env: endpoint,
        }

    def agent_kwargs_for(self, *, base_url: str, gateway_model: str) -> dict[str, Any]:
        values = {"base_url": self.endpoint(base_url), "gateway_model": gateway_model}

        def fill(node: Any) -> Any:
            if isinstance(node, str):
                return node.format_map(values)
            if isinstance(node, dict):
                return {fill(key): fill(item) for key, item in node.items()}
            if isinstance(node, list):
                return [fill(item) for item in node]
            return node

        return fill(dict(self.agent_kwargs))

    def as_mapping(self) -> dict[str, Any]:
        return {
            "harbor_provider": self.harbor_provider,
            "harbor_model_prefix": self.harbor_model_prefix,
            "reported_model_prefix": self.reported_model_prefix,
            "api_key_env": self.api_key_env,
            "base_url_env": self.base_url_env,
            "base_url_suffix": self.base_url_suffix,
            "extra_env": dict(self.extra_env),
            "agent_kwargs": dict(self.agent_kwargs),
        }

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> GatewayChannel:
        extra_env = value.get("extra_env") or {}
        agent_kwargs = value.get("agent_kwargs") or {}
        if not isinstance(extra_env, Mapping) or not isinstance(agent_kwargs, Mapping):
            raise ValueError("gateway channel env and kwargs must be mappings")
        prefix = value.get("harbor_model_prefix")
        reported = value.get("reported_model_prefix")
        return cls(
            harbor_provider=str(value["harbor_provider"]),
            harbor_model_prefix=str(prefix) if prefix is not None else None,
            reported_model_prefix=str(reported) if reported is not None else None,
            api_key_env=str(value["api_key_env"]),
            base_url_env=str(value["base_url_env"]),
            base_url_suffix=str(value.get("base_url_suffix", "")),
            extra_env={str(k): str(v) for k, v in extra_env.items()},
            agent_kwargs=dict(agent_kwargs),
        )


#: Kept for callers that still name the channel by its old role.
GatewayProtocolDefinition = GatewayChannel


GATEWAY_PROTOCOL_DEFINITIONS = {
    GatewayProtocol.OPENAI_COMPATIBLE: GatewayChannel(
        harbor_provider="openai",
        harbor_model_prefix="openai",
        reported_model_prefix=None,
        api_key_env="OPENAI_API_KEY",
        base_url_env="OPENAI_BASE_URL",
        base_url_suffix="/v1",
    ),
    GatewayProtocol.ANTHROPIC_COMPATIBLE: GatewayChannel(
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
) -> GatewayChannel:
    """The default delivery channel for one wire protocol."""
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
    channel: GatewayChannel | None = None

    def __post_init__(self) -> None:
        channel = self.channel or gateway_protocol_definition(self.protocol)
        object.__setattr__(self, "channel", channel)
        if self.harbor_model != channel.harbor_model(self.gateway_model):
            raise ValueError("gateway route plan model mapping is incoherent")

    def delivery(self) -> GatewayChannel:
        assert self.channel is not None
        return self.channel


#: LiteLLM wildcard identifiers that must never enter a scoped key's `models` list.
RESERVED_LITELLM_MODEL_ALIASES = frozenset(
    {"all-proxy-models", "all-team-models", "no-default-models", "*"}
)


@dataclass(frozen=True)
class GatewayRouteRequest:
    """Request to mint a scoped LiteLLM virtual key for one job."""

    job_id: UUID
    user_id: str
    #: The model name the run asks for; on an own-key route it is the real model.
    model: str
    #: An own-key route's gateway entry; the key serves `model` from it.
    deployment_alias: str | None = None
    #: Extra model aliases allowed on the minted key (e.g. team short_model -> model).
    aliases: Mapping[str, str] = field(default_factory=dict)
    #: How long the key works; None for the gateway's usual life of a job's key.
    lifetime: timedelta | None = None

    def __post_init__(self) -> None:
        """Validate non-empty route fields and normalize optional model aliases."""
        if not self.user_id or not self.model:
            raise ValueError("gateway route user and model must be nonempty")
        # Review (own-key routing PR): a route admitted before 2026-10-05 names
        # `ge-ci-<job id>` as both model and entry and is refused here. The principal
        # chose not to carry such runs over: one existed, a throwaway, already released.
        if self.deployment_alias is not None and (
            not self.deployment_alias or self.deployment_alias == self.model
        ):
            raise ValueError("gateway route entry must differ from the model name")
        cleaned_aliases: dict[str, str] = {}
        for alias, target in self.aliases.items():
            if not alias or not target:
                raise ValueError("gateway route aliases must be nonempty")
            alias_str = str(alias)
            if alias_str.strip().lower() in RESERVED_LITELLM_MODEL_ALIASES:
                raise ValueError(
                    f"gateway route alias {alias_str!r} is a reserved LiteLLM wildcard"
                )
            cleaned_aliases[alias_str] = str(target)
        object.__setattr__(self, "aliases", cleaned_aliases)


@dataclass(frozen=True)
class LoginModelRegistration:
    """One login's lasting gateway entry for one provider model, with its key."""

    alias: str
    upstream_model: str
    api_base: str
    api_key: SecretStr
    input_cost_per_token: float | None
    output_cost_per_token: float | None
    cache_read_input_token_cost: float | None = None
    cache_creation_input_token_cost: float | None = None
    #: Flat fee for one request. None sends no per-request rate.
    input_cost_per_request: float | None = None
    #: The provider row says this model reads its cache only when marked.
    cache_markers: bool = False
    #: The rule's points. None keeps the boolean's default pair.
    cache_control_injection_points: tuple[Mapping[str, object], ...] | None = None
    #: Request fields the gateway drops on this entry; the provider refuses them.
    drop_params: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """Refuse an entry with a blank name or a price that is not a real number."""
        if not self.alias or not self.upstream_model or not self.api_base:
            raise ValueError("login model registration fields must be nonempty")
        prices = (
            self.input_cost_per_token,
            self.output_cost_per_token,
            self.cache_read_input_token_cost,
            self.cache_creation_input_token_cost,
            self.input_cost_per_request,
        )
        if any(v is not None and (not isfinite(v) or v < 0) for v in prices):
            raise ValueError("login model prices must be finite and nonnegative")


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
    """Runtime gateway credentials, endpoint, and optional team proxy controls."""

    key: str
    base_url: str
    protocol: GatewayProtocol = GatewayProtocol.OPENAI_COMPATIBLE
    #: The run's frozen context window when its agents are told to compact
    #: against it; None sends no compaction setting.
    context_length: int | None = None
    #: Optional trial-wide dollar cap for the team hub proxy (`PROXY_BUDGET_USD`).
    budget_usd: float | None = None
    #: Optional per-agent dollar cap for the team hub proxy (`PROXY_AGENT_BUDGET_USD`).
    agent_budget_usd: float | None = None
    #: Optional per-1M-token pricing map (`input`, `output`, ...) for the hub proxy.
    model_pricing: dict[str, float] | None = None

    def __post_init__(self) -> None:
        """Validate non-empty key/URL and finite numeric budget and pricing fields."""
        if not self.key or not self.base_url:
            raise ValueError("gateway runtime key and base URL must be nonempty")
        for label, cap in (
            ("budget_usd", self.budget_usd),
            ("agent_budget_usd", self.agent_budget_usd),
        ):
            if cap is not None and (
                isinstance(cap, bool) or not isfinite(cap) or cap <= 0
            ):
                raise ValueError(f"gateway runtime {label} must be finite and positive")
        if self.model_pricing is not None:
            cleaned: dict[str, float] = {}
            for kind, rate in self.model_pricing.items():
                if isinstance(rate, bool) or not isfinite(rate) or rate < 0:
                    raise ValueError(
                        "gateway runtime model_pricing rates must be "
                        "finite and nonnegative"
                    )
                cleaned[str(kind)] = float(rate)
            object.__setattr__(self, "model_pricing", cleaned)

    def as_env(self, channel: GatewayChannel | None = None) -> dict[str, str]:
        delivery = channel or gateway_protocol_definition(self.protocol)
        return delivery.runtime_env(key=self.key, base_url=self.base_url)

    def __repr__(self) -> str:
        return f"GatewayRuntime(base_url={self.base_url!r}, key=set)"


@dataclass(frozen=True)
class ProviderUsage:
    """Calls and prompt-cache tokens one provider served for one model."""

    model: str
    provider: str
    calls: int
    prompt_tokens: int
    cached_tokens: int | None
    cache_write_tokens: int | None


@dataclass(frozen=True)
class GatewayUsage:
    """What the gateway itself recorded against one job's virtual key."""

    requests: int
    prompt_tokens: int
    completion_tokens: int
    spend_usd: float
    failed_requests: int = 0
    #: Empty when no spend row named a serving provider.
    providers: tuple[ProviderUsage, ...] = ()

    def projection(self) -> dict[str, int | float | str]:
        return {
            "requests": self.requests,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "spend_usd": self.spend_usd,
            "failed_requests": self.failed_requests,
            "scope": "job",
        }


def combined_usage(usages: Sequence[GatewayUsage]) -> GatewayUsage:
    """One job's total over its keys, with one row per model and serving provider."""
    served: dict[tuple[str, str], list[ProviderUsage]] = {}
    for usage in usages:
        for row in usage.providers:
            served.setdefault((row.model, row.provider), []).append(row)
    return GatewayUsage(
        requests=sum(usage.requests for usage in usages),
        prompt_tokens=sum(usage.prompt_tokens for usage in usages),
        completion_tokens=sum(usage.completion_tokens for usage in usages),
        spend_usd=round(sum(usage.spend_usd for usage in usages), 8),
        failed_requests=sum(usage.failed_requests for usage in usages),
        providers=tuple(
            ProviderUsage(
                model=model,
                provider=provider,
                calls=sum(row.calls for row in rows),
                prompt_tokens=sum(row.prompt_tokens for row in rows),
                cached_tokens=_known_sum(row.cached_tokens for row in rows),
                cache_write_tokens=_known_sum(row.cache_write_tokens for row in rows),
            )
            for (model, provider), rows in served.items()
        ),
    )


def _known_sum(counts: Iterable[int | None]) -> int | None:
    """The total, or None when any count is unknown."""
    known = list(counts)
    return None if None in known else sum(count or 0 for count in known)


class GatewayRouteLifecycle(Protocol):
    @property
    def gateway_id(self) -> str: ...

    @property
    def gateway_ids(self) -> frozenset[str]:
        """Every gateway this deployment can still reach, retired ones included."""
        ...

    def secret_ref(self, job_id: UUID) -> str: ...

    async def prepare(self, request: GatewayRouteRequest) -> GatewayRoute: ...

    async def register_login_model(self, registration: LoginModelRegistration) -> None:
        """Create or update one login's lasting entry for one model."""
        ...

    async def forget_login_model(self, alias: str) -> None:
        """Remove one login's entry; a missing entry counts as removed."""
        ...

    def saved_key_write_timeout(self, gateway_id: str) -> float:
        """Return the gateway's whole saved-key write deadline in seconds."""
        ...

    async def hold_saved_key(
        self,
        name: str,
        route: SavedKeyRoute,
        api_key: SecretStr,
        *,
        gateway_id: str | None = None,
    ) -> None:
        """Create or overwrite the credential *name* with this saved key."""
        ...

    async def retire_saved_key(
        self, name: str, *, gateway_id: str | None = None
    ) -> None:
        """Overwrite the credential *name* with a dead value; it is never deleted."""
        ...

    async def set_record_switch(
        self, user_id: str, *, on: bool, gateway_id: str
    ) -> None:
        """Write *user_id*'s call-record switch on *gateway_id*, which LiteLLM's record
        callback reads on every call."""
        ...

    async def mint_se_key(
        self, *, prefix: str, bearer: str, user_id: str, days: int | None
    ) -> None:
        """Mint the LiteLLM key an SE key calls with, under its prefix's alias,
        blocked until `unblock_se_key`."""
        ...

    async def unblock_se_key(self, *, bearer: str) -> None:
        """Let the SE key minted with `bearer` serve calls; a missing key raises."""
        ...

    async def revoke_se_key(self, prefix: str, *, gateway_id: str) -> None:
        """Revoke an SE key's LiteLLM key by alias where it was minted; a missing key
        counts as revoked."""
        ...

    async def runtime(self, route: GatewayRoute) -> GatewayRuntime: ...

    async def release(self, route: GatewayRoute) -> None: ...

    async def usage(self, route: GatewayRoute) -> GatewayUsage | None: ...
