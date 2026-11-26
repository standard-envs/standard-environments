"""Legacy task labels and controlled taxonomy classification records."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at, digest_check

KIND_CHECK = "kind IN ('domain','category')"
AXIS_CHECK = "axis IN ('domain','capability','environment')"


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


class TaskTaxonomyRegistryTerm(Base):
    """One term in a versioned, closed benchmark taxonomy."""

    __tablename__ = "task_taxonomy_registry_terms"
    __table_args__ = (
        sa.UniqueConstraint(
            "taxonomy_version", "axis", "label", name="uq_taxonomy_registry_label"
        ),
        sa.CheckConstraint(AXIS_CHECK, name="axis_closed"),
        sa.CheckConstraint(
            "length(term_key) > 0 AND length(label) > 0 AND length(definition) > 0",
            name="text_nonempty",
        ),
        sa.CheckConstraint("sort_order >= 0", name="sort_order_non_negative"),
    )

    taxonomy_version: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    axis: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    term_key: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    label: Mapped[str] = mapped_column(sa.Text, nullable=False)
    definition: Mapped[str] = mapped_column(sa.Text, nullable=False)
    sort_order: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    created_at: Mapped[datetime] = created_at()


class TaskTaxonomyClassificationRun(Base):
    """Immutable evidence and decisions from one classifier attempt."""

    __tablename__ = "task_taxonomy_classification_runs"
    __table_args__ = (
        sa.UniqueConstraint(
            "classification_id",
            "task_id",
            "taxonomy_version",
            name="uq_taxonomy_classification_identity",
        ),
        sa.CheckConstraint("status IN ('accepted','unresolved')", name="status_closed"),
        sa.CheckConstraint(
            "cost_usd IS NULL OR cost_usd >= 0", name="cost_non_negative"
        ),
        digest_check("evidence_digest"),
        digest_check("report_digest"),
        sa.Index(
            "ix_task_taxonomy_classification_task_created",
            "task_id",
            "created_at",
        ),
        sa.Index(
            "ix_task_taxonomy_classification_evidence",
            "evidence_digest",
            "taxonomy_version",
            "classifier_version",
        ),
        sa.Index(
            "ix_task_taxonomy_unresolved_retry",
            "taxonomy_version",
            "classifier_version",
            "status",
            "task_id",
            "created_at",
        ),
        sa.Index(
            "ix_task_taxonomy_classification_rollout_operation",
            "rollout_operation_id",
        ),
    )

    # A client-made sentinel key lets a publish's runs go in as one INSERT returning
    # their rows, not one INSERT per run (14,042 for one publish on 2026-11-26).
    classification_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        primary_key=True,
        default=uuid4,
        server_default=sa.func.gen_random_uuid(),
        insert_sentinel=True,
    )
    task_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("tasks.task_id", ondelete="CASCADE"),
        nullable=False,
    )
    evidence_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    taxonomy_version: Mapped[str] = mapped_column(sa.Text, nullable=False)
    classifier_version: Mapped[str] = mapped_column(sa.Text, nullable=False)
    provider: Mapped[str] = mapped_column(sa.Text, nullable=False)
    requested_model: Mapped[str] = mapped_column(sa.Text, nullable=False)
    resolved_model: Mapped[str | None] = mapped_column(sa.Text)
    status: Mapped[str] = mapped_column(sa.Text, nullable=False)
    fallback_reason: Mapped[str | None] = mapped_column(sa.Text)
    decision: Mapped[str] = mapped_column(sa.Text, nullable=False)
    cost_usd: Mapped[Decimal | None] = mapped_column(sa.Numeric(30, 18))
    report_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    rollout_operation_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    created_at: Mapped[datetime] = created_at()


class TaskTaxonomyAssignment(Base):
    """The current accepted assignment for one task and registry term."""

    __tablename__ = "task_taxonomy_assignments"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ("taxonomy_version", "axis", "term_key"),
            (
                "task_taxonomy_registry_terms.taxonomy_version",
                "task_taxonomy_registry_terms.axis",
                "task_taxonomy_registry_terms.term_key",
            ),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ("classification_id", "task_id", "taxonomy_version"),
            (
                "task_taxonomy_classification_runs.classification_id",
                "task_taxonomy_classification_runs.task_id",
                "task_taxonomy_classification_runs.taxonomy_version",
            ),
            name="fk_taxonomy_assignment_classification_identity",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(AXIS_CHECK, name="axis_closed"),
        sa.CheckConstraint(
            "confidence >= 0 AND confidence <= 1", name="confidence_probability"
        ),
        sa.Index(
            "uq_task_taxonomy_primary_assignment",
            "task_id",
            "taxonomy_version",
            "axis",
            unique=True,
            postgresql_where=sa.text("is_primary"),
        ),
        sa.Index(
            "ix_task_taxonomy_assignment_lookup",
            "taxonomy_version",
            "axis",
            "term_key",
            "task_id",
        ),
    )

    task_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("tasks.task_id", ondelete="CASCADE"),
        primary_key=True,
    )
    taxonomy_version: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    axis: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    term_key: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    classification_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        nullable=False,
    )
    confidence: Mapped[float] = mapped_column(sa.Float, nullable=False)
    is_primary: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, default=False)
