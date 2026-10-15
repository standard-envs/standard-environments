"""Immutable refinement packets and evidence-backed file patches."""

from __future__ import annotations

import hashlib
from pathlib import PurePosixPath
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

EDITABLE_PROSE_SUFFIXES = (".md", ".txt", ".md.tmpl")


def activation_chain(
    current: str | None, history: list[dict[str, Any]]
) -> tuple[str, ...]:
    """Return reachable rollback revisions without crossing a shipped-default reset."""
    if current is None:
        return ()
    chain = [current]
    for item in reversed(history):
        if item.get("decision") == "reset":
            break
        if (
            item.get("decision") == "activate"
            and item.get("refinement_id") == chain[-1]
        ):
            previous = item.get("previous_id")
            if not isinstance(previous, str) or previous in chain:
                break
            chain.append(previous)
    return tuple(chain)


def is_normalized_relative(value: str) -> bool:
    """One path spelling must identify one relative bundle entry."""
    path = PurePosixPath(value)
    return (
        bool(value)
        and value != "."
        and not path.is_absolute()
        and str(path) == value
        and ".." not in path.parts
        and "\\" not in value
    )


class Contract(BaseModel):
    """Reject misspelled fields at the agent/application boundary."""

    model_config = ConfigDict(extra="forbid")


class Source(Contract):
    """An immutable, authorized excerpt and its original artifact locator."""

    id: str
    kind: str
    digest: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    path: str
    locator: str
    text: str
    omitted_bytes: int = Field(default=0, ge=0)


class SkillFile(Contract):
    """Exact baseline bytes; only explicitly editable text can be replaced."""

    path: str
    digest: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    content: str


class Packet(Contract):
    """Frozen inputs for one bounded refinement; references are never instructions."""

    schema_version: Literal[1] = 1
    refinement_id: str
    objective: str = Field(min_length=1, max_length=16000)
    base_digest: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    files: list[SkillFile] = Field(min_length=1, max_length=200)
    sources: list[Source] = Field(min_length=1, max_length=500)
    feedback: list[str] = Field(default_factory=list)


class Claim(Contract):
    """A change's evidence and uncertainty, separate from its desired effect."""

    rationale: str = Field(min_length=1, max_length=8000)
    basis: Literal["observed", "inferred", "human_requirement", "project_constraint"]
    source_ids: list[str] = Field(min_length=1)
    expected_effect: str = Field(min_length=1, max_length=4000)
    limitations: list[str] = Field(default_factory=list)


class Change(Contract):
    """A complete replacement for one explicitly editable baseline file."""

    path: str
    base_digest: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    content: str = Field(max_length=2 * 1024 * 1024)
    claims: list[Claim] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def normalized_path(self) -> Change:
        """Refuse aliases and traversal before matching a declared file."""
        if not is_normalized_relative(self.path):
            raise ValueError("change path must be normalized and relative")
        return self


class Candidate(Contract):
    """An isolated proposal; neither evaluation nor activation is implied."""

    schema_version: Literal[1] = 1
    refinement_id: str
    rationale: str = Field(min_length=1, max_length=16000)
    changes: list[Change] = Field(min_length=1, max_length=200)
    counterexamples: list[str]
    evaluation_notes: str = Field(min_length=1, max_length=8000)


def content_digest(data: bytes) -> str:
    """Name exact bytes without normalizing whitespace or file endings."""
    return "sha256:" + hashlib.sha256(data).hexdigest()


def validate_candidate(packet: Packet, candidate: Candidate) -> None:
    """Bind every patch and supporting reference to the frozen packet."""
    if candidate.refinement_id != packet.refinement_id:
        raise ValueError("candidate belongs to a different refinement")
    files = {file.path: file for file in packet.files}
    sources = {source.id for source in packet.sources}
    if len({change.path for change in candidate.changes}) != len(candidate.changes):
        raise ValueError("candidate repeats a changed path")
    for change in candidate.changes:
        base = files.get(change.path)
        if base is None or base.digest != change.base_digest:
            raise ValueError("candidate does not match an editable baseline file")
        if content_digest(base.content.encode()) != base.digest:
            raise ValueError("baseline text does not match its digest")
        if change.content == base.content:
            raise ValueError("candidate must change each named file")
        for claim in change.claims:
            if not set(claim.source_ids).issubset(sources):
                raise ValueError("claim cites evidence outside this packet")
