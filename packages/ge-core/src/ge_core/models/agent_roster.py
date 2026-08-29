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
    "CREDENTIALLESS_NATIVE_AGENTS",
    "HARBOR_0_21_NATIVE_AGENT_NAMES",
    "HarnessRoutingClass",
    "HarnessRoutingMechanism",
    "ModelCatalogState",
    "NativeAgentDefinition",
    "SUBSCRIPTION_CLI_NATIVE_AGENTS",
]


# Harbor 0.21 is exactly pinned by the workspace lock -- since the agy patches,
# at a fork commit rather than a released version (`ge_core.harbor.pin`), whose
# upstream base adds `mcode` and `fx` to the factory.  This ordered fallback is
# the API-only process's last-resort contract when Harbor is not installed: it
# keeps startup and validation deterministic without pretending an optional
# import succeeded.  The lazy adapter still retries discovery on every request
# until it can confirm these names from AgentFactory itself.
HARBOR_0_21_NATIVE_AGENT_NAMES = (
    "oracle",
    "nop",
    "acp",
    "terminus-2",
    "claude-code",
    "copilot-cli",
    "aider",
    "cline-cli",
    "codex",
    "cortex-code",
    "cursor-cli",
    "gemini-cli",
    "antigravity-cli",
    "antigravity-sdk",
    "rovodev-cli",
    "goose",
    "grok-build",
    "hermes",
    "kimi-code",
    "kimi-cli",
    "langgraph",
    "deerflow",
    "mini-swe-agent",
    "nemo-agent",
    "swe-agent",
    "opencode",
    "mimo",
    "mcode",
    "openclaw",
    "openhands",
    "openhands-sdk",
    "pi",
    "qwen-coder",
    "devin",
    "trae-agent",
    "computer-1",
    "eve",
    "fx",
    "dspy-rlm",
    "vibe",
)

CREDENTIALLESS_NATIVE_AGENTS = frozenset({"nop", "oracle"})
SUBSCRIPTION_CLI_NATIVE_AGENTS = frozenset({"antigravity-cli", "claude-code", "codex"})


class AgentAvailability(StrEnum):
    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"


class ModelCatalogState(StrEnum):
    """What the API can honestly say about selectable models."""

    RUNTIME_DEFAULT = "runtime_default"
    CREDENTIAL_DERIVED = "credential_derived"
    UNKNOWN = "unknown"


class HarnessRoutingClass(StrEnum):
    """How the pinned harness receives model routing and credentials."""

    SHARED_ROUTING = "shared-routing"
    ADAPTER_ROUTING = "adapter-routing"
    SUBSCRIPTION_CLI = "subscription-cli"
    CREDENTIALLESS = "credentialless"
    UNPROVEN = "unproven"


class HarnessRoutingMechanism(StrEnum):
    """The pinned source seam Harbor uses to configure one harness."""

    RESOLVED_MODEL_CONNECTION = "resolved_model_connection"
    AGENT_ENV = "agent_env"
    EXTERNAL_CLI = "external_cli"
    CREDENTIALLESS = "credentialless"
    UNDETERMINED = "undetermined"


@dataclass(frozen=True)
class NativeAgentDefinition:
    """One entry derived from Harbor's AgentFactory and agent class."""

    name: str
    credential_provider: CredentialProvider | None
    credential_kinds: tuple[CredentialKind, ...]
    model_catalog_state: ModelCatalogState
    error: str | None = None
    discovery_fallback: bool = False
    #: Opaque pinned-Harbor ModelConnectionSpec. The shared contract never
    #: imports Harbor; the API adapter passes this only to Harbor's resolver.
    model_connection: object | None = None
