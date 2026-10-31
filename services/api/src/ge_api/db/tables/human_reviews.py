"""Frozen human-review collections, private presentations and categorical revisions."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at, digest_check


class HumanReviewCollection(Base):
    """One immutable task comparison inside its original run group."""

    __tablename__ = "human_review_collections"
    __table_args__ = (
        sa.UniqueConstraint("group_id", "task_id", "renderer_policy_version"),
        sa.ForeignKeyConstraint(
            ["group_id", "task_id"],
            ["run_group_tasks.group_id", "run_group_tasks.task_id"],
            ondelete="CASCADE",
        ),
        digest_check("task_digest"),
        digest_check("contract_digest"),
        digest_check("membership_digest"),
        sa.CheckConstraint("intended_count BETWEEN 1 AND 32", name="intended_bounded"),
        sa.CheckConstraint(
            "state IN ('collecting_runs', 'waiting_for_artifacts', "
            "'insufficient_eligible_outputs', 'ready')",
            name="state_supported",
        ),
    )

    collection_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    group_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("run_groups.group_id", ondelete="CASCADE"),
        nullable=False,
    )
    task_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    task_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    contract_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    contract_snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    membership_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    renderer_policy_version: Mapped[str] = mapped_column(sa.Text, nullable=False)
    state: Mapped[str] = mapped_column(sa.Text, nullable=False)
    intended_count: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    coverage: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    updated_at: Mapped[datetime] = created_at()
    created_at: Mapped[datetime] = created_at()


class HumanReviewSample(Base):
    """One frozen eligible slot and its digest-addressed prepared display."""

    __tablename__ = "human_review_samples"
    __table_args__ = (
        sa.UniqueConstraint("collection_id", "slot_id"),
        sa.UniqueConstraint("collection_id", "sample_id"),
        digest_check("prepared_digest"),
        digest_check("configuration_digest"),
        sa.CheckConstraint("prepared_size > 0", name="prepared_size_positive"),
    )

    sample_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    collection_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("human_review_collections.collection_id", ondelete="CASCADE"),
        nullable=False,
    )
    slot_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    trial_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False, index=True)
    job_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False, index=True)
    attempt_number: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    configuration_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    configuration: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    prepared_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    prepared_size: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    evidence: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = created_at()


class HumanReviewPresentation(Base):
    """A reviewer's frozen ordering, policy and current decision revision."""

    __tablename__ = "human_review_presentations"
    __table_args__ = (
        sa.UniqueConstraint("collection_id", "reviewer_id"),
        sa.UniqueConstraint("presentation_id", "collection_id"),
        sa.CheckConstraint("revision >= 0", name="revision_nonnegative"),
    )

    presentation_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    collection_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("human_review_collections.collection_id", ondelete="CASCADE"),
        nullable=False,
    )
    reviewer_id: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="RESTRICT"), nullable=False
    )
    policy_version: Mapped[str] = mapped_column(sa.Text, nullable=False)
    revision: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)
    revealed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    created_at: Mapped[datetime] = created_at()


class HumanReviewCandidate(Base):
    """An opaque candidate label mapped to one frozen eligible sample."""

    __tablename__ = "human_review_candidates"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["presentation_id", "collection_id"],
            [
                "human_review_presentations.presentation_id",
                "human_review_presentations.collection_id",
            ],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["collection_id", "sample_id"],
            ["human_review_samples.collection_id", "human_review_samples.sample_id"],
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("presentation_id", "candidate_id"),
        sa.UniqueConstraint("presentation_id", "sample_id"),
        sa.UniqueConstraint("presentation_id", "ordinal"),
        sa.CheckConstraint("ordinal >= 0", name="ordinal_nonnegative"),
    )

    candidate_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    presentation_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    collection_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    sample_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    ordinal: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    label: Mapped[str] = mapped_column(sa.Text, nullable=False)


class HumanReviewDecision(Base):
    """An append-only personal outcome; even a saved skip exposes identities."""

    __tablename__ = "human_review_decisions"
    __table_args__ = (
        sa.UniqueConstraint("presentation_id", "idempotency_key"),
        digest_check("request_digest"),
        sa.CheckConstraint("revision > 0", name="revision_positive"),
        sa.CheckConstraint("length(notes) <= 16000", name="notes_bounded"),
        sa.CheckConstraint(
            "cardinality(selected_candidate_ids) <= 32", name="selection_bounded"
        ),
        sa.CheckConstraint(
            "length(btrim(idempotency_key)) BETWEEN 1 AND 128", name="key_bounded"
        ),
        sa.CheckConstraint(
            "(outcome = 'favorite' AND cardinality(selected_candidate_ids) = 1) OR "
            "(outcome = 'tie' AND cardinality(selected_candidate_ids) >= 2) OR "
            "(outcome IN ('none', 'skip') AND cardinality(selected_candidate_ids) = 0)",
            name="outcome_shape",
        ),
    )

    presentation_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("human_review_presentations.presentation_id", ondelete="CASCADE"),
        primary_key=True,
    )
    revision: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    outcome: Mapped[str] = mapped_column(sa.Text, nullable=False)
    selected_candidate_ids: Mapped[list[UUID]] = mapped_column(
        ARRAY(sa.Uuid), nullable=False
    )
    notes: Mapped[str] = mapped_column(sa.Text, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(sa.Text, nullable=False)
    request_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    created_at: Mapped[datetime] = created_at()


class HumanReviewPreparation(Base):
    """One active cohort reservation held by a live dedicated database connection."""

    __tablename__ = "human_review_preparations"
    __table_args__ = (
        sa.Index("ix_human_review_preparations_principal_id", "principal_id"),
    )

    group_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    task_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    policy_version: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    principal_id: Mapped[str] = mapped_column(sa.Text, nullable=False)
    token: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    backend_pid: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    backend_started_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False
    )


class HumanReviewReadReservation(Base):
    """One logical document read owned by a live backend independently of its group."""

    __tablename__ = "human_review_read_reservations"
    __table_args__ = (
        sa.Index("ix_human_review_read_reservations_principal_id", "principal_id"),
    )

    token: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    principal_id: Mapped[str] = mapped_column(sa.Text, nullable=False)
    backend_pid: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    backend_started_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False
    )
