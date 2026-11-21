"""Derive the native roster from the exactly pinned Harbor runtime.

No Harbor import happens at module import time.  API startup therefore remains
independent from the executable/runtime, while the first roster request reads
the one registry that actually launches agents rather than a copied list.
"""

from __future__ import annotations

from collections.abc import Mapping
from functools import lru_cache
from time import monotonic as _monotonic

from ge_core.harbor.custom_agent_loader import (
    custom_agent_binding,
    load_custom_agent_class,
)
from ge_core.harbor.custom_agents import CUSTOM_AGENT_BINDINGS
from ge_core.harbor.import_environment import local_litellm_model_cost_map
from ge_core.harbor.provider_support import (
    HARBOR_MODEL_NAME_SEPARATOR,
    PINNED_HARNESS_PROVIDER_SUPPORT,
    GateKind,
    harbor_provider_names,
    harness_accepts_provider,
    harness_key_path_is_reachable,
)
from ge_core.models.agent_roster import (
    HARBOR_PINNED_NATIVE_AGENT_NAMES,
    ModelCatalogState,
    NativeAgentDefinition,
)
from ge_core.models.credential import CredentialKind, CredentialProvider

__all__ = [
    "AgentCredentialMappingUnavailable",
    "clear_native_agent_cache",
    "credential_requirement_for_agent",
    "load_native_agent_definitions",
    "native_agent_definitions",
    "provider_for_agent",
    "resolves_openrouter_model",
    "routes_openrouter_model",
]


_OAUTH_AGENTS: dict[str, CredentialProvider] = {
    "claude-code": CredentialProvider.ANTHROPIC,
    "codex": CredentialProvider.OPENAI,
    "antigravity-cli": CredentialProvider.ANTIGRAVITY,
    # A `muse login` auth.json, which Harbor seeds when no META_API_KEY is set.
    "muse-code": CredentialProvider.META,
}

#: Agents whose credential provider cannot be read off `MODEL_CONNECTION`.
#:
#: Discovery derives the provider from `MODEL_CONNECTION.default_provider`,
#: which is the right default and covers every agent that declares one.
#: `antigravity-cli` is the exception -- Harbor 0.25 declares `gemini` for it,
#: but `agy` authenticates to exactly one place through an OAuth token file.
#: Reading Harbor's default would offer it a Google API key it cannot use, so the fact
#: Harbor states imperatively is stated here declaratively, and
#: `_ANNOTATED_KINDS` keeps it from being offered under a credential kind the
#: CLI has no path for.
_ANNOTATED_PROVIDERS: dict[str, CredentialProvider] = {
    "antigravity-cli": CredentialProvider.ANTIGRAVITY,
    # grok-build declares no MODEL_CONNECTION: a native xAI slug signs in with a
    # `grok login` session (harbor-patches #39); routed prefixes ride the gateway.
    "grok-build": CredentialProvider.XAI,
    # cursor-cli declares no MODEL_CONNECTION: a key or a login file, never a
    # provider prefix Harbor could read a credential off.
    "cursor-cli": CredentialProvider.CURSOR,
}

#: Overrides the default `(API_KEY, +OAUTH if listed)` kinds. `agy` has no
#: API-key path whatsoever (`antigravity_cli.py:216-231`), so offering one
#: would put a credential in the picker that `env_for` refuses at launch.
_ANNOTATED_KINDS: dict[str, tuple[CredentialKind, ...]] = {
    "antigravity-cli": (CredentialKind.OAUTH_SUBSCRIPTION,),
    # The session is grok-build's only vault path for now (2026-10-18).
    "grok-build": (CredentialKind.OAUTH_SUBSCRIPTION,),
    "cursor-cli": (CredentialKind.OAUTH_SUBSCRIPTION, CredentialKind.API_KEY),
}


def _annotated_provider(name: str) -> CredentialProvider | None:
    if custom_agent_binding(name) is not None:
        return CredentialProvider.OPENROUTER
    return _ANNOTATED_PROVIDERS.get(name)


def _pinned_provider(name: str) -> CredentialProvider | None:
    row = PINNED_HARNESS_PROVIDER_SUPPORT.get(name)
    if (
        row
        and row.gate_kind is GateKind.CONNECTION_DEFAULT_PROVIDER
        and len(row.accepted_providers) == 1
    ):
        return _provider(next(iter(row.accepted_providers)))
    return _annotated_provider(name)


def _credential_kinds(
    name: str, provider: CredentialProvider | None
) -> tuple[CredentialKind, ...]:
    """Which credential kinds may drive *name*, given its provider."""
    if provider is None:
        return ()
    annotated = _ANNOTATED_KINDS.get(name)
    if annotated is not None:
        return annotated
    declared = [CredentialKind.API_KEY]
    if _OAUTH_AGENTS.get(name) is provider:
        declared.insert(0, CredentialKind.OAUTH_SUBSCRIPTION)
    return tuple(declared)


