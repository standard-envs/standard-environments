"""Operator-funded providers routed through the platform LiteLLM gateway."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from types import MappingProxyType

from ge_cli_core.models.credential import CredentialProvider
from ge_cli_core.models.provider_upstreams import (
    CACHE_CONTROL_INJECTION_POINTS,
    PROVIDER_UPSTREAMS,
    ProviderUpstream,
)

__all__ = [
    "CACHE_CONTROL_INJECTION_POINTS",
    "DEFAULT_PLATFORM_GATEWAY_PROVIDER",
    "PLATFORM_GATEWAY_PROVIDERS",
    "PlatformGatewayProvider",
    "gateway_provider_for_model",
    "is_platform_gateway_model",
    "normalize_platform_gateway_model",
]


@dataclass(frozen=True, slots=True)
class PlatformGatewayProvider:
    """The operator's funding of one provider; how to call it is its upstream row."""

    id: str
    api_key_env: str
    model_id_pattern: str
    #: OpenRouter lists this vendor under the same namespace (460): a bare id on
    #: the platform route stays OpenRouter's; the row is reached by its own key.
    shared_with_openrouter: bool = False

    def __post_init__(self) -> None:
        if not self.id.isascii() or not self.id or "/" in self.id:
            raise ValueError("platform provider id must be bounded ASCII")
        if not self.api_key_env.isascii() or not self.api_key_env.isupper():
            raise ValueError("platform provider key env must be uppercase ASCII")
        upstream = PROVIDER_UPSTREAMS.get(CredentialProvider(self.id))
        if upstream is None or upstream.catalog_path is None:
            raise ValueError("platform provider needs an upstream with a catalog path")
        try:
            re.compile(self.model_id_pattern)
        except re.error as exc:
            raise ValueError("platform provider model pattern must compile") from exc

    @property
    def upstream(self) -> ProviderUpstream:
        """The provider's own upstream row, shared with its users' own keys."""
        return PROVIDER_UPSTREAMS[CredentialProvider(self.id)]

    @property
    def api_base(self) -> str:
        """The upstream API host."""
        return self.upstream.api_base

    @property
    def upstream_model_prefix(self) -> str:
        """LiteLLM's provider prefix for this upstream."""
        return self.upstream.litellm_provider

    @property
    def catalog_path(self) -> str:
        """The upstream's OpenAI-shaped listing path."""
        assert self.upstream.catalog_path is not None
        return self.upstream.catalog_path

    def cache_control_points(
        self,
        provider_model_id: str,
        *,
        cache_write_price: Decimal | None = None,
        vendor: str | None = None,
    ) -> list[dict[str, object]] | None:
        """The upstream's injection points for this model, if it needs any."""
        return self.upstream.cache_control_points(
            provider_model_id,
            cache_write_price=cache_write_price,
            vendor=vendor,
        )

    def model_name(self, provider_model_id: str) -> str:
        if (
            not provider_model_id.isascii()
            or not 1 <= len(provider_model_id) <= 200
            or re.fullmatch(self.model_id_pattern, provider_model_id) is None
            or "sk-" in provider_model_id
        ):
            raise ValueError("provider model id does not match its reviewed shape")
        qualified = f"{self.id}/{provider_model_id}"
        if len(qualified) > 200:
            raise ValueError("qualified provider model id exceeds the request limit")
        return qualified


PLATFORM_GATEWAY_PROVIDERS: Mapping[str, PlatformGatewayProvider] = MappingProxyType(
    {
        provider.id: provider
        for provider in (
            PlatformGatewayProvider(
                id="openrouter",
                api_key_env="OPENROUTER_API_KEY",
                model_id_pattern=(
                    r"[a-z0-9][a-z0-9._-]{0,48}/"
                    r"[a-z0-9][a-z0-9._:-]{0,48}"
                ),
            ),
            PlatformGatewayProvider(
                id="cheaperinference",
                api_key_env="CI_API_KEY",
                model_id_pattern=(
                    r"[a-z0-9][a-z0-9._-]{0,63}"
                    r"(?:/[a-z0-9][a-z0-9._:-]{0,63})?"
                ),
            ),
            PlatformGatewayProvider(
                id="deepseek",
                api_key_env="DEEPSEEK_API_KEY",
                model_id_pattern=r"[a-z0-9][a-z0-9.-]{0,64}",
                shared_with_openrouter=True,
            ),
        )
    }
)
DEFAULT_PLATFORM_GATEWAY_PROVIDER = PLATFORM_GATEWAY_PROVIDERS["openrouter"]


def gateway_provider_for_model(model: str) -> PlatformGatewayProvider:
    provider_id, separator, provider_model_id = model.partition("/")
    provider = PLATFORM_GATEWAY_PROVIDERS.get(provider_id)
    if provider is None or not separator:
        raise ValueError("model is not qualified by a platform gateway provider")
    provider.model_name(provider_model_id)
    return provider


def is_platform_gateway_model(model: str) -> bool:
    try:
        gateway_provider_for_model(model)
    except ValueError:
        return False
    return True


def normalize_platform_gateway_model(model: str) -> str:
    """The platform route's model: a registered provider's own namespace, unless
    OpenRouter shares it, in which case the bare id keeps its OpenRouter route."""
    provider = PLATFORM_GATEWAY_PROVIDERS.get(model.partition("/")[0])
    if provider is not None and not provider.shared_with_openrouter:
        gateway_provider_for_model(model)
        return model
    return DEFAULT_PLATFORM_GATEWAY_PROVIDER.model_name(model)
