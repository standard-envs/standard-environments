"""Forks whose runs count on the Library task they were forked from."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at


class TaskRunReturn(Base):
    """An admin's record that one unedited fork's runs count on its parent task."""

    __tablename__ = "task_run_returns"
    __table_args__ = (
        # `run_family` needs an index on both arms, or its join scans all of `tasks`.
        sa.Index(
            "ix_task_run_returns_parent_family",
            "parent_org",
            "parent_name",
            "parent_version",
        ),
    )

    fork_task_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("tasks.task_id", ondelete="CASCADE"),
        primary_key=True,
    )
    parent_task_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("tasks.task_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    #: Copied from the two task rows, whose keys never change, so `run_family` can be a
    #: union of two plain tables and keep each one's index.
    fork_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    parent_org: Mapped[str] = mapped_column(sa.Text, nullable=False)
    parent_name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    parent_version: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    returned_by: Mapped[str | None] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="SET NULL")
    )
    returned_at: Mapped[datetime] = created_at()
