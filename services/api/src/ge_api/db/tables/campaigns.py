"""Community campaigns: one locked setup on a public benchmark, and the tasks people
have claimed for it; a claimed task's row is both the claim and its live board cell."""

from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import UserDefinedType

from ge_api.db.base import Base, created_at, digest_check


class _Xid8(UserDefinedType[int]):
    """PostgreSQL 64-bit transaction id (`xid8`), matching `pg_current_xact_id()`."""

    cache_ok = True

    def get_col_spec(self, **kw: Any) -> str:
        """Render the native PostgreSQL `xid8` type name."""
        del kw
        return "xid8"


class Campaign(Base):
    """One locked setup on a dataset or a published custom benchmark; each join is an
    ordinary run group pointing here, with counts kept so a card needs no tiles."""

    __tablename__ = "campaigns"
    __table_args__ = (
        sa.CheckConstraint(
            "status IN ('starting', 'filling', 'open', 'complete', 'ended')",
            name="status",
        ),
        sa.CheckConstraint("task_total > 0", name="task_total_positive"),
        sa.CheckConstraint(
            "(dataset_id IS NULL) <> (custom_benchmark_id IS NULL)",
            name="one_task_source",
        ),
        digest_check("config_digest"),
        sa.Index(
            "uq_campaigns_open_setup",
            "dataset_id",
            "harness",
            "harness_version",
            "provider",
            "model",
            unique=True,
            postgresql_where=sa.text("status IN ('starting', 'filling', 'open')"),
        ),
        sa.Index(
            "uq_campaigns_open_custom_setup",
            "custom_benchmark_id",
            "harness",
            "harness_version",
            "provider",
            "model",
            unique=True,
            postgresql_where=sa.text("status IN ('starting', 'filling', 'open')"),
        ),
    )

    campaign_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    #: Exactly one task source: a canonical publication or a published custom benchmark.
    dataset_id: Mapped[UUID | None] = mapped_column(
        sa.ForeignKey("canonical_dataset_publications.dataset_id", ondelete="CASCADE"),
        index=True,
    )
    custom_benchmark_id: Mapped[UUID | None] = mapped_column(
        sa.ForeignKey("custom_benchmarks.benchmark_id", ondelete="CASCADE"),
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
    #: The starter's may-end answer as it stands now, maintained by the writers that
    #: change it (status, joins and claims); admins end from their verified role.
    starter_may_end: Mapped[bool | None] = mapped_column(sa.Boolean)
    publish_error: Mapped[str | None] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = created_at()
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
    )
    #: When its pledges began running: at the last pledge, or a Run immediately start.
    fired_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    published_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))


class CampaignComparison(Base):
    """One shared comparison and the newest build its campaign has requested."""

    __tablename__ = "campaign_comparisons"

    campaign_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("campaigns.campaign_id", ondelete="CASCADE"), primary_key=True
    )
    payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    computed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    generation: Mapped[int] = mapped_column(sa.BigInteger, server_default="1")
    pending: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.true())


class CampaignViewer(Base):
    """One participant's board facts on one campaign: the ref that marks their tasks,
    the run groups they can give back through, and whether they started it."""

    __tablename__ = "campaign_viewers"
    __table_args__ = (sa.Index("ix_campaign_viewers_user", "user_id"),)

    # No foreign keys: parent KEY SHARE checks behind viewer advisory locks invert
    # deleter order; pass-4 triggers prune rows on source and parent deletes.
    campaign_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    user_id: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    #: The same hash REST's `_read` returns; it tells contributors apart on this board.
    contributor_ref: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: This viewer's run groups on the campaign; REST promises no order, so none is
    #: promised here.
    group_ids: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")
    )
    #: Whether this viewer started the campaign; a participant is not one.
    is_starter: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )


class CampaignViewerPending(Base):
    """One `(campaign_id, user_id)` pair queued in a transaction for pass-4 viewer
    settlement; drained before commit so none remains once the transaction ends."""

    __tablename__ = "campaign_viewer_pending"

    txid: Mapped[int] = mapped_column(
        _Xid8(),
        primary_key=True,
        autoincrement=False,
        server_default=sa.text("pg_current_xact_id()"),
    )
    campaign_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    user_id: Mapped[str] = mapped_column(sa.Text, primary_key=True)


class CampaignViewerMarker(Base):
    """Transactional ADR-0054 pass-4 stepper for `campaign_viewers`; hops stages 1..3
    before draining `campaign_viewer_pending` at stage 4."""

    __tablename__ = "campaign_viewer_markers"
    __table_args__ = (sa.CheckConstraint("stage IN (1, 2, 3, 4)", name="stage_valid"),)

    txid: Mapped[int] = mapped_column(
        _Xid8(),
        primary_key=True,
        autoincrement=False,
        server_default=sa.text("pg_current_xact_id()"),
    )
    stage: Mapped[int] = mapped_column(
        sa.SmallInteger, primary_key=True, autoincrement=False
    )


class CampaignTask(Base):
    """A task's claim and live cell in one row; an open task has state `open`, or no row
    on a dataset. Keys to a run are nullable so a purge can pass."""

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
    reward: Mapped[float | None] = mapped_column(sa.Float)
    return_count: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, server_default="0"
    )
    #: A fixed label, never error text: why an open task came back, or on a finished
    #: one that its score is not on the leaderboard yet.
    last_failure: Mapped[str | None] = mapped_column(sa.Text)
    claimed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
    )


class CampaignKey(Base):
    """One key a campaign carries while `campaign_readable` serves it; an account reads
    its board from the replica when its stored permission list holds one."""

    __tablename__ = "campaign_keys"

    # No foreign key: its check locks the campaign's row `FOR KEY SHARE` behind a
    # rewrite's advisory lock, where no row lock is asked; a delete trigger drops keys.
    campaign_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    key: Mapped[str] = mapped_column(sa.Text, primary_key=True)


class CampaignKeyPending(Base):
    """One id a transaction queued for the key rewrite at its commit, which deletes the
    row: none is stored once a transaction ends."""

    __tablename__ = "campaign_key_pending"

    txid: Mapped[int] = mapped_column(
        sa.BigInteger, primary_key=True, autoincrement=False
    )
    #: False for a campaign; true for a task, dataset or benchmark its rule reads.
    source: Mapped[bool] = mapped_column(sa.Boolean, primary_key=True)
    id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)


class CampaignFollowAsk(Base):
    """A campaign follow or publication owed after its writer commits.
    No foreign key, so a failing follow waits on no other row."""

    __tablename__ = "campaign_follow_asks"

    ask_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.Identity(always=True), primary_key=True
    )
    job_ids: Mapped[list[UUID]] = mapped_column(ARRAY(sa.Uuid), nullable=False)
    #: Campaigns to recount or publish, even when no tile moves again.
    campaign_ids: Mapped[list[UUID]] = mapped_column(ARRAY(sa.Uuid), nullable=False)
    #: The task families the follow was given, as parallel org and name arrays.
    family_orgs: Mapped[list[str]] = mapped_column(
        ARRAY(sa.Text), nullable=False, server_default="{}"
    )
    family_names: Mapped[list[str]] = mapped_column(
        ARRAY(sa.Text), nullable=False, server_default="{}"
    )
    comparison_configs: Mapped[list[str]] = mapped_column(
        ARRAY(sa.Text), nullable=False, server_default="{}"
    )
