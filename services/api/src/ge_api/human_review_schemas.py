"""Commands and blinded projections for group-scoped human review."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def public_review_evidence(evidence: dict[str, Any]) -> dict[str, Any]:
    """Copy public provenance fields without server-private credential certificates."""
    public = {
        name: evidence[name]
        for name in (
            "policy_version",
            "scrub_version",
            "boundary",
            "boundary_evidence",
            "baseline_sha256",
            "document_sha256",
            "files",
            "notices",
        )
        if name in evidence
    }
    if "files" in public:
        public["files"] = {
            path: {
                name: metadata[name]
                for name in (
                    "raw_sha256",
                    "scrubbed_sha256",
                    "display_sha256",
                    "raw_bytes",
                )
                if name in metadata
            }
            for path, metadata in public["files"].items()
        }
    return public


class HumanReviewSave(BaseModel):
    """An authenticated personal decision against an expected revision."""

    model_config = ConfigDict(extra="forbid")
    presentation_id: UUID
    expected_revision: int = Field(ge=0)
    idempotency_key: str = Field(min_length=1, max_length=128, pattern=r"\S")
    outcome: Literal["favorite", "tie", "none", "skip"]
    selected_candidate_ids: list[UUID] = Field(default_factory=list, max_length=32)
    notes: str = Field(default="", max_length=16000)

    @field_validator("notes", "idempotency_key")
    @classmethod
    def validate_scalar_text(cls, value: str) -> str:
        """Reject lone surrogates before decision text is hashed or stored as UTF-8."""
        if any(0xD800 <= ord(character) <= 0xDFFF for character in value):
            raise ValueError("text must contain only Unicode scalar values")
        return value

    @model_validator(mode="after")
    def validate_selection(self) -> HumanReviewSave:
        """Require the portable outcome shape and distinct candidate identities."""
        count = len(self.selected_candidate_ids)
        if count != len(set(self.selected_candidate_ids)):
            raise ValueError("selected candidates must be distinct")
        if (
            (self.outcome == "favorite" and count != 1)
            or (self.outcome == "tie" and count < 2)
            or (self.outcome in {"none", "skip"} and count != 0)
        ):
            raise ValueError("favorite selects one, tie at least two, none/skip zero")
        return self


class HumanReviewDecisionRead(BaseModel):
    """One saved categorical revision with its exact opaque selections."""

    model_config = ConfigDict(from_attributes=True)
    revision: int
    outcome: Literal["favorite", "tie", "none", "skip"]
    selected_candidate_ids: list[UUID]
    notes: str
    created_at: datetime


class HumanReviewCandidateRead(BaseModel):
    """A candidate exposes no execution identity before a saved decision."""

    candidate_id: UUID
    label: str
    notices: list[str] = Field(default_factory=list)
    identity: dict[str, Any] | None = None

    @field_validator("identity")
    @classmethod
    def project_public_evidence(
        cls, identity: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        """Project public evidence from stored and directly constructed identities."""
        if identity is None or "evidence" not in identity:
            return identity
        return {**identity, "evidence": public_review_evidence(identity["evidence"])}


class HumanReviewRead(BaseModel):
    """A caller's presentation or bounded readiness without hidden model mappings."""

    group_id: UUID
    task_id: UUID
    state: str
    intended_count: int
    eligible_count: int
    unavailable_count: int
    coverage: list[dict[str, Any]] = Field(default_factory=list)
    collection_id: UUID | None = None
    renderer_policy_version: str | None = None
    is_current_policy: bool = True
    previously_revealed: bool = False
    presentation_id: UUID | None = None
    revision: int = 0
    revealed: bool = False
    can_review: bool = False
    candidates: list[HumanReviewCandidateRead] = Field(default_factory=list)
    decision: HumanReviewDecisionRead | None = None
