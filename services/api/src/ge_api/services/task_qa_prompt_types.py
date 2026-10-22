"""Shared values passed between prompt discovery and approval orchestration."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

from ge_api.task_qa_schemas import QaPropose

if TYPE_CHECKING:
    from ge_api.services.prompt_discovery import PromptSourceIdentity, RepoRead
    from ge_core.ports.storage import StoredObject


@dataclass(frozen=True)
class PromptDiscovery:
    """Eligible files and the source identity observed in the same discovery."""

    files: list[dict[str, Any]]
    source: PromptSourceIdentity | None = None
    skill_roots: tuple[str, ...] = ()
    edited_paths: frozenset[str] = frozenset()
    #: Listed files Task QA cannot edit, each with its path, kind and reason.
    unavailable: tuple[dict[str, str], ...] = ()
    #: The skill and instruction files a Prompts view ticks from, as Prompts lists them.
    tick_skills: tuple[str, ...] = ()
    tick_instructions: tuple[str, ...] = ()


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


@dataclass(frozen=True)
class PromptCall:
    """One validated prompt request shared by detached preparation and execution."""

    name: str
    path: str | None = None
    proposal: QaPropose | None = None

    @property
    def paths(self) -> set[str]:
        """Return the immutable bases this parsed request may consume."""
        if self.proposal is not None:
            return {change.path for change in self.proposal.changes}
        return {self.path} if self.path is not None else set()


def parse_prompt_call(name: str, arguments: dict[str, Any]) -> PromptCall:
    """Validate each prompt tool's arguments once before detached source reads."""
    try:
        if name == "prompts":
            return PromptCall(name)
        if name == "read_prompt":
            path = arguments["path"]
            if not isinstance(path, str):
                raise ValueError("Prompt path must be text")
            return PromptCall(name, path=path)
        if name == "prepare_proposal":
            return PromptCall(name, proposal=QaPropose.model_validate(arguments))
    except (KeyError, ValueError, TypeError) as exc:
        raise HTTPException(422, "Invalid evidence tool arguments") from exc
    raise HTTPException(422, "Unknown prompt tool")
