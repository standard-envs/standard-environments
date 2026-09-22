"""Operator-funded providers routed through the platform LiteLLM gateway."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

__all__ = [
    "DEFAULT_PLATFORM_GATEWAY_PROVIDER",
    "PLATFORM_GATEWAY_PROVIDERS",
    "PlatformGatewayProvider",
    "gateway_provider_for_model",
    "is_platform_gateway_model",
    "normalize_platform_gateway_model",
]


@dataclass(frozen=True, slots=True)
class PlatformGatewayProvider:
    id: str
    api_base: str
    api_key_env: str
    upstream_model_prefix: str
    catalog_path: str
    model_id_pattern: str

    def __post_init__(self) -> None:
        if not self.id.isascii() or not self.id or "/" in self.id:
            raise ValueError("platform provider id must be bounded ASCII")
        if not self.api_base.startswith("https://"):
            raise ValueError("platform provider API must use HTTPS")
        if not self.api_key_env.isascii() or not self.api_key_env.isupper():
            raise ValueError("platform provider key env must be uppercase ASCII")
        if not self.catalog_path.startswith("/"):
            raise ValueError("platform provider catalog path must be absolute")
        try:
            re.compile(self.model_id_pattern)
        except re.error as exc:
            raise ValueError("platform provider model pattern must compile") from exc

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
                api_base="https://openrouter.ai/api/v1",
                api_key_env="OPENROUTER_API_KEY",
                upstream_model_prefix="openrouter",
                catalog_path="/models",
                model_id_pattern=(
                    r"[a-z0-9][a-z0-9._-]{0,48}/"
                    r"[a-z0-9][a-z0-9._:-]{0,48}"
                ),
            ),
            PlatformGatewayProvider(
                id="cheaperinference",
                api_base="https://api.cheaperinference.com/v1",
                api_key_env="CI_API_KEY",
                upstream_model_prefix="openai",
                catalog_path="/models",
                model_id_pattern=(
                    r"[a-z0-9][a-z0-9._-]{0,63}"
                    r"(?:/[a-z0-9][a-z0-9._:-]{0,63})?"
                ),
            ),
            #: 460: the first row with a litellm-native upstream provider --
            #: no ``openai``-wrapping judge route is needed for it. `api_base`
            #: and `catalog_path` are DeepSeek's documented values (unverified
            #: live; ticket 460's Q2).
            PlatformGatewayProvider(
                id="deepseek",
                api_base="https://api.deepseek.com",
                api_key_env="DEEPSEEK_API_KEY",
                upstream_model_prefix="deepseek",
                catalog_path="/models",
                model_id_pattern=r"[a-z0-9][a-z0-9.-]{0,64}",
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
    provider_id = model.partition("/")[0]
    if provider_id in PLATFORM_GATEWAY_PROVIDERS:
        gateway_provider_for_model(model)
        return model
    return DEFAULT_PLATFORM_GATEWAY_PROVIDER.model_name(model)
