"""Shared values passed between prompt discovery and approval orchestration."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ge_api.services.prompt_discovery import PromptSourceIdentity, RepoRead
    from ge_api.services.task_tree import ManifestReadBudget
    from ge_core.ports.storage import StoredObject


@dataclass(frozen=True)
class PromptDiscovery:
    """Eligible files and the source identity observed in the same discovery."""

    files: list[dict[str, Any]]
    source: PromptSourceIdentity | None = None
    skill_roots: tuple[str, ...] = ()
    budget: ManifestReadBudget | None = None


@dataclass(frozen=True)
class PromptInputs:
    """A source-bound listing and verified immutable bases for a final transaction."""

    discovery: PromptDiscovery
    prepared: RepoRead | None
    committed_blobs: dict[str, StoredObject]


@dataclass(frozen=True)
class ApprovalInputs(PromptInputs):
    """Remote bases and the conversation/candidate state authorizing their fetch."""

    state: str