_DEGRADED_RETRY_SECONDS = 30.0
_degraded_native_agent_definitions: tuple[NativeAgentDefinition, ...] | None = None
_degraded_native_agent_retry_at = 0.0


class AgentCredentialMappingUnavailable(Exception):
    """A named agent cannot safely be attributed to a credential provider."""


class _DegradedDiscovery(Exception):
    def __init__(self, definitions: tuple[NativeAgentDefinition, ...]) -> None:
        self.definitions = definitions


def _pinned_fallback_definitions() -> tuple[NativeAgentDefinition, ...]:
    definitions: list[NativeAgentDefinition] = []
    for name in (
        *HARBOR_PINNED_NATIVE_AGENT_NAMES,
        *(binding.name for binding in CUSTOM_AGENT_BINDINGS),
    ):
        provider = _pinned_provider(name)
        kinds = _credential_kinds(name, provider)
        definitions.append(
            NativeAgentDefinition(
                name=name,
                credential_provider=provider,
                credential_kinds=kinds,
                model_catalog_state=(
                    ModelCatalogState.RUNTIME_DEFAULT
                    if provider is not None
                    else ModelCatalogState.UNKNOWN
                ),
                discovery_fallback=True,
            )
        )
    return tuple(definitions)


def _provider(value: object) -> CredentialProvider | None:
    """Our provider for a name Harbor uses, under any of Harbor's aliases for it."""
    name = str(value)
    for candidate in (name, *sorted(harbor_provider_names(name) - {name})):
        try:
            return CredentialProvider(candidate)
        except ValueError:
            continue
    return None


def load_native_agent_definitions() -> tuple[NativeAgentDefinition, ...]:
    """Load every factory entry, retaining rows whose class import fails.

    Some Harbor agent modules import LiteLLM, whose default import path attempts
    a remote cost-map refresh.  Catalog discovery must be local and bounded, so
    request the pinned package's bundled map before any agent module is loaded.
    This does not select a model or alter launch configuration.
    """

    with local_litellm_model_cost_map():
        return _load_native_agent_definitions()


def _load_native_agent_definitions() -> tuple[NativeAgentDefinition, ...]:
    try:
        from harbor.agents.factory import AgentFactory
    except Exception:
        return _pinned_fallback_definitions()

    definitions: list[NativeAgentDefinition] = []
    entries = [(name.value, name) for name in AgentFactory._AGENT_MAP]
    entries.extend((binding.name, None) for binding in CUSTOM_AGENT_BINDINGS)
    for value, name in entries:
        try:
            binding = custom_agent_binding(value)
            agent_class = (
                load_custom_agent_class(binding)
                if binding is not None
                else AgentFactory.get_agent_class(name)
            )
        except Exception as exc:  # each unavailable optional agent stays visible
            definitions.append(
                NativeAgentDefinition(
                    name=value,
                    credential_provider=None,
                    credential_kinds=(),
                    model_catalog_state=ModelCatalogState.UNKNOWN,
                    error=(
                        f"{type(exc).__name__} while loading the pinned Harbor "
                        "agent class"
                    ),
                )
            )
            continue

        connection = getattr(agent_class, "MODEL_CONNECTION", None)
        # An annotation is our own statement and outranks Harbor's default: 0.25
        # declares `gemini` for agy, which signs in as its own provider here. A review
        # asked to scope this to agy; all 58 definitions were compared across the 0.24
        # and 0.25 pins, and no other agent's provider moves.
        provider = _annotated_provider(value) or _provider(
            getattr(connection, "default_provider", None)
        )
        kinds = _credential_kinds(value, provider)

        definitions.append(
            NativeAgentDefinition(
                name=value,
                credential_provider=provider,
                credential_kinds=kinds,
                model_catalog_state=(
                    ModelCatalogState.RUNTIME_DEFAULT
                    if provider is not None
                    else ModelCatalogState.UNKNOWN
                ),
                model_connection=connection,
            )
        )
    return tuple(definitions)


@lru_cache(maxsize=1)
def _complete_native_agent_definitions() -> tuple[NativeAgentDefinition, ...]:
    definitions = load_native_agent_definitions()
    if any(item.error is not None or item.discovery_fallback for item in definitions):
        raise _DegradedDiscovery(definitions)
    return definitions


