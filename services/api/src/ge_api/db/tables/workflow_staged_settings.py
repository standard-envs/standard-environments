"""The Loop settings staged before the refinement service is there (ADR-0110)."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at


class WorkflowStagedSetting(Base):
    """One setting of a whole workflow or one of its lanes, until the service takes it.
    Clearing it deletes the row."""

    __tablename__ = "workflow_staged_settings"

    workflow_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("trace_folders.folder_id", ondelete="CASCADE"),
        primary_key=True,
    )
    #: The lane it is for; empty for the workflow's own.
    lane: Mapped[str] = mapped_column(sa.Text, primary_key=True, server_default="")
    #: The service's name for the setting, whose registry decides which there are.
    name: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    value: Mapped[str] = mapped_column(sa.Text, nullable=False)
    saved_at: Mapped[datetime] = created_at()
