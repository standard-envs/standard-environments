"""One row per vault provider the gateway can call: its endpoint and cache facts.

Both funders read these rows: the operator-funded platform table and the user's
own-key routes, so a provider is described once (own-key plan, 2026-10-22).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from fnmatch import fnmatchcase
from types import MappingProxyType

from ge_core.models.credential import CredentialProvider

__all__ = [
    "CACHE_CONTROL_INJECTION_POINTS",
    "PROVIDER_UPSTREAMS",
    "ProviderUpstream",
    "provider_upstream",
]


#: LiteLLM's own defaults: the system prompt and the newest turn, so the stable
#: prefix is read back while the breakpoint moves forward each turn.
CACHE_CONTROL_INJECTION_POINTS: tuple[Mapping[str, object], ...] = (
    MappingProxyType({"location": "message", "role": "system"}),
    MappingProxyType({"location": "message", "index": -1}),
)

#: A version written `4-5` or `4.5`, and a trailing `-YYYYMMDD` release date.
_VERSION_SEPARATOR = re.compile(r"(?<=\d)[.-](?=\d)")
_RELEASE_DATE = re.compile(r"-\d{8}$")


def _comparable_model_id(model_id: str) -> str:
    """A model id with its version separators and release date made uniform."""
    return _VERSION_SEPARATOR.sub(".", _RELEASE_DATE.sub("", model_id.lower()))


@dataclass(frozen=True, slots=True)
class ProviderUpstream:
    """How the gateway calls one provider with a key of that provider."""

    credential_provider: CredentialProvider
    #: LiteLLM's provider prefix for ``litellm_params.model``.
    litellm_provider: str
    api_base: str
    #: Appended to ``api_base`` for the provider's model listing; ``None`` when the
    #: gateway cannot list it (an own-key row then gets no listing adapter).
    catalog_path: str | None = None
    #: Model-id globs whose upstream reads its prompt cache only when the request
    #: marks it (probes 2026-10-18 and 2026-10-22); the rest cache on their own.
    cache_marker_models: tuple[str, ...] = ()
    #: OpenRouter's author namespace for this provider's models: the last-resort price
    #: source, and an id an OpenRouter key's gateway pick may name (2026-10-22).
    openrouter_namespace: str | None = None

    def __post_init__(self) -> None:
        """Refuse a non-HTTPS endpoint or a relative listing path."""
        if not self.api_base.startswith("https://"):
            raise ValueError("a provider upstream must use HTTPS")
        if self.catalog_path is not None and not self.catalog_path.startswith("/"):
            raise ValueError("a provider upstream catalog path must be absolute")

    def cache_control_points(self, model_id: str) -> list[dict[str, object]] | None:
        """LiteLLM injection points for a model whose upstream needs cache markers;
        LiteLLM adds them only to requests that carry none of their own."""
        if not any(fnmatchcase(model_id, glob) for glob in self.cache_marker_models):
            return None
        return [dict(point) for point in CACHE_CONTROL_INJECTION_POINTS]

    def openrouter_match(
        self, model_id: str, openrouter_ids: frozenset[str]
    ) -> str | None:
        """The one OpenRouter id naming this provider's model, or ``None`` when none
        or several do; ids compare with version separators and dates made uniform."""
        if self.openrouter_namespace is None:
            return None
        wanted = _comparable_model_id(model_id)
        prefix = f"{self.openrouter_namespace}/"
        matches = [
            candidate
            for candidate in openrouter_ids
            if candidate.startswith(prefix)
            and _comparable_model_id(candidate.removeprefix(prefix)) == wanted
        ]
        return matches[0] if len(matches) == 1 else None


PROVIDER_UPSTREAMS: Mapping[CredentialProvider, ProviderUpstream] = MappingProxyType(
    {
        upstream.credential_provider: upstream
        for upstream in (
            ProviderUpstream(
                CredentialProvider.ANTHROPIC,
                litellm_provider="anthropic",
                api_base="https://api.anthropic.com",
                catalog_path="/v1/models",
                cache_marker_models=("claude-*",),
                openrouter_namespace="anthropic",
            ),
            ProviderUpstream(
                CredentialProvider.OPENAI,
                litellm_provider="openai",
                api_base="https://api.openai.com/v1",
                catalog_path="/models",
                openrouter_namespace="openai",
            ),
            ProviderUpstream(
                CredentialProvider.OPENROUTER,
                litellm_provider="openrouter",
                api_base="https://openrouter.ai/api/v1",
                catalog_path="/models",
                cache_marker_models=("anthropic/*",),
            ),
            ProviderUpstream(
                CredentialProvider.CHEAPERINFERENCE,
                litellm_provider="openai",
                api_base="https://api.cheaperinference.com/v1",
                catalog_path="/models",
                cache_marker_models=("claude-*",),
            ),
            #: 460: the first upstream with a litellm-native provider; its
            #: `/models` path was recorded live on 2026-09-22.
            ProviderUpstream(
                CredentialProvider.DEEPSEEK,
                litellm_provider="deepseek",
                api_base="https://api.deepseek.com",
                catalog_path="/models",
                openrouter_namespace="deepseek",
            ),
        )
    }
)


def provider_upstream(provider: CredentialProvider) -> ProviderUpstream | None:
    """The upstream row for a vault provider, or ``None`` when the gateway has none."""
    return PROVIDER_UPSTREAMS.get(provider)
