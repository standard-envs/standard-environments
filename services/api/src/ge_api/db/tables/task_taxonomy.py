"""Dynamic domain and category vocabulary for task projections."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at

KIND_CHECK = "kind IN ('domain','category')"


class TaskTaxonomyTerm(Base):
    """A stable display label in one taxonomy namespace."""

    __tablename__ = "task_taxonomy_terms"
    __table_args__ = (
        sa.UniqueConstraint("kind", "canonical_label", name="uq_taxonomy_label"),
        sa.CheckConstraint(KIND_CHECK, name="kind_closed"),
        sa.CheckConstraint(
            "length(normalized_key) > 0 AND length(canonical_label) > 0",
            name="text_nonempty",
        ),
    )

    kind: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    normalized_key: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    canonical_label: Mapped[str] = mapped_column(sa.Text, nullable=False)
    created_at: Mapped[datetime] = created_at()


class TaskTaxonomyAlias(Base):
    """A confirmed same-kind alias for one canonical term."""

    __tablename__ = "task_taxonomy_aliases"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ("kind", "canonical_key"),
            ("task_taxonomy_terms.kind", "task_taxonomy_terms.normalized_key"),
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(KIND_CHECK, name="kind_closed"),
    )

    kind: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    normalized_alias: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    canonical_key: Mapped[str] = mapped_column(sa.Text, nullable=False)
    created_by: Mapped[str] = mapped_column(
        sa.Text,
        sa.ForeignKey("users.user_id", ondelete="RESTRICT"),
        nullable=False,
    )
    created_at: Mapped[datetime] = created_at()


class TaskTaxonomySuggestion(Base):
    """A non-mutating candidate match for later human review."""

    __tablename__ = "task_taxonomy_suggestions"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ("kind", "proposed_key"),
            ("task_taxonomy_terms.kind", "task_taxonomy_terms.normalized_key"),
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "kind",
            "catalog_dataset_id",
            "source_task_id",
            "normalized_value",
            "proposed_key",
            name="uq_taxonomy_suggestion",
        ),
        sa.CheckConstraint(KIND_CHECK, name="kind_closed"),
    )

    suggestion_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    kind: Mapped[str] = mapped_column(sa.Text, nullable=False)
    catalog_dataset_id: Mapped[str] = mapped_column(sa.Text, nullable=False)
    source_task_id: Mapped[str] = mapped_column(sa.Text, nullable=False)
    raw_value: Mapped[str] = mapped_column(sa.Text, nullable=False)
    normalized_value: Mapped[str] = mapped_column(sa.Text, nullable=False)
    proposed_key: Mapped[str] = mapped_column(sa.Text, nullable=False)
    reason: Mapped[str] = mapped_column(sa.Text, nullable=False)
    created_at: Mapped[datetime] = created_at()
