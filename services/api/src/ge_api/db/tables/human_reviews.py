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
    """One round of a task's comparison across its versions and every run group in its
    scope."""

    __tablename__ = "human_review_collections"
    __table_args__ = (
        sa.Index(
            "uq_human_review_collections_scope_task_name_round",
            "scope_key",
            "task_org",
            "task_name",
            "round_number",
            unique=True,
        ),
        sa.CheckConstraint(
            "custom_benchmark_id IS NOT NULL OR owner_id IS NOT NULL", name="has_scope"
        ),
        sa.CheckConstraint("round_number >= 1", name="round_positive"),
        digest_check("task_digest"),
        digest_check("contract_digest"),
        digest_check("membership_digest"),
        digest_check("inventory_digest"),
        sa.CheckConstraint("intended_count >= 1", name="intended_positive"),
        sa.CheckConstraint(
            "state IN ('collecting_runs', 'waiting_for_artifacts', "
            "'insufficient_eligible_outputs', 'ready')",
            name="state_supported",
        ),
    )

    collection_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    custom_benchmark_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("custom_benchmarks.benchmark_id", ondelete="CASCADE"),
    )
    owner_id: Mapped[str | None] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="CASCADE")
    )
    #: `_Scope.key`: a benchmark's shared groups, or one owner's groups on it or alone.
    scope_key: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: The task a round compares: every version sharing its org and name.
    task_org: Mapped[str] = mapped_column(sa.Text, nullable=False)
    task_name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: The newest launch's version, whose captured contract the round renders under.
    task_id: Mapped[UUID] = mapped_column(
        sa.Uuid, sa.ForeignKey("tasks.task_id", ondelete="CASCADE"), nullable=False
    )
    round_number: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, server_default="1"
    )
    inventory_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    artifacts_pending: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )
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
    """One frozen eligible slot and the CAS objects holding its prepared display."""

    __tablename__ = "human_review_samples"
    __table_args__ = (
        sa.UniqueConstraint("collection_id", "slot_id"),
        sa.UniqueConstraint("collection_id", "sample_id"),
        digest_check("prepared_digest"),
        digest_check("original_digest"),
        digest_check("revised_digest"),
        digest_check("redline_digest"),
        digest_check("configuration_digest"),
        sa.CheckConstraint("prepared_size > 0", name="prepared_size_positive"),
    )

    sample_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    collection_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("human_review_collections.collection_id", ondelete="CASCADE"),
        nullable=False,
    )
    #: Deleting the slot deletes the whole round (trigger `human_review_round_gone`).
    slot_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("run_group_attempt_slots.slot_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    trial_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False, index=True)
    job_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False, index=True)
    attempt_number: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    configuration_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    configuration: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    prepared_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    prepared_size: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    original_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    original_size: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    revised_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    revised_size: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    redline_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    redline_size: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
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
    #: The task versions the reviewer had shown; empty on decisions saved before this.
    shown_task_ids: Mapped[list[UUID]] = mapped_column(
        ARRAY(sa.Uuid), nullable=False, server_default="{}"
    )
    idempotency_key: Mapped[str] = mapped_column(sa.Text, nullable=False)
    request_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    created_at: Mapped[datetime] = created_at()


