"""One row per vault provider the gateway can call: its endpoint and cache facts.

Both funders read these rows: the operator-funded platform table and the user's
own-key routes, so a provider is described once (own-key plan, 2026-10-22).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from fnmatch import fnmatchcase
from types import MappingProxyType

from ge_cli_core.gateway_protocol import GatewayProtocol
from ge_cli_core.models.credential import CredentialProvider

__all__ = [
    "CACHE_CONTROL_INJECTION_POINTS",
    "PROVIDER_UPSTREAMS",
    "gateway_cache_rules",
    "OpenRouterModelIndex",
    "ProviderUpstream",
    "provider_upstream",
]


#: LiteLLM's own defaults: the system prompt and the newest turn, so the stable
#: prefix is read back while the breakpoint moves forward each turn.
CACHE_CONTROL_INJECTION_POINTS: tuple[Mapping[str, object], ...] = (
    MappingProxyType({"location": "message", "role": "system"}),
    MappingProxyType({"location": "message", "index": -1}),
)

#: `google/*` only. A last-message marker doubles Gemini prompt tokens and
#: cost (OpenRouter google/gemini-3.7-flash, measured 2026-11-07).
SYSTEM_ONLY_POINTS: tuple[Mapping[str, object], ...] = (
    MappingProxyType({"location": "message", "role": "system"}),
)

#: A version written `4-5` or `4.5`, and a trailing `-YYYYMMDD` release date.
_VERSION_SEPARATOR = re.compile(r"(?<=\d)[.-](?=\d)")
_RELEASE_DATE = re.compile(r"-\d{8}$")


def _comparable_model_id(model_id: str) -> str:
    """A model id with its version separators and release date made uniform."""
    return _VERSION_SEPARATOR.sub(".", _RELEASE_DATE.sub("", model_id.lower()))


class OpenRouterModelIndex:
    """Unique public IDs by provider namespace and normalized model name."""

    def __init__(self, ids: Iterable[str]) -> None:
        """Keep repeated IDs, but mark distinct IDs sharing a name ambiguous."""
        self._matches: dict[tuple[str, str], str | None] = {}
        for candidate in ids:
            namespace, separator, name = candidate.partition("/")
            if separator:
                key = namespace, _comparable_model_id(name)
                if self._matches.setdefault(key, candidate) != candidate:
                    self._matches[key] = None

    def match(self, namespace: str, model_id: str) -> str | None:
        """Return the sole matching public ID, if there is one."""
        return self._matches.get((namespace, _comparable_model_id(model_id)))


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
    #: Model-id globs that need markers. A write price or a catalog vendor can
    #: mark a model that matches none of these (probes 2026-10-18, 2026-11-07).
    cache_marker_models: tuple[str, ...] = ()
    #: True when this catalog's cache-write price is set only on models that
    #: need markers.
    marks_on_write_price: bool = False
    #: Catalog `provider` values, compared case-insensitively, for an upstream
    #: whose write price is not a signal.
    cache_marker_vendors: tuple[str, ...] = ()
    #: Per-family injection points for a marked model, as (glob, points) rows.
    #: The first match wins; otherwise `CACHE_CONTROL_INJECTION_POINTS`.
    cache_marker_points: tuple[tuple[str, tuple[Mapping[str, object], ...]], ...] = ()
    #: OpenRouter's author namespace for this provider's models: the last-resort price
    #: source, and an id an OpenRouter key's gateway pick may name (2026-10-22).
    openrouter_namespace: str | None = None
    #: Request fields this provider refuses whatever their value, which the gateway
    #: drops from every call on this upstream's entries (DeepSeek, probe 2026-11-09).
    gateway_drop_params: tuple[str, ...] = ()
    #: True when the provider takes one leading system message and no developer role;
    #: the gateway folds them into one (Gradiated: codex got a 400, probe 2026-12-20).
    one_system_message: bool = False
    #: The wire protocol this provider's own SDK speaks, which picks the base URL
    #: and key variables a caller sets to reach a saved key of this provider.
    client_protocol: GatewayProtocol = GatewayProtocol.OPENAI_COMPATIBLE
    #: Each API the provider answers itself, with the path its address has there, for a
    #: CLI that calls it with no gateway of ours in between (paths probed 2026-12-26).
    apis: tuple[tuple[str, str], ...] = (("chat_completions", ""),)

    def __post_init__(self) -> None:
        """Refuse a non-HTTPS endpoint or a relative listing path."""
        if not self.api_base.startswith("https://"):
            raise ValueError("a provider upstream must use HTTPS")
        if self.catalog_path is not None and not self.catalog_path.startswith("/"):
            raise ValueError("a provider upstream catalog path must be absolute")

    def cache_control_points(
        self,
        model_id: str,
        *,
        cache_write_price: Decimal | None = None,
        vendor: str | None = None,
    ) -> list[dict[str, object]] | None:
        """Injection points for a model that needs markers, else None."""
        marked = any(
            fnmatchcase(model_id, glob) for glob in self.cache_marker_models
        ) or (self.marks_on_write_price and cache_write_price is not None)
        if not marked and vendor is not None:
            marked = vendor.lower() in {
                item.lower() for item in self.cache_marker_vendors
            }
        if not marked:
            return None
        for glob, points in self.cache_marker_points:
            if fnmatchcase(model_id, glob):
                return [dict(point) for point in points]
        return [dict(point) for point in CACHE_CONTROL_INJECTION_POINTS]

    def cache_marker_rule(self) -> dict[str, object]:
        """This rule as JSON data for the gateway hook, which has no ge-core: it marks
        as `cache_control_points` does with no vendor, with prices from `price_rows`."""
        return {
            "models": list(self.cache_marker_models),
            # The gateway's own row for a model is `<litellm provider>/<model id>`.
            "price_rows": (
                f"{self.litellm_provider}/" if self.marks_on_write_price else ""
            ),
            "points": [
                [glob, [dict(point) for point in points]]
                for glob, points in self.cache_marker_points
            ],
            "default": [dict(point) for point in CACHE_CONTROL_INJECTION_POINTS],
        }

    def openrouter_match(
        self, model_id: str, openrouter_ids: frozenset[str] | OpenRouterModelIndex
    ) -> str | None:
        """Find a unique public match, accepting a prepared index for a batch."""
        if self.openrouter_namespace is None:
            return None
        if isinstance(openrouter_ids, frozenset):
            openrouter_ids = OpenRouterModelIndex(openrouter_ids)
        return openrouter_ids.match(self.openrouter_namespace, model_id)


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
                client_protocol=GatewayProtocol.ANTHROPIC_COMPATIBLE,
                apis=(("messages", ""), ("chat_completions", "")),
            ),
            ProviderUpstream(
                CredentialProvider.OPENAI,
                litellm_provider="openai",
                api_base="https://api.openai.com/v1",
                catalog_path="/models",
                openrouter_namespace="openai",
                apis=(("chat_completions", ""), ("responses", "")),
            ),
            ProviderUpstream(
                CredentialProvider.OPENROUTER,
                litellm_provider="openrouter",
                api_base="https://openrouter.ai/api/v1",
                catalog_path="/models",
                cache_marker_models=("anthropic/*",),
                marks_on_write_price=True,
                cache_marker_points=(("google/*", SYSTEM_ONLY_POINTS),),
                apis=(("chat_completions", ""), ("messages", ""), ("responses", "")),
            ),
            ProviderUpstream(
                CredentialProvider.CHEAPERINFERENCE,
                litellm_provider="openai",
                api_base="https://api.cheaperinference.com/v1",
                catalog_path="/models",
                # claude-* stays: own-key logins pass no vendor. Only qwen3.5-flash
                # and qwen3.7-flash were measured; other Alibaba models stay unmarked.
                cache_marker_models=(
                    "claude-*",
                    "qwen3.5-flash",
                    "qwen3.7-flash",
                ),
                cache_marker_vendors=("Anthropic",),
                apis=(("chat_completions", ""), ("messages", ""), ("responses", "")),
            ),
            #: 460: the first upstream with a litellm-native provider; its
            #: `/models` path was recorded live on 2026-09-22.
            ProviderUpstream(
                CredentialProvider.DEEPSEEK,
                litellm_provider="deepseek",
                api_base="https://api.deepseek.com",
                catalog_path="/models",
                openrouter_namespace="deepseek",
                #: Any `json_schema` format is a 400 on both models and endpoints; a
                #: judge prompt asks for JSON anyway and its parser reads plain text.
                gateway_drop_params=("response_format",),
                #: By its own guides (2026-12-26): it answers 401 on any path unasked.
                apis=(
                    ("chat_completions", ""),
                    ("messages", "/anthropic"),
                    ("responses", ""),
                ),
            ),
            #: OpenAI-compatible inference (Gradiated API reference, 2026-12-18);
            #: a saved key rides the gateway's `ge-sk-openai` entry at this base.
            ProviderUpstream(
                CredentialProvider.GRADIATED,
                litellm_provider="openai",
                api_base="https://api.gradiated.com/v1",
                catalog_path="/models",
                one_system_message=True,
                apis=(("chat_completions", ""), ("messages", ""), ("responses", "")),
            ),
        )
    }
)


def provider_upstream(provider: CredentialProvider) -> ProviderUpstream | None:
    """The upstream row for a vault provider, or ``None`` when the gateway has none."""
    return PROVIDER_UPSTREAMS.get(provider)


def gateway_cache_rules() -> dict[str, dict[str, object]]:
    """Every upstream's cache marker rule and message shape by API origin (a saved
    key's `api_base`); `scripts/gateway_cache_rules.py` writes it for the hook."""
    return {
        upstream.api_base: {
            **upstream.cache_marker_rule(),
            "one_system_message": upstream.one_system_message,
        }
        for upstream in PROVIDER_UPSTREAMS.values()
    }
