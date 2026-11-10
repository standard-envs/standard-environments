"""How one SE key reaches every saved API key through the gateway.

The front door derives both values below from the key it is shown, so it needs no
database or secrets; LiteLLM's allowlist on the derived key is the actual boundary.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from uuid import UUID

from ge_core.models.credential import CredentialProvider
from ge_core.models.model_providers import litellm_byok_provider
from ge_core.ports.gateway_route import GatewayProtocol, gateway_protocol_definition

__all__ = [
    "REVOKED_CREDENTIAL_VALUE",
    "SAVED_KEY_NAME_PATTERN",
    "SE_KEY_NAMESPACE",
    "SE_KEY_PREFIX",
    "URL_REASONING_LEVELS",
    "SavedKeyRoute",
    "saved_key_name",
    "saved_key_providers",
    "saved_key_route",
    "se_key_allowlist",
    "se_key_bearer",
    "se_key_scope",
]

#: What a retired credential holds. Never deleted: a missing credential makes LiteLLM
#: fall back to the gateway's own provider key (proof 2026-11-08, finding 2).
REVOKED_CREDENTIAL_VALUE = "ge-revoked"

#: How an SE key starts; the front door keeps its own copy, pinned by a test.
SE_KEY_PREFIX = "ge-sk-"
#: Starts every LiteLLM entry, entry id and key alias an SE key owns.
SE_KEY_NAMESPACE = "ge-se-"

#: What a saved key's name may hold, because the name is the `/k/<name>` URL part.
SAVED_KEY_NAME_PATTERN = r"^[a-z0-9_]+$"

#: Reasoning levels `/k/<name>/[<model>/]<level>/...` may name; LiteLLM maps the one
#: `reasoning_effort` field to each provider's own (probe 2026-11-10).
URL_REASONING_LEVELS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")


def saved_key_name(text: str) -> str:
    """*text* in the naming rule's format, for names nobody typed; never empty."""
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_") or "key"


def _digest(purpose: str, key: str) -> str:
    """One value derived from an SE key; `purpose` keeps the values unrelated."""
    return hashlib.sha256(f"{purpose}:{key}".encode()).hexdigest()


def se_key_scope(key: str) -> str:
    """The name space of this SE key's entries; stored, so never the bearer."""
    return _digest("scope", key)[:32]


def se_key_bearer(key: str) -> str:
    """The key LiteLLM holds for this SE key, which it never sees itself."""
    return f"sk-ge-se-{_digest('bearer', key)}"


def se_key_allowlist(scope: str) -> str:
    """The one allowlist row that covers every saved key under this SE key."""
    return f"{SE_KEY_NAMESPACE}{scope}/*"


@dataclass(frozen=True, slots=True)
class SavedKeyRoute:
    """How the gateway serves any model on one saved API key."""

    credential_id: UUID
    litellm_provider: str
    api_base: str
    #: The prefix a caller may write (`anthropic/<model>`), served by its own entry.
    harbor_prefix: str
    #: The protocol this provider's own SDK speaks, from its upstream row.
    client_protocol: GatewayProtocol = GatewayProtocol.OPENAI_COMPATIBLE

    @property
    def credential_name(self) -> str:
        """LiteLLM's name for the row holding this saved key."""
        return f"ge-gw-cred-{self.credential_id.hex}"

    def client_env(self, *, base_url: str, name: str, key: str) -> dict[str, str]:
        """The variables a caller sets to reach this saved key, named *name*, at
        *base_url*: its provider SDK's base URL and key variables."""
        return gateway_protocol_definition(self.client_protocol).runtime_env(
            key=key, base_url=f"{base_url}/k/{name}"
        )

    def entries(self, scope: str, name: str) -> tuple[tuple[str, str], tuple[str, str]]:
        """Both catch-alls as (model_name, id): bare, and with the caller's prefix."""
        base = f"{SE_KEY_NAMESPACE}{scope}/{name}"
        marker = hashlib.sha256(f"{base}/{self.credential_id}".encode()).hexdigest()[
            :32
        ]
        return (
            (f"{base}/*", f"{SE_KEY_NAMESPACE}{marker}-bare"),
            (
                f"{base}/{self.harbor_prefix}/*",
                f"{SE_KEY_NAMESPACE}{marker}-{self.harbor_prefix}",
            ),
        )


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
        harbor_prefix=row.harbor_model_prefix,
        client_protocol=row.upstream.client_protocol,
    )


def saved_key_providers() -> frozenset[CredentialProvider]:
    """Providers whose saved API keys an SE key can reach, read from their rows."""
    return frozenset(
        provider
        for provider in CredentialProvider
        if saved_key_route(UUID(int=0), provider) is not None
    )
