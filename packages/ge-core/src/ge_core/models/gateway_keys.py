"""A gateway key: made in Settings, tied to one saved API key, used from any machine.

The key's text carries its credential's id, so the public facade routes a call with
no database or secrets; LiteLLM's allowlist on the key is the actual boundary.
"""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass
from uuid import UUID

from ge_core.models.credential import CredentialProvider
from ge_core.models.model_providers import litellm_byok_provider

__all__ = [
    "REVOKED_CREDENTIAL_VALUE",
    "GatewayKeyRoute",
    "gateway_key_credential",
    "gateway_key_route",
    "gateway_key_text",
]

#: What a retired credential holds. Never deleted: a missing credential makes LiteLLM
#: fall back to the gateway's own provider key (proof 2026-11-08, finding 2).
REVOKED_CREDENTIAL_VALUE = "ge-revoked"

_KEY_TEXT = re.compile(r"sk-ge-gw-([0-9a-f]{32})-[0-9a-f]{64}")


def gateway_key_text(credential_id: UUID) -> str:
    """A new key's whole text: its credential's id, then a random secret."""
    return f"sk-ge-gw-{credential_id.hex}-{secrets.token_hex(32)}"


def gateway_key_credential(key: str) -> str | None:
    """The credential id (hex) a gateway key names, or None for any other text."""
    matched = _KEY_TEXT.fullmatch(key)
    return matched[1] if matched else None


@dataclass(frozen=True, slots=True)
class GatewayKeyRoute:
    """How the gateway serves any model on one saved API key."""

    credential_id: UUID
    litellm_provider: str
    api_base: str
    #: The prefix a caller may write (`anthropic/<model>`), served by its own entry.
    harbor_prefix: str

    @property
    def credential_name(self) -> str:
        """LiteLLM's name for the row holding this saved key."""
        return f"ge-gw-cred-{self.credential_id.hex}"

    @property
    def entry(self) -> str:
        """The name every model on this saved key sits under."""
        return f"ge-gw-{self.credential_id.hex}"

    def catch_alls(self) -> tuple[tuple[str, str], tuple[str, str]]:
        """Both entries as (model_name, id): bare, and with the caller's prefix."""
        return (
            (f"{self.entry}/*", f"{self.entry}-bare"),
            (
                f"{self.entry}/{self.harbor_prefix}/*",
                f"{self.entry}-{self.harbor_prefix}",
            ),
        )


def gateway_key_route(
    credential_id: UUID, provider: CredentialProvider
) -> GatewayKeyRoute | None:
    """This saved key's route from its provider's row; None with no API-key row."""
    row = litellm_byok_provider(provider)
    if row is None or row.upstream is None or row.harbor_model_prefix is None:
        return None
    return GatewayKeyRoute(
        credential_id=credential_id,
        litellm_provider=row.upstream.litellm_provider,
        api_base=row.upstream.api_base,
        harbor_prefix=row.harbor_model_prefix,
    )
