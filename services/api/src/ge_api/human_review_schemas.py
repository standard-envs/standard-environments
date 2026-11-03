"""Commands and blinded projections for group-scoped human review."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

#: A saved decision's outcome: one favorite, a tie of two or more, none, or a skip.
HumanReviewOutcome = Literal["favorite", "tie", "none", "skip"]


class HumanReviewSave(BaseModel):
    """An authenticated personal decision against an expected revision."""

    model_config = ConfigDict(extra="forbid")
    presentation_id: UUID
    expected_revision: int = Field(ge=0)
    idempotency_key: str = Field(min_length=1, max_length=128, pattern=r"\S")
    outcome: HumanReviewOutcome
    selected_candidate_ids: list[UUID] = Field(default_factory=list)
    notes: str = ""
    #: Task versions the reviewer had shown; omitted means every version in the round.
    shown_task_ids: list[UUID] | None = None

    @field_validator("notes")
    @classmethod
    def validate_notes(cls, notes: str) -> str:
        """Refuse a lone surrogate here instead of failing at the request digest."""
        notes.encode()
        return notes

    @model_validator(mode="after")
    def validate_selection(self) -> HumanReviewSave:
        """Require the portable outcome shape and distinct candidate identities."""
        count = len(self.selected_candidate_ids)
        if count != len(set(self.selected_candidate_ids)):
            raise ValueError("selected candidates must be distinct")
        shown = self.shown_task_ids
        if shown is not None and (not shown or len(shown) != len(set(shown))):
            raise ValueError("shown versions must be distinct, and at least one")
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
    outcome: HumanReviewOutcome
    selected_candidate_ids: list[UUID]
    notes: str
    shown_task_ids: list[UUID] = Field(default_factory=list)
    created_at: datetime


class HumanReviewCandidateRead(BaseModel):
    """A candidate exposes no execution identity before a saved decision."""

    candidate_id: UUID
    label: str
    #: The task version the candidate ran; task-level, so it names no model.
    task_id: UUID
    version: int
    notices: list[str] = Field(default_factory=list)
    identity: dict[str, Any] | None = None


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
    round_number: int | None = None
    presentation_id: UUID | None = None
    revision: int = 0
    revealed: bool = False
    can_review: bool = False
    candidates: list[HumanReviewCandidateRead] = Field(default_factory=list)
    decision: HumanReviewDecisionRead | None = None
