"""Harbor-agent roster contracts without a Harbor runtime dependency.

Harbor owns the names and connection declarations; this module owns only the
stable vocabulary used to carry those declarations across the API boundary.
Keeping the two separate is what lets an API process start when Harbor is not
importable while still refusing to invent a second roster.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from ge_core.models.credential import CredentialKind, CredentialProvider

__all__ = [
    "AgentAvailability",
    "ModelCatalogState",
    "NativeAgentDefinition",
]


class AgentAvailability(StrEnum):
    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"


class ModelCatalogState(StrEnum):
    """What the pinned runtime can honestly say about selectable models."""

    RUNTIME_DEFAULT = "runtime_default"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class NativeAgentDefinition:
    """One entry derived from Harbor's AgentFactory and agent class."""

    name: str
    credential_provider: CredentialProvider | None
    credential_kinds: tuple[CredentialKind, ...]
    model_catalog_state: ModelCatalogState
    model_choices: tuple[str, ...] = ()
    error: str | None = None
