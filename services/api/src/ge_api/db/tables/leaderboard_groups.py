"""Saved leaderboard groups: the run groups and tasks one comparison covers, owned by a
custom benchmark or a public dataset, one row per group in the editor's order."""

from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at


class LeaderboardGroup(Base):
    """One saved group: its owner, kind, creator, place in the list and the definition
    the editor saved (`LeaderboardComparisonGroup` plus each task's family)."""

    __tablename__ = "leaderboard_groups"
    __table_args__ = (
        sa.CheckConstraint(
            "num_nonnulls(custom_benchmark_id, dataset_id) = 1", name="one_owner"
        ),
        sa.CheckConstraint("kind IN ('benchmark', 'public', 'custom')", name="kind"),
        sa.CheckConstraint(
            "(kind = 'benchmark') = (custom_benchmark_id IS NOT NULL)",
            name="benchmark_kind",
        ),
        sa.UniqueConstraint("custom_benchmark_id", "group_id"),
        sa.UniqueConstraint("dataset_id", "group_id"),
        sa.Index(
            "uq_leaderboard_groups_system_key",
            "dataset_id",
            "system_key",
            unique=True,
            postgresql_where=sa.text("system_key IS NOT NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    group_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    custom_benchmark_id: Mapped[UUID | None] = mapped_column(
        sa.ForeignKey("custom_benchmarks.benchmark_id", ondelete="CASCADE")
    )
    dataset_id: Mapped[UUID | None] = mapped_column(
        sa.ForeignKey("canonical_dataset_publications.dataset_id", ondelete="CASCADE")
    )
    kind: Mapped[str] = mapped_column(sa.Text, nullable=False)
    created_by: Mapped[str | None] = mapped_column(
        sa.ForeignKey("users.user_id", ondelete="CASCADE")
    )
    position: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    definition: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    #: Names a group the platform keeps, so an admin's rename never makes a second one.
    system_key: Mapped[str | None] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = created_at()


class WatchedGroup(Base):
    """Retired `watched_groups`, read by nothing: kept one release so the models match
    the table the old image reads, and dropped with this model in the follow-up."""

    __tablename__ = "watched_groups"
    group_row_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("leaderboard_groups.id", ondelete="CASCADE"), primary_key=True
    )
    watched_by: Mapped[str] = mapped_column(
        sa.ForeignKey("users.user_id", ondelete="CASCADE")
    )
    launched_digest: Mapped[str | None] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = created_at()
