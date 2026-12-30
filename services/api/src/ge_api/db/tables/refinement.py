"""What the app admitted for the refinement service (ADR-0092): the repository each
round works on, the jobs that may ask for its GitHub token, and whose key each uses."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at


class RefinementRound(Base):
    """One round or eval, and the repository, folder and commit its first job found;
    every later job works on the same ones, whatever the workflow links to since."""

    __tablename__ = "refinement_rounds"
    __table_args__ = (
        sa.CheckConstraint("commit_sha ~ '^[0-9a-f]{40}$'", name="commit_shape"),
        sa.Index("ix_refinement_rounds_workflow_id", "workflow_id"),
        sa.Index("ix_refinement_rounds_user_id", "user_id"),
        sa.Index("ix_refinement_rounds_source_id", "source_id"),
    )

    #: The service's own id for the round or eval.
    round_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    #: Null once the workflow is deleted; a running job can still finish.
    workflow_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("trace_folders.folder_id", ondelete="SET NULL")
    )
    user_id: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="CASCADE"), nullable=False
    )
    #: Null once its owner disconnects the repository, which ends its tokens.
    source_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("repo_sources.source_id", ondelete="SET NULL")
    )
    github_repo_id: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    full_name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: The folder inside the repository; empty for all of it.
    folder: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: The lane whose settings its jobs run with; empty for one without a lane.
    lane: Mapped[str] = mapped_column(sa.Text, nullable=False, server_default="")
    #: The default branch's newest commit when the round's first job was admitted.
    commit_sha: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: The first planning job. A null list means omitted, distinct from an empty list.
    linear_job_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    linear_targets: Mapped[list[str] | None] = mapped_column(sa.ARRAY(sa.Text))
    #: For comparison only. Replacing or deleting the key leaves this pair intact.
    linear_credential_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    linear_secret_ref: Mapped[str | None] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = created_at()


class RefinementJob(Base):
    """One job the app admitted; it gets a GitHub token until `ended_at` is set."""

    __tablename__ = "refinement_jobs"
    __table_args__ = (
        sa.CheckConstraint("key_sha256 ~ '^[0-9a-f]{64}$'", name="key_sha256_shape"),
        sa.Index("ix_refinement_jobs_round_id", "round_id"),
        sa.Index("ix_refinement_jobs_organization_id", "organization_id"),
        sa.Index("ix_refinement_jobs_trace_run_id", "trace_run_id"),
        # The worker's check reads these every few minutes, among all jobs ever run.
        sa.Index(
            "ix_refinement_jobs_unbooked",
            "job_id",
            postgresql_where=sa.text("booked_at IS NULL"),
        ),
    )

    #: The service's own id for the job; admitting it again changes nothing.
    job_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    round_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("refinement_rounds.round_id", ondelete="CASCADE"),
        nullable=False,
    )
    #: The organization the launch check named for this job.
    organization_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("organizations.organization_id", ondelete="RESTRICT")
    )
    machine_type: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: The Google Batch job's own id, which its usage line and Google's bill name too.
    batch_job: Mapped[str] = mapped_column(sa.Text, nullable=False, unique=True)
    #: Where the machine runs and what else of it is priced.
    region: Mapped[str] = mapped_column(sa.Text, nullable=False)
    disk_gib: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    external_ip: Mapped[bool] = mapped_column(sa.Boolean, nullable=False)
    #: Whether the service said this job may push; no other job gets a write token.
    may_write: Mapped[bool] = mapped_column(sa.Boolean, nullable=False)
    #: The SHA-256 of the key the service gave this job alone, never the key.
    key_sha256: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: The ended run the job may read; null when it reads none, and once that run is
    #: deleted, with its workflow or with the one it was kept from.
    trace_run_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("trace_runs.run_id", ondelete="SET NULL")
    )
    admitted_at: Mapped[datetime] = created_at()
    ended_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    #: When the job's usage line was closed; a job can end long before that.
    booked_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))


class RefinementJobRole(Base):
    """What one role of a job runs, chosen when the job is admitted; a saved API key has
    a `plugin_run_gateway_routes` row too, by the job's id and `refinement/<role>`."""

    __tablename__ = "refinement_job_roles"
    __table_args__ = (
        sa.Index("ix_refinement_job_roles_credential_id", "credential_id"),
    )

    job_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("refinement_jobs.job_id", ondelete="CASCADE"),
        primary_key=True,
    )
    role: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    cli: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: The model as the service asked for it, and the name the CLI calls it by.
    model: Mapped[str] = mapped_column(sa.Text, nullable=False)
    cli_model: Mapped[str] = mapped_column(sa.Text, nullable=False)
    credential_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("user_credentials.credential_id", ondelete="CASCADE"),
        nullable=False,
    )
    #: The saved sign-in this role was last handed, while a renewal of it may come back;
    #: null for an API key, for a sign-in the app cannot renew, and once one came back.
    secret_ref: Mapped[str | None] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = created_at()


class RefinementCredentialChoice(Base):
    """An owner's role and CLI choice for an eval, lane or workflow. An eval row with
    empty role and CLI reserves its choices even when every role uses defaults."""

    __tablename__ = "refinement_credential_choices"
    __table_args__ = (
        sa.CheckConstraint("eval_id IS NULL OR lane = ''", name="one_scope"),
        sa.Index(
            "one_refinement_choice_per_scope",
            "workflow_id",
            "role",
            "cli",
            "lane",
            "eval_id",
            unique=True,
            postgresql_nulls_not_distinct=True,
        ),
        sa.Index("ix_refinement_credential_choices_credential_id", "credential_id"),
    )

    choice_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    workflow_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("trace_folders.folder_id", ondelete="CASCADE"),
        nullable=False,
    )
    #: The lane it is for; empty for the whole workflow, and for one eval.
    lane: Mapped[str] = mapped_column(sa.Text, nullable=False, server_default="")
    #: The eval it is for, which is its `round_id`; that round is stored after this row.
    eval_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    role: Mapped[str] = mapped_column(sa.Text, nullable=False)
    cli: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: Null once the credential's row is deleted. The choice stays, so that the next job
    #: is refused instead of running on another credential.
    credential_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("user_credentials.credential_id", ondelete="SET NULL")
    )
    chosen_at: Mapped[datetime] = created_at()
