"""Narrow plugin history projections maintained by source-table triggers."""

from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base


class PluginHistoryRun(Base):
    """A launched run's shared display fields, excluding source-scoped runs."""

    __tablename__ = "plugin_history_runs"
    __table_args__ = (
        sa.Index(
            "ix_plugin_history_runs_plugin_created_id",
            "plugin",
            sa.text("created_at DESC"),
            sa.text("analysis_id DESC"),
        ),
    )

    analysis_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    plugin: Mapped[str] = mapped_column(sa.Text)
    created_at: Mapped[str] = mapped_column(sa.Text)
    target_kind: Mapped[str] = mapped_column(sa.Text)
    status: Mapped[str] = mapped_column(sa.Text)
    producer: Mapped[str] = mapped_column(sa.Text)
    model: Mapped[str | None] = mapped_column(sa.Text)
    #: NULL for shared runs visible to every admin; submitter id for owner-only runs.
    owner_id: Mapped[str | None] = mapped_column(sa.Text)


class PluginHistoryConversation(Base):
    """A conversation's display fields and ordered REST-approved file descriptors."""

    __tablename__ = "plugin_history_conversations"
    __table_args__ = (
        sa.Index(
            "ix_plugin_history_conversations_plugin_created_id",
            "plugin",
            sa.text("created_at DESC"),
            sa.text("session_id DESC"),
        ),
    )

    session_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    plugin: Mapped[str] = mapped_column(sa.Text)
    created_at: Mapped[str] = mapped_column(sa.Text)
    owner_id: Mapped[str] = mapped_column(sa.Text)
    status: Mapped[str] = mapped_column(sa.Text)
    agent: Mapped[str] = mapped_column(sa.Text)
    model: Mapped[str] = mapped_column(sa.Text)
    files: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
