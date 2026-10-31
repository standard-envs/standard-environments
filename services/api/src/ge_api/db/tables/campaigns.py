"""Community campaigns: one locked setup on a public benchmark, and the tasks people
have claimed for it; a claimed task's row is both the claim and its live board cell."""

from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at, digest_check
from ge_core.human_review import MachineResultRole


class Campaign(Base):
    """One locked setup on one benchmark; each join is an ordinary run group pointing
    here, and the counts are recounted rows, kept so a list card needs no task rows."""

    __tablename__ = "campaigns"
    __table_args__ = (
        sa.CheckConstraint(
            "status IN ('starting', 'open', 'complete', 'ended')", name="status"
        ),
        sa.CheckConstraint("task_total > 0", name="task_total_positive"),
        digest_check("config_digest"),
        sa.Index(
            "uq_campaigns_open_setup",
            "dataset_id",
            "harness",
            "harness_version",
            "provider",
            "model",
            unique=True,
            postgresql_where=sa.text("status IN ('starting', 'open')"),
        ),
    )

    campaign_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    dataset_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("canonical_dataset_publications.dataset_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    started_by: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="RESTRICT"), nullable=False
    )
    status: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: The named fields a join must match, read from the launched jobs' snapshot.
    setup: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    harness: Mapped[str] = mapped_column(sa.Text, nullable=False)
    harness_version: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: The model's route-neutral identity, the same for an API key and a sign-in.
    provider: Mapped[str] = mapped_column(sa.Text, nullable=False)
    model: Mapped[str] = mapped_column(sa.Text, nullable=False)
    reasoning_effort: Mapped[str | None] = mapped_column(sa.Text)
    task_total: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    finished_count: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, server_default="0"
    )
    running_count: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, server_default="0"
    )
    claimed_count: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, server_default="0"
    )
    contributor_count: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, server_default="0"
    )
    score_so_far: Mapped[float | None] = mapped_column(sa.Float)
    #: From the first scored trial; publishing checks every other one matches it.
    config_digest: Mapped[str | None] = mapped_column(sa.Text)
    publish_error: Mapped[str | None] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = created_at()
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
    )
    completed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    published_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))


class CampaignTask(Base):
    """A task someone has claimed: the claim and the live cell in one row. An open task
    has no row, or state `open`; keys to a run are nullable so a purge can pass."""

    __tablename__ = "campaign_tasks"
    __table_args__ = (
        sa.CheckConstraint(
            "state IN ('claimed', 'running', 'finished', 'open')", name="state"
        ),
        sa.CheckConstraint(
            "(state = 'open') = (contributor_user_id IS NULL)",
            name="open_has_no_contributor",
        ),
        sa.CheckConstraint(
            "state <> 'finished' OR reward IS NOT NULL", name="finished_has_reward"
        ),
        sa.CheckConstraint(
            "machine_result_role IN ('task_score', 'execution_integrity')",
            name="machine_result_role",
        ),
        sa.CheckConstraint("ordinal >= 0", name="ordinal_nonnegative"),
        sa.CheckConstraint("return_count >= 0", name="return_count_nonnegative"),
        sa.UniqueConstraint("campaign_id", "ordinal"),
        sa.Index("ix_campaign_tasks_campaign_join", "campaign_id", "join_key"),
        sa.Index(
            "ix_campaign_tasks_unbound",
            "claimed_at",
            postgresql_where=sa.text("group_id IS NULL AND state <> 'open'"),
        ),
    )

    campaign_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("campaigns.campaign_id", ondelete="CASCADE"), primary_key=True
    )
    task_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    ordinal: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    task_name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    state: Mapped[str] = mapped_column(sa.Text, nullable=False)
    contributor_user_id: Mapped[str | None] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="RESTRICT")
    )
    #: Tells contributors apart on one board and cannot link them across campaigns.
    contributor_ref: Mapped[str | None] = mapped_column(sa.Text)
    contributor_label: Mapped[str | None] = mapped_column(sa.Text)
    group_id: Mapped[UUID | None] = mapped_column(
        sa.ForeignKey("run_groups.group_id", ondelete="SET NULL"), index=True
    )
    join_key: Mapped[str | None] = mapped_column(sa.Text)
    job_id: Mapped[UUID | None] = mapped_column(
        sa.ForeignKey("job_submissions.job_id", ondelete="SET NULL"), index=True
    )
    trial_id: Mapped[UUID | None] = mapped_column(
        sa.ForeignKey("trials.trial_id", ondelete="SET NULL"), index=True
    )
    #: Raw attempt mean retained as completion evidence, independent of quality role.
    reward: Mapped[float | None] = mapped_column(sa.Float)
    machine_result_role: Mapped[MachineResultRole] = mapped_column(
        sa.Text, nullable=False, server_default="task_score", default="task_score"
    )
    return_count: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, server_default="0"
    )
    #: A fixed label for why the task came back, never error text.
    last_failure: Mapped[str | None] = mapped_column(sa.Text)
    claimed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
    )