def native_agent_definitions() -> tuple[NativeAgentDefinition, ...]:
    """Return a confirmed roster, retrying degraded discovery at a bounded rate."""
    global _degraded_native_agent_definitions, _degraded_native_agent_retry_at

    if (
        _degraded_native_agent_definitions is not None
        and _monotonic() < _degraded_native_agent_retry_at
    ):
        return _degraded_native_agent_definitions
    try:
        definitions = _complete_native_agent_definitions()
    except _DegradedDiscovery as exc:
        # A transient optional-import failure must not become process-lifetime
        # policy. Retain its safe rows briefly so one missing optional module
        # does not make every request synchronously rescan the whole factory.
        _degraded_native_agent_definitions = exc.definitions
        _degraded_native_agent_retry_at = _monotonic() + _DEGRADED_RETRY_SECONDS
        return _degraded_native_agent_definitions

    _degraded_native_agent_definitions = None
    _degraded_native_agent_retry_at = 0.0
    return definitions


def clear_native_agent_cache() -> None:
    global _degraded_native_agent_definitions, _degraded_native_agent_retry_at

    _complete_native_agent_definitions.cache_clear()
    _degraded_native_agent_definitions = None
    _degraded_native_agent_retry_at = 0.0


def credential_requirement_for_agent(
    name: str,
    *,
    definitions: Mapping[str, NativeAgentDefinition] | None = None,
) -> tuple[CredentialProvider, frozenset[CredentialKind]] | None:
    if definitions is None:
        definitions = {item.name: item for item in native_agent_definitions()}
    definition = definitions.get(name)
    if definition is not None and definition.error is not None:
        raise AgentCredentialMappingUnavailable(
            f"credential mapping unavailable for agent {name}"
        )
    if definition is None or definition.credential_provider is None:
        return None
    return definition.credential_provider, frozenset(definition.credential_kinds)


def native_key_provider(
    definition: NativeAgentDefinition | None,
) -> CredentialProvider | None:
    """The provider whose key this harness takes itself, or None when it takes none;
    that provider's own-key gateway route is never offered or admitted for it."""
    if definition is None or definition.error is not None:
        return None
    if definition.credential_provider is None or not definition.credential_kinds:
        return None
    return definition.credential_provider


def provider_for_agent(name: str) -> CredentialProvider | None:
    requirement = credential_requirement_for_agent(name)
    return requirement[0] if requirement is not None else None


def resolves_openrouter_model(
    definition: NativeAgentDefinition, harbor_model_name: str
) -> bool:
    """Ask pinned Harbor whether this exact declaration routes OpenRouter."""
    if definition.model_connection is None or definition.error is not None:
        return False
    try:
        from harbor.agents.agent_auth_resolution import resolve_model_connection

        def resolve_env(*names: str) -> tuple[str, str] | None:
            if "OPENROUTER_API_KEY" in names:
                return "OPENROUTER_API_KEY", "shape-only-not-a-real-secret"
            if "OPENROUTER_BASE_URL" in names:
                return "OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1"
            return None

        resolved = resolve_model_connection(
            harbor_model_name, definition.model_connection, resolve_env
        )
    except Exception:
        return False
    return (
        resolved.provider == CredentialProvider.OPENROUTER.value
        and resolved.api_key is not None
    )


def routes_openrouter_model(
    definition: NativeAgentDefinition, harbor_model_name: str
) -> bool:
    """Does pinned Harbor both accept and route this OpenRouter model?

    Two independent questions and both are necessary.  ``ModelConnectionSpec``
    answers only whether the *connection* plumbs to OpenRouter; the pinned
    provider table answers whether the agent's ``run()`` accepts the provider
    at all.  Asking only the first is what listed nine harnesses as available
    and then died at launch on ``Unsupported provider: openrouter``.

    An agent that declares no ``MODEL_CONNECTION`` has no declarative
    connection to interrogate: Harbor's own ``BaseAgent`` splits the
    ``provider/model`` prefix and the agent configures the provider itself, so
    for those the prefix is the whole routing decision.  Dropping the
    declarative probe there also drops the half of it that proved an API key
    resolves, so the pinned table has to carry that proof instead -- hence the
    reachability check below.
    """
    if definition.error is not None:
        return False
    if definition.discovery_fallback:
        # A roster Harbor could not confirm cannot promise a launch: in this
        # state nothing can run at all, and every fallback row carries no
        # MODEL_CONNECTION, so the table alone would decide.
        return False
    if not harness_accepts_provider(
        definition.name, CredentialProvider.OPENROUTER.value
    ):
        return False
    if not harness_key_path_is_reachable(definition.name):
        return False
    if definition.model_connection is None:
        prefix = f"{CredentialProvider.OPENROUTER.value}{HARBOR_MODEL_NAME_SEPARATOR}"
        return harbor_model_name.startswith(prefix)
    return resolves_openrouter_model(definition, harbor_model_name)
