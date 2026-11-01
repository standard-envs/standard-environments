"""Task QA refinement snapshots, immutable candidates and scoped adoption."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at, digest_check


class SkillRefinement(Base):
    """One evidence-bound proposal attempt; revisions create a linked new attempt."""

    __tablename__ = "skill_refinements"
    __table_args__ = (
        sa.UniqueConstraint("session_id", "request_id"),
        digest_check("packet_digest"),
        digest_check("inputs_digest"),
    )

    refinement_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    session_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("task_qa_sessions.session_id", ondelete="CASCADE"), index=True
    )
    request_id: Mapped[UUID] = mapped_column()
    parent_id: Mapped[UUID | None] = mapped_column(
        sa.ForeignKey("skill_refinements.refinement_id")
    )
    target: Mapped[dict[str, Any]] = mapped_column(JSONB)
    context: Mapped[dict[str, Any]] = mapped_column(JSONB)
    objective: Mapped[str] = mapped_column(sa.Text)
    base_overlay_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("skill_overlays.overlay_id")
    )
    candidate_overlay_id: Mapped[UUID | None] = mapped_column(
        sa.ForeignKey("skill_overlays.overlay_id")
    )
    packet_digest: Mapped[str | None] = mapped_column(sa.Text)
    inputs_digest: Mapped[str | None] = mapped_column(sa.Text)
    analysis_id: Mapped[UUID | None] = mapped_column(
        sa.ForeignKey("analyses.analysis_id")
    )
    proposal_id: Mapped[UUID | None] = mapped_column(
        sa.ForeignKey("task_qa_proposals.proposal_id")
    )
    #: The issue this refinement set out to fix; its rerun's verdict lands there.
    issue_id: Mapped[UUID | None] = mapped_column(
        sa.ForeignKey("improvement_issues.issue_id", ondelete="SET NULL")
    )
    candidate: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    feedback: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    status: Mapped[str] = mapped_column(sa.Text, default="prepared")
    created_at: Mapped[datetime] = created_at()


class SkillActivation(Base):
    """One user's active revision for a plugin or benchmark skill scope."""

    __tablename__ = "skill_activations"
    owner_id: Mapped[str] = mapped_column(
        sa.ForeignKey("users.user_id", ondelete="CASCADE"), primary_key=True
    )
    target_key: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    refinement_id: Mapped[UUID | None] = mapped_column(
        sa.ForeignKey("skill_refinements.refinement_id", ondelete="SET NULL")
    )
    history: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
