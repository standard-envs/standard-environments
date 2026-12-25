"""The day each deleted workflow and closed account is removed for good (ADR-0096)."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, Timestamp, created_at


class DataRemoval(Base):
    """One deleted workflow or closed account, or the lanes that kept such a workflow's
    sessions, and how far its removal has come. It outlives every row it names."""

    __tablename__ = "data_removals"
    __table_args__ = (
        # Postgres 15+: an account's row has no workflow, and must be the only one.
        sa.UniqueConstraint(
            "owner_id", "workflow_id", "kept_in", postgresql_nulls_not_distinct=True
        ),
    )

    removal_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid4)
    owner_id: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: Empty for a closed account.
    workflow_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    #: The owner's workflow that kept the sessions of `workflow_id`, someone else's or
    #: their own. Only its `lanes` are removed then (ADR-0099).
    kept_in: Mapped[UUID | None] = mapped_column(sa.Uuid)
    #: They hold the deleted workflow's name, so they are emptied as `name` is.
    lanes: Mapped[list[str] | None] = mapped_column(sa.ARRAY(sa.Text))
    #: What its owner called the workflow, until it is removed.
    name: Mapped[str | None] = mapped_column(sa.Text)
    #: Not removed before this time.
    remove_at: Mapped[datetime] = mapped_column(Timestamp, nullable=False)
    #: When the refinement service said that none of its jobs is left.
    stopped_at: Mapped[datetime | None] = mapped_column(Timestamp)
    removed_at: Mapped[datetime | None] = mapped_column(Timestamp)
    #: The calls in a row that did not get it further, and when the next one goes.
    attempts: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default="0"
    )
    next_attempt_at: Mapped[datetime | None] = mapped_column(Timestamp)
    last_error: Mapped[str | None] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = created_at()
