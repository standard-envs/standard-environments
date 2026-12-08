"""A user's own benchmark: an ordered, owner-only collection of exact task versions.
Member tasks retain their provenance and licence records."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at, digest_check

#: Only `private` is user-settable; `public` is set by an admin's publish.
CUSTOM_BENCHMARK_VISIBILITIES = ("private", "public")


class CustomBenchmark(Base):
    """One user's benchmark: identity, taxonomy and privacy, never membership."""

    __tablename__ = "custom_benchmarks"
    __table_args__ = (
        sa.CheckConstraint("length(btrim(name)) > 0", name="name_nonblank"),
        sa.CheckConstraint(
            "visibility IN ('private', 'public')", name="visibility_closed"
        ),
        sa.CheckConstraint(
            "(visibility = 'public') = (published_at IS NOT NULL)",
            name="published_when_public",
        ),
        sa.CheckConstraint(
            "follow_origin IS NULL OR follow_origin IN ('manual', 'auto')",
            name="follow_origin_closed",
        ),
        sa.Index(
            "ix_custom_benchmarks_published_at",
            "published_at",
            postgresql_where=sa.text("visibility = 'public'"),
        ),
        sa.Index(
            "uq_custom_benchmarks_owner_name_live",
            "owner_id",
            "name",
            unique=True,
            postgresql_where=sa.text("archived_at IS NULL"),
        ),
        sa.CheckConstraint(
            "approved_task_count >= 0", name="approved_task_count_nonnegative"
        ),
    )

    benchmark_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    owner_id: Mapped[str] = mapped_column(
        sa.Text,
        sa.ForeignKey("users.user_id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    #: Organization it was made in, filled by `trg_custom_benchmarks_fill_organization`;
    #: NULL means its owner's own.
    organization_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("organizations.organization_id", ondelete="RESTRICT"),
        nullable=True,
    )
    name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    description: Mapped[str] = mapped_column(sa.Text, nullable=False, server_default="")
    visibility: Mapped[str] = mapped_column(
        sa.Text, nullable=False, server_default="private"
    )
    #: Set with `public` by an admin's publish and cleared by unpublish.
    published_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    published_by: Mapped[str | None] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="SET NULL")
    )
    #: Ordered controlled-registry keys; the first of each axis is its primary.
    domain_keys: Mapped[list[str]] = mapped_column(ARRAY(sa.Text), nullable=False)
    capability_keys: Mapped[list[str]] = mapped_column(ARRAY(sa.Text), nullable=False)
    environment_keys: Mapped[list[str]] = mapped_column(
        ARRAY(sa.Text), nullable=False, server_default="{}"
    )
    taxonomy_version: Mapped[str] = mapped_column(sa.Text, nullable=False)
    tags: Mapped[list[str]] = mapped_column(
        ARRAY(sa.Text), nullable=False, server_default="{}"
    )
    #: Replicated non-unapproved member count, excluding hidden generated drafts.
    approved_task_count: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default="0"
    )
    #: Whether a `repo_benchmarks` row currently links this benchmark to Prompts.
    has_prompts: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.false()
    )
    leaderboard_task_ids: Mapped[list[UUID] | None] = mapped_column(ARRAY(sa.Uuid))
    leaderboard_source_group_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    leaderboard_ignore_task_versions: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )
    #: Benchmark-level fork update setting (`manual` or `auto`); null inherits owner's.
    follow_origin: Mapped[str | None] = mapped_column(sa.Text)
    deletion_started_at: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True)
    )
    archived_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
    )
    created_at: Mapped[datetime] = created_at()


class CustomBenchmarkTask(Base):
    """One member, pinned to exact bytes like `canonical_dataset_tasks`."""

    __tablename__ = "custom_benchmark_tasks"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ("task_id", "task_digest"),
            ("tasks.task_id", "tasks.digest"),
            name="fk_custom_benchmark_task_exact",
            ondelete="RESTRICT",
        ),
        # Checked at each statement's end, so one UPDATE can permute the ordinals.
        sa.PrimaryKeyConstraint(
            "benchmark_id", "ordinal", deferrable=True, initially="IMMEDIATE"
        ),
        sa.UniqueConstraint("benchmark_id", "task_id"),
        sa.CheckConstraint("ordinal >= 0", name="ordinal_nonnegative"),
        sa.Index("ix_custom_benchmark_tasks_task_id", "task_id"),
        digest_check("task_digest"),
    )

    benchmark_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("custom_benchmarks.benchmark_id", ondelete="CASCADE"),
    )
    ordinal: Mapped[int] = mapped_column(sa.Integer)
    task_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    task_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)


