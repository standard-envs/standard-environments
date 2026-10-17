"""Authenticated requests for refinement, independent from agent-written proposals."""

from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator

from ge_api.task_qa_schemas import QaModel


class RefinementCreate(QaModel):
    """Select a benchmark Prompts bundle, plugin or overlay and freeze editable text."""

    request_id: UUID
    objective: str = Field(min_length=1, max_length=16000)
    plugin: str | None = None
    overlay_id: UUID | None = None
    prompt_workspace: bool = False
    editable_paths: list[str] = Field(min_length=1, max_length=200)
    parent_id: UUID | None = None
    expected_context_revision: int = Field(ge=1)

    @model_validator(mode="after")
    def one_target(self) -> "RefinementCreate":
        """A target names one registered plugin, overlay or benchmark Prompts bundle."""
        if (
            sum(
                (
                    self.plugin is not None,
                    self.overlay_id is not None,
                    self.prompt_workspace,
                )
            )
            != 1
        ):
            raise ValueError("select exactly one plugin, overlay or Prompts bundle")
        if len(self.editable_paths) != len(set(self.editable_paths)):
            raise ValueError("editable paths must be unique")
        return self


class RefinementDecision(QaModel):
    """A human's explicit revision decision with concurrency protection."""

    decision: Literal["reject", "activate", "rollback", "apply_draft"]
    reason: str = Field(min_length=1, max_length=8000)
    expected_active_id: UUID | None = None
    reviewed_candidate_overlay_id: UUID | None = None


class RefinementExperiment(QaModel):
    """The immutable task set the user will compare with a fixed evaluator."""

    benchmark_id: UUID
    task_ids: list[UUID] = Field(min_length=1, max_length=200)


class SkillReset(QaModel):
    """Clear an owned default without reading its original evidence."""

    target_key: str
    expected_active_id: UUID
