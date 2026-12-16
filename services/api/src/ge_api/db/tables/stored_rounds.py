"""Rounds a rebuild stored for a covered reader: a custom benchmark's or a dataset's."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at


class StoredBenchmarkRounds(Base):
    """The rounds one rebuild stored for a benchmark, built in the owner's principal.
    A read with no row is still served live."""

    __tablename__ = "stored_benchmark_rounds"

    benchmark_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("custom_benchmarks.benchmark_id", ondelete="CASCADE"),
        primary_key=True,
    )
    computed_at: Mapped[datetime] = created_at()
    unattributed_failures: Mapped[list[Any]] = mapped_column(JSONB, nullable=False)
    trial_ids: Mapped[list[UUID]] = mapped_column(ARRAY(sa.Uuid), nullable=False)
    run_group_ids: Mapped[list[UUID]] = mapped_column(ARRAY(sa.Uuid), nullable=False)
    named_run_group_ids: Mapped[list[UUID]] = mapped_column(
        ARRAY(sa.Uuid), nullable=False
    )
    task_ids: Mapped[list[UUID]] = mapped_column(ARRAY(sa.Uuid), nullable=False)
    page_trial_ids: Mapped[list[UUID]] = mapped_column(ARRAY(sa.Uuid), nullable=False)


class StoredBenchmarkRoundRow(Base):
    """One stored round: its page payload and the columns the page orders by."""

    __tablename__ = "stored_benchmark_round_rows"

    benchmark_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("stored_benchmark_rounds.benchmark_id", ondelete="CASCADE"),
        primary_key=True,
    )
    config_digest: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    round_pool: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    round_number: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    group_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    complete: Mapped[bool] = mapped_column(sa.Boolean, nullable=False)
    score: Mapped[float] = mapped_column(sa.Float, nullable=False)
    completed_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False
    )
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)


class StoredDatasetRounds(Base):
    """The header of a dataset's stored leaderboard rows: the member tasks and trials
    they depend on, and the board id its marks and board parts are keyed by."""

    __tablename__ = "stored_dataset_rounds"

    dataset_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("canonical_dataset_publications.dataset_id", ondelete="CASCADE"),
        primary_key=True,
    )
    board_id: Mapped[UUID] = mapped_column(
        sa.Uuid, unique=True, default=uuid4, server_default=sa.text("gen_random_uuid()")
    )
    computed_at: Mapped[datetime] = created_at()
    #: Null until a build has written the rows and set it.
    stored_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    task_count: Mapped[int | None] = mapped_column(sa.Integer)
    task_ids: Mapped[list[UUID]] = mapped_column(ARRAY(sa.Uuid), nullable=False)
    trial_ids: Mapped[list[UUID]] = mapped_column(ARRAY(sa.Uuid), nullable=False)
    published: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.false()
    )
    complete_round_count: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    scores_updating: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.false()
    )
    scores_stale: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.false()
    )
    gap_task_ids: Mapped[list[UUID]] = mapped_column(
        ARRAY(sa.Uuid),
        nullable=False,
        default=list,
        server_default=sa.text("'{}'::uuid[]"),
    )
    withdrawal_seq: Mapped[int] = mapped_column(
        sa.BigInteger, nullable=False, default=0, server_default=sa.text("0")
    )


class StoredDatasetRoundRow(Base):
    """One stored round of a dataset: the columns its page orders by and its payload."""

    __tablename__ = "stored_dataset_round_rows"
    __table_args__ = (
        sa.Index(
            "ix_stored_dataset_round_rows_ranked",
            "dataset_id",
            sa.text("score DESC"),
            sa.text("completed_at DESC"),
            "config_digest",
            "round_pool",
            "round_number",
            postgresql_where=sa.text("complete"),
        ),
        sa.Index(
            "ix_stored_dataset_round_rows_nearest",
            "dataset_id",
            sa.text("covered_tasks DESC"),
            "round_number",
            sa.text("completed_at DESC"),
            "config_digest",
            "round_pool",
            postgresql_where=sa.text("NOT complete"),
        ),
    )

    dataset_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("stored_dataset_rounds.dataset_id", ondelete="CASCADE"),
        primary_key=True,
    )
    config_digest: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    round_pool: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    round_number: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    complete: Mapped[bool] = mapped_column(sa.Boolean, nullable=False)
    score: Mapped[float] = mapped_column(sa.Float, nullable=False)
    completed_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False
    )
    covered_tasks: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    #: The ordinals of the tasks the round lacks; null on a complete round.
    missing_ordinals: Mapped[list[int] | None] = mapped_column(ARRAY(sa.Integer))
