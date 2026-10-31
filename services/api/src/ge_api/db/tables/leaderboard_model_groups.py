"""Independent model-group setup and ordered group identities."""

from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at


class LeaderboardModelSettings(Base):
    """One shared task setup per benchmark, or per dataset audience."""

    __tablename__ = "leaderboard_model_settings"
    __table_args__ = (
        sa.CheckConstraint(
            "num_nonnulls(custom_benchmark_id, dataset_id) = 1", name="one_owner"
        ),
        sa.CheckConstraint("kind IN ('benchmark', 'public', 'custom')", name="kind"),
        sa.CheckConstraint(
            "dataset_id IS NULL OR kind != 'custom' OR created_by IS NOT NULL",
            name="custom_creator",
        ),
        sa.CheckConstraint(
            "(kind = 'benchmark') = (custom_benchmark_id IS NOT NULL)",
            name="benchmark_kind",
        ),
        sa.Index(
            "uq_model_settings_benchmark",
            "custom_benchmark_id",
            unique=True,
            postgresql_where=sa.text("custom_benchmark_id IS NOT NULL"),
        ),
        sa.Index(
            "uq_model_settings_public",
            "dataset_id",
            unique=True,
            postgresql_where=sa.text("kind = 'public'"),
        ),
        sa.Index(
            "uq_model_settings_custom",
            "dataset_id",
            "created_by",
            unique=True,
            postgresql_where=sa.text("kind = 'custom'"),
        ),
    )

    id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    custom_benchmark_id: Mapped[UUID | None] = mapped_column(
        sa.ForeignKey("custom_benchmarks.benchmark_id", ondelete="CASCADE")
    )
    dataset_id: Mapped[UUID | None] = mapped_column(
        sa.ForeignKey("canonical_dataset_publications.dataset_id", ondelete="CASCADE")
    )
    kind: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: Shared preparers may disappear; a personal dataset setup follows its creator.
    created_by: Mapped[str | None] = mapped_column(
        sa.ForeignKey("users.user_id", ondelete="SET NULL")
    )
    definition: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    aggregate_page: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    aggregate_fingerprint: Mapped[str | None] = mapped_column(sa.Text)
    computed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    dirty: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.true()
    )
    updated_at: Mapped[datetime] = created_at()


class LeaderboardModelGroup(Base):
    """A named exact model identity and its allowed task and harness versions."""

    __tablename__ = "leaderboard_model_groups"
    __table_args__ = (sa.UniqueConstraint("settings_id", "group_id"),)

    id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    settings_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("leaderboard_model_settings.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    group_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    position: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    definition: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
