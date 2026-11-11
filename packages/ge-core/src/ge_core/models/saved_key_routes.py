"""How one SE key reaches every saved API key through the gateway.

The front door derives the bearer from the key it is shown and LiteLLM's hook derives
the credential name from the key's owner and the address, so neither needs a lookup.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from uuid import UUID

from ge_core.models.credential import CredentialProvider
from ge_core.models.model_providers import litellm_byok_provider
from ge_core.ports.gateway_route import GatewayProtocol, gateway_protocol_definition

__all__ = [
    "PERSONAL_KEY_ENV",
    "REVOKED_CREDENTIAL_VALUE",
    "SAVED_KEY_CACHE_RULE",
    "SAVED_KEY_CREDENTIAL_PREFIX",
    "SAVED_KEY_ENTRY_PREFIX",
    "SAVED_KEY_NAME_PATTERN",
    "SE_KEY_NAMESPACE",
    "SE_KEY_PREFIX",
    "URL_REASONING_LEVELS",
    "SavedKeyRoute",
    "saved_key_credential_name",
    "saved_key_name",
    "saved_key_providers",
    "saved_key_route",
    "se_key_alias",
    "se_key_bearer",
]

#: What a retired credential holds. Never deleted: a missing credential makes LiteLLM
#: fall back to the gateway's own provider key (proof 2026-11-08, finding 2).
REVOKED_CREDENTIAL_VALUE = "ge-revoked"

#: How an SE key starts; the front door keeps its own copy, pinned by a test.
SE_KEY_PREFIX = "ge-sk-"
#: Starts the alias of every LiteLLM key an SE key owns.
SE_KEY_NAMESPACE = "ge-se-"
#: Starts every credential holding a saved key; LiteLLM's hook keeps a pinned copy.
SAVED_KEY_CREDENTIAL_PREFIX = "ge-sk-cred-"
#: Starts the one catch-all entry per provider an SE key call is served by.
SAVED_KEY_ENTRY_PREFIX = "ge-sk-"
#: The credential info field holding its upstream's cache marker rule, which
#: LiteLLM's hook applies to each call; the hook keeps a pinned copy of the name.
SAVED_KEY_CACHE_RULE = "ge_cache_rule"
#: Name prefix of each person's call-record switch credential; LiteLLM's record
#: callback keeps a pinned copy. A person with no such credential is recorded.
RECORD_SWITCH_CREDENTIAL_PREFIX = "ge-rec-"
#: The switch credential's one value, and what it holds when recording is off.
RECORD_SWITCH_FIELD = "ge_record_calls"
RECORD_SWITCH_OFF = "off"

#: What a saved key's name may hold, because the name is the `/k/<name>` URL part.
SAVED_KEY_NAME_PATTERN = r"^[a-z0-9_]+$"

#: Reasoning levels `/k/<name>/[<model>/]<level>/...` may name; LiteLLM maps the one
#: `reasoning_effort` field to each provider's own (probe 2026-11-10).
URL_REASONING_LEVELS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")

#: The key variable a person's machine sets, where it differs from a job's: a signed-in
#: Claude Code sends its own sign-in over ANTHROPIC_API_KEY (live check 2026-11-10).
PERSONAL_KEY_ENV = {GatewayProtocol.ANTHROPIC_COMPATIBLE: "ANTHROPIC_AUTH_TOKEN"}


def saved_key_name(text: str) -> str:
    """*text* in the naming rule's format, for names nobody typed; never empty."""
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_") or "key"


def _digest(purpose: str, key: str) -> str:
    """One value derived from an SE key; `purpose` keeps the values unrelated."""
    return hashlib.sha256(f"{purpose}:{key}".encode()).hexdigest()


def se_key_bearer(key: str) -> str:
    """The key LiteLLM holds for this SE key, which it never sees itself."""
    return f"sk-ge-se-{_digest('bearer', key)}"


def se_key_alias(prefix: str) -> str:
    """The LiteLLM key alias of the SE key with this public prefix."""
    return f"{SE_KEY_NAMESPACE}{prefix}"


def saved_key_credential_name(user_id: str, name: str) -> str:
    """LiteLLM's name for the credential holding *user_id*'s saved key *name*."""
    digest = hashlib.sha256(f"{user_id}/{name}".encode()).hexdigest()[:32]
    return f"{SAVED_KEY_CREDENTIAL_PREFIX}{digest}"


def record_switch_credential_name(user_id: str) -> str:
    """LiteLLM's name for the credential holding *user_id*'s call-record switch."""
    digest = hashlib.sha256(user_id.encode()).hexdigest()[:32]
    return f"{RECORD_SWITCH_CREDENTIAL_PREFIX}{digest}"


@dataclass(frozen=True, slots=True)
class SavedKeyRoute:
    """How the gateway serves any model on one saved API key."""

    credential_id: UUID
    litellm_provider: str
    api_base: str
    #: The protocol this provider's own SDK speaks, from its upstream row.
    client_protocol: GatewayProtocol = GatewayProtocol.OPENAI_COMPATIBLE
    #: The upstream row's cache marker rule (`ProviderUpstream.cache_marker_rule`).
    cache_rule: Mapping[str, object] = field(default_factory=dict)

    @property
    def entry(self) -> str:
        """The catch-all a call on this saved key is served by, before its model."""
        return f"{SAVED_KEY_ENTRY_PREFIX}{self.litellm_provider}"

    def client_env(self, *, base_url: str, name: str, key: str) -> dict[str, str]:
        """The variables a caller sets to reach this saved key, named *name*, at
        *base_url*: its provider SDK's base URL and key variables."""
        channel = gateway_protocol_definition(self.client_protocol)
        env = channel.runtime_env(key=key, base_url=f"{base_url}/k/{name}")
        personal = PERSONAL_KEY_ENV.get(self.client_protocol)
        if personal is not None:
            env[personal] = env.pop(channel.api_key_env)
        return env


def saved_key_route(
    credential_id: UUID, provider: CredentialProvider
) -> SavedKeyRoute | None:
    """This saved key's route from its provider's row; None with no API-key row."""
    row = litellm_byok_provider(provider)
    if row is None or row.upstream is None or row.harbor_model_prefix is None:
        return None
    return SavedKeyRoute(
        credential_id=credential_id,
        litellm_provider=row.upstream.litellm_provider,
        api_base=row.upstream.api_base,
        client_protocol=row.upstream.client_protocol,
        cache_rule=row.upstream.cache_marker_rule(),
    )


def saved_key_providers() -> frozenset[CredentialProvider]:
    """Providers whose saved API keys an SE key can reach, read from their rows."""
    return frozenset(
        provider
        for provider in CredentialProvider
        if saved_key_route(UUID(int=0), provider) is not None
    )
