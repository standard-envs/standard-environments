"""Shared values passed between prompt discovery and approval orchestration."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ge_api.services.prompt_discovery import PromptSourceIdentity


@dataclass(frozen=True)
class PromptDiscovery:
    """Eligible files and the source identity observed in the same discovery."""

    files: list[dict[str, Any]]
    source: PromptSourceIdentity | None = None
    skill_roots: tuple[str, ...] = ()
