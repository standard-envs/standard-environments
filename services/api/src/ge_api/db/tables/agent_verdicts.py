"""Stored deferred roster verdicts per viewer, harness and context (STA-224)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, Timestamp

#: The two stored contexts, as the `context_known` check constraint allows them.
VerdictContext = Literal["trial", "plugin"]


class AgentVerdict(Base):
    """One `GET /agents?defer_models=true` row as REST sends it, for one context."""

    __tablename__ = "agent_verdicts"
    __table_args__ = (
        sa.CheckConstraint("context IN ('trial', 'plugin')", name="context_known"),
    )

    user_id: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="CASCADE"), primary_key=True
    )
    #: `trial` reads the roster as a launch does; `plugin` as `plugin_picks=true`.
    context: Mapped[VerdictContext] = mapped_column(sa.Text, primary_key=True)
    harness: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    #: The row's place in the roster REST returns.
    position: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    verdict: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    #: Set on a self-hosted trial row while the viewer holds a public endpoint probed
    #: over 30 min ago; its reader asks once for `POST /agents/reprobe`.
    reprobe_due: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )
    updated_at: Mapped[datetime] = mapped_column(Timestamp, nullable=False)


class AgentPickCard(Base):
    """What a saved plugin pick's card opens on, for one viewer and harness: their
    `GET /agents` row in full (STA-230)."""

    __tablename__ = "agent_pick_cards"

    user_id: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="CASCADE"), primary_key=True
    )
    harness: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    #: `{row, shared_models, credential_ids}`: the compact read's item and model table,
    #: and the viewer's own picked keys whose model lists it holds.
    card: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(Timestamp, nullable=False)


class AgentVerdictViewer(Base):
    """A viewer's rebuild marker, set by source triggers and cleared by its rebuild."""

    __tablename__ = "agent_verdict_viewers"
    __table_args__ = (
        sa.Index(
            "ix_agent_verdict_viewers_dirty",
            "user_id",
            postgresql_where=sa.text("dirty_version IS NOT NULL"),
        ),
        sa.Index(
            "ix_agent_verdict_viewers_cards",
            "user_id",
            postgresql_where=sa.text("cards_version IS NOT NULL"),
        ),
        sa.Index(
            "ix_agent_verdict_viewers_next_at",
            "next_at",
            postgresql_where=sa.text("next_at IS NOT NULL"),
        ),
    )

    user_id: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="CASCADE"), primary_key=True
    )
    dirty_version: Mapped[UUID | None] = mapped_column(sa.Uuid)
    #: The earliest moment a verdict changes with no write: a probe or key expiring.
    next_at: Mapped[datetime | None] = mapped_column(Timestamp)
    #: Set when only the viewer's cards changed: Zero publishes `dirty_version`, and an
    #: open picker empties while that is set.
    cards_version: Mapped[UUID | None] = mapped_column(sa.Uuid)


class AgentVerdictInputs(Base):
    """The deployment facts the stored verdicts were built under, one row."""

    __tablename__ = "agent_verdict_inputs"
    __table_args__ = (sa.CheckConstraint("scope = 'deployment'", name="one_row"),)

    scope: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    fingerprint: Mapped[str] = mapped_column(sa.Text, nullable=False)
