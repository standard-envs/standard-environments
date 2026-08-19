"""Derive the native roster from the exactly pinned Harbor runtime.

No Harbor import happens at module import time.  API startup therefore remains
independent from the executable/runtime, while the first roster request reads
the one registry that actually launches agents rather than a copied list.
"""

from __future__ import annotations

import os
from functools import lru_cache

from ge_core.models.agent_roster import (
    HARBOR_0_21_NATIVE_AGENT_NAMES,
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
]


_OAUTH_AGENTS: dict[str, CredentialProvider] = {
    "claude-code": CredentialProvider.ANTHROPIC,
    "codex": CredentialProvider.OPENAI,
}

_PINNED_PROVIDERS: dict[str, CredentialProvider] = {
    "claude-code": CredentialProvider.ANTHROPIC,
    "codex": CredentialProvider.OPENAI,
    "gemini-cli": CredentialProvider.GOOGLE,
    "qwen-coder": CredentialProvider.OPENAI,
}


class AgentCredentialMappingUnavailable(Exception):
    """A named agent cannot safely be attributed to a credential provider."""


class _DegradedDiscovery(Exception):
    def __init__(self, definitions: tuple[NativeAgentDefinition, ...]) -> None:
        self.definitions = definitions


def _pinned_fallback_definitions() -> tuple[NativeAgentDefinition, ...]:
    definitions: list[NativeAgentDefinition] = []
    for name in HARBOR_0_21_NATIVE_AGENT_NAMES:
        provider = _PINNED_PROVIDERS.get(name)
        kinds: tuple[CredentialKind, ...] = ()
        if provider is not None:
            declared = [CredentialKind.API_KEY]
            if _OAUTH_AGENTS.get(name) is provider:
                declared.insert(0, CredentialKind.OAUTH_SUBSCRIPTION)
            kinds = tuple(declared)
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
    try:
        return CredentialProvider(str(value))
    except ValueError:
        return None


def load_native_agent_definitions() -> tuple[NativeAgentDefinition, ...]:
    """Load every factory entry, retaining rows whose class import fails.

    Some Harbor agent modules import LiteLLM, whose default import path attempts
    a remote cost-map refresh.  Catalog discovery must be local and bounded, so
    request the pinned package's bundled map before any agent module is loaded.
    This does not select a model or alter launch configuration.
    """

    setting = "LITELLM_LOCAL_MODEL_COST_MAP"
    previous = os.environ.get(setting)
    os.environ[setting] = "true"
    try:
        return _load_native_agent_definitions()
    finally:
        if previous is None:
            os.environ.pop(setting, None)
        else:
            os.environ[setting] = previous


def _load_native_agent_definitions() -> tuple[NativeAgentDefinition, ...]:
    try:
        from harbor.agents.factory import AgentFactory
    except Exception:
        return _pinned_fallback_definitions()

    definitions: list[NativeAgentDefinition] = []
    for name in AgentFactory._AGENT_MAP:
        value = name.value
        try:
            agent_class = AgentFactory.get_agent_class(name)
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
        provider = _provider(getattr(connection, "default_provider", None))
        kinds: tuple[CredentialKind, ...] = ()
        if provider is not None:
            declared = [CredentialKind.API_KEY]
            if _OAUTH_AGENTS.get(value) is provider:
                declared.insert(0, CredentialKind.OAUTH_SUBSCRIPTION)
            kinds = tuple(declared)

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
    """Return a confirmed roster, or one uncached degraded discovery result."""
    try:
        return _complete_native_agent_definitions()
    except _DegradedDiscovery as exc:
        # A transient optional-import failure must not become process-lifetime
        # policy.  Return the safe row set for this request and retry next time.
        return exc.definitions


def clear_native_agent_cache() -> None:
    _complete_native_agent_definitions.cache_clear()


def credential_requirement_for_agent(
    name: str,
) -> tuple[CredentialProvider, frozenset[CredentialKind]] | None:
    definition = next(
        (item for item in native_agent_definitions() if item.name == name), None
    )
    if definition is not None and definition.error is not None:
        raise AgentCredentialMappingUnavailable(
            f"credential mapping unavailable for agent {name}"
        )
    if definition is None or definition.credential_provider is None:
        return None
    return definition.credential_provider, frozenset(definition.credential_kinds)


def provider_for_agent(name: str) -> CredentialProvider | None:
    requirement = credential_requirement_for_agent(name)
    return requirement[0] if requirement is not None else None
