"""Shared values passed between prompt discovery and approval orchestration."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ge_api.services.prompt_discovery import PromptSourceIdentity, RepoRead
    from ge_core.ports.storage import StoredObject


@dataclass(frozen=True)
class PromptDiscovery:
    """Eligible files and the source identity observed in the same discovery."""

    files: list[dict[str, Any]]
    source: PromptSourceIdentity | None = None


@dataclass(frozen=True)
class ApprovalInputs:
    """Remote bases and the conversation/candidate state authorizing their fetch."""

    state: str
    discovery: PromptDiscovery
    prepared: RepoRead | None
    committed_blobs: dict[str, StoredObject]