class HumanReviewRequest(Base):
    """Append-only FK-free review capture request emitted in a source transaction."""

    __tablename__ = "human_review_requests"
    __table_args__ = (
        # Slice C transfer batch: order untouched requests ahead of failed attempts.
        sa.Index(
            "ix_human_review_requests_attempt_order",
            sa.text("last_attempted_at NULLS FIRST"),
            "request_id",
        ),
        # Slice E bounded idle probe: routed raw requests for worker deployment D.
        sa.Index(
            "ix_human_review_requests_new_deployment",
            "new_deployment",
            "request_id",
            postgresql_where=sa.text("new_deployment IS NOT NULL"),
        ),
        # Slice E bounded idle probe: retag moves leaving worker deployment D.
        sa.Index(
            "ix_human_review_requests_old_deployment",
            "old_deployment",
            "request_id",
            postgresql_where=sa.text("old_deployment IS NOT NULL"),
        ),
        # Slice E bounded idle probe: unrouted/global raw requests any worker expands.
        sa.Index(
            "ix_human_review_requests_unrouted",
            "request_id",
            postgresql_where=sa.text(
                "new_deployment IS NULL AND old_deployment IS NULL"
            ),
        ),
    )

    request_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.Identity(always=True), primary_key=True
    )
    source_table: Mapped[str] = mapped_column(sa.Text, nullable=False)
    reason: Mapped[str] = mapped_column(sa.Text, nullable=False)
    job_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    group_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    task_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    slot_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    collection_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    custom_benchmark_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    submitted_by: Mapped[str | None] = mapped_column(sa.Text)
    owner_only: Mapped[bool | None] = mapped_column(sa.Boolean)
    launch_deployment: Mapped[str | None] = mapped_column(sa.Text)
    scope_key: Mapped[str | None] = mapped_column(sa.Text)
    task_org: Mapped[str | None] = mapped_column(sa.Text)
    task_name: Mapped[str | None] = mapped_column(sa.Text)
    old_deployment: Mapped[str | None] = mapped_column(sa.Text)
    new_deployment: Mapped[str | None] = mapped_column(sa.Text)
    old_route_token: Mapped[UUID | None] = mapped_column(sa.Uuid)
    new_route_token: Mapped[UUID | None] = mapped_column(sa.Uuid)
    attempt_number: Mapped[int | None] = mapped_column(sa.Integer)
    artifacts_pending: Mapped[bool | None] = mapped_column(sa.Boolean)
    payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = created_at()
    last_attempted_at: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True)
    )


class HumanReviewRecipient(Base):
    """Sparse FK-free pending review work item routed to one deployment and owner."""

    __tablename__ = "human_review_recipients"
    __table_args__ = (
        # Slice C/E active candidate lookup and bounded idle probe by deployment D.
        sa.Index(
            "ix_human_review_recipients_deployment_owner",
            "deployment",
            "group_id",
            "task_id",
            "recipient_id",
        ),
        # Slice D pre-inventory recipient-ID freeze E and artifacts_pending checks.
        sa.Index(
            "ix_human_review_recipients_scope_family",
            "deployment",
            "scope_key",
            "task_org",
            "task_name",
            "recipient_id",
        ),
        # Slice C retag transfer: readdress outstanding recipients by source_job_id.
        sa.Index(
            "ix_human_review_recipients_source_job",
            "source_job_id",
            postgresql_where=sa.text("source_job_id IS NOT NULL"),
        ),
    )

    recipient_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.Identity(always=True), primary_key=True
    )
    source_request_id: Mapped[int | None] = mapped_column(sa.BigInteger)
    group_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    task_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    scope_key: Mapped[str] = mapped_column(sa.Text, nullable=False)
    task_org: Mapped[str] = mapped_column(sa.Text, nullable=False)
    task_name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    deployment: Mapped[str] = mapped_column(sa.Text, nullable=False)
    reason: Mapped[str] = mapped_column(sa.Text, nullable=False)
    source_job_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    source_route_token: Mapped[UUID | None] = mapped_column(sa.Uuid)
    source_collection_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    created_at: Mapped[datetime] = created_at()


class HumanReviewCaptureState(Base):
    """Single-row private state tracking resumable seeding of pending review work."""

    __tablename__ = "human_review_capture_state"
    __table_args__ = (sa.CheckConstraint("id", name="one_row"),)

    id: Mapped[bool] = mapped_column(
        sa.Boolean, primary_key=True, server_default=sa.true()
    )
    seed_cursor_group_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    seed_cursor_task_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    seed_completed_at: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True)
    )
    updated_at: Mapped[datetime] = created_at()