class CustomBenchmarkShare(Base):
    """An explicit account grant to a benchmark and its members and evaluations."""

    __tablename__ = "custom_benchmark_shares"

    benchmark_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("custom_benchmarks.benchmark_id", ondelete="CASCADE"),
        primary_key=True,
    )
    user_id: Mapped[str] = mapped_column(
        sa.Text,
        sa.ForeignKey("users.user_id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    )
    can_edit: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )
    granted_by: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id"), nullable=False
    )
    created_at: Mapped[datetime] = created_at()


class CustomBenchmarkKey(Base):
    """The viewer keys that open a custom benchmark row through Zero."""

    __tablename__ = "custom_benchmark_keys"
    __table_args__ = (sa.Index("ix_custom_benchmark_keys_key", "key", "benchmark_id"),)

    benchmark_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("custom_benchmarks.benchmark_id", ondelete="CASCADE"),
        primary_key=True,
    )
    key: Mapped[str] = mapped_column(sa.Text, primary_key=True)


class CustomBenchmarkUnapprovedCount(Base):
    """Per-key counts of unapproved generated members added onto approved counts."""

    __tablename__ = "custom_benchmark_unapproved_counts"
    __table_args__ = (
        sa.CheckConstraint("task_count > 0", name="unapproved_count_positive"),
    )

    # No foreign key on custom_benchmarks: trigger writes avoid FOR KEY SHARE locks on
    # custom_benchmarks during task writes; a delete trigger prunes orphan rows.
    benchmark_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    key: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    task_count: Mapped[int] = mapped_column(sa.Integer, nullable=False)


class CustomBenchmarkBehindForks(Base):
    """Stored owner-only flag telling Zero whether a member fork can update."""

    __tablename__ = "custom_benchmark_behind_forks"

    # No foreign key on custom_benchmarks: trigger and worker writes avoid FOR KEY SHARE
    # locks on custom_benchmarks; an AFTER DELETE trigger prunes orphan rows.
    benchmark_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    owner_id: Mapped[str] = mapped_column(sa.Text, nullable=False)
    has_updates: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.false()
    )


class BehindForkAsk(Base):
    """Queued benchmark whose stored behind-forks flag needs recomputation."""

    __tablename__ = "behind_fork_asks"

    ask_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.Identity(always=True), primary_key=True
    )
    benchmark_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)


class CustomBenchmarkTaskMember(Base):
    """Denormalized custom benchmark member projection synced to Zero."""

    __tablename__ = "custom_benchmark_task_members"
    __table_args__ = (
        sa.CheckConstraint("signed_in_run_count >= 0", name="si_runs_nonneg"),
        sa.CheckConstraint(
            "signed_in_graded_trial_count >= 0", name="si_trials_nonneg"
        ),
        sa.CheckConstraint("public_run_count >= 0", name="pub_runs_nonneg"),
        sa.CheckConstraint("public_graded_trial_count >= 0", name="pub_trials_nonneg"),
        sa.Index("ix_custom_benchmark_task_members_task", "task_id"),
        sa.Index("ix_custom_benchmark_task_members_family", "org", "name"),
        sa.Index(
            "ix_custom_benchmark_task_members_pending_readiness",
            "org",
            "name",
            postgresql_where=sa.text("run_readiness IS NULL"),
        ),
    )

    # No foreign key on custom_benchmarks: trigger writes avoid FOR KEY SHARE locks on
    # custom_benchmarks during task writes; a delete trigger prunes removed rows.
    benchmark_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    ordinal: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    task_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    task_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    contributor_id: Mapped[str] = mapped_column(sa.Text, nullable=False)
    org: Mapped[str] = mapped_column(sa.Text, nullable=False)
    name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    title: Mapped[str] = mapped_column(sa.Text, nullable=False)
    domain: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    category: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    difficulty: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    tags: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    app_slugs: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    primary_domain_key: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    primary_capability_key: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    visibility: Mapped[str] = mapped_column(sa.Text, nullable=False)
    provenance: Mapped[str] = mapped_column(sa.Text, nullable=False)
    state: Mapped[str] = mapped_column(sa.Text, nullable=False)
    version: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    forked_from_digest: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False
    )
    # Its family's counts and its task's readiness, as on canonical member rows; NULL
    # readiness is pending until `canonical_task_counts` fills the row.
    signed_in_run_count: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, server_default=sa.text("0")
    )
    signed_in_graded_trial_count: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, server_default=sa.text("0")
    )
    public_run_count: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, server_default=sa.text("0")
    )
    public_graded_trial_count: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, server_default=sa.text("0")
    )
    run_readiness: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )
