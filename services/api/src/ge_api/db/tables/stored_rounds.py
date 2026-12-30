"""Rounds a rebuild stored for a covered reader: a custom benchmark's or a dataset's."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import UserDefinedType

from ge_api.db.base import Base, created_at


class Xid8(UserDefinedType[int]):
    """PostgreSQL 64-bit transaction id (`xid8`), matching `pg_current_xact_id()`."""

    cache_ok = True

    def get_col_spec(self, **kw: Any) -> str:
        """Render the native PostgreSQL `xid8` type name."""
        del kw
        return "xid8"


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
    #: Monotonic noncycling identity assigned on every insert, including legacy writers.
    generation: Mapped[int] = mapped_column(
        sa.BigInteger, sa.Identity(always=True, cycle=False), nullable=False
    )
    #: Private aligned freshness proof captured with this header; NULL means unknown.
    coverage_group_ids: Mapped[list[UUID] | None] = mapped_column(
        ARRAY(sa.Uuid), nullable=True, deferred=True
    )
    coverage_group_revisions: Mapped[list[int] | None] = mapped_column(
        ARRAY(sa.BigInteger), nullable=True, deferred=True
    )
    #: Sparse `{group_id: [trial_id, ...]}` qualifying outcomes outside the page.
    coverage_omissions: Mapped[dict[str, list[str]] | None] = mapped_column(
        JSONB, nullable=True, deferred=True
    )


class RunGroupRevision(Base):
    """Per-run-group monotonic freshness counter; absent means 0, never recycled."""

    __tablename__ = "run_group_revisions"

    # No FK: commit settle never locks parents, and deleted groups keep their revision.
    group_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    revision: Mapped[int] = mapped_column(
        sa.BigInteger, nullable=False, default=0, server_default=sa.text("0")
    )


class RunGroupRevisionPending(Base):
    """One run group queued in a transaction for pass-3 revision settle at commit."""

    __tablename__ = "run_group_revision_pending"

    txid: Mapped[int] = mapped_column(
        Xid8(),
        primary_key=True,
        server_default=sa.text("pg_current_xact_id()"),
    )
    group_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)


class RunGroupRevisionMarker(Base):
    """Per-transaction pass marker advancing revision settlement to ADR-0054 pass 3."""

    __tablename__ = "run_group_revision_markers"
    __table_args__ = (sa.CheckConstraint("stage IN (1, 2, 3)", name="stage_valid"),)

    txid: Mapped[int] = mapped_column(
        Xid8(),
        primary_key=True,
        server_default=sa.text("pg_current_xact_id()"),
    )
    stage: Mapped[int] = mapped_column(sa.SmallInteger, primary_key=True)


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


class PublicBenchmarkRounds(Base):
    """A complete signed-in answer and the private snapshot that authorized it."""

    __tablename__ = "public_benchmark_rounds"

    benchmark_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    key: Mapped[str] = mapped_column(sa.Text)
    page_version: Mapped[UUID] = mapped_column(
        sa.Uuid, server_default=sa.text("gen_random_uuid()")
    )
    answer: Mapped[dict[str, Any]] = mapped_column(JSONB)
    generation: Mapped[int] = mapped_column(sa.BigInteger)
    computed_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))
    request_seq: Mapped[int] = mapped_column(sa.BigInteger)


class AuthorizedBenchmarkRounds(Base):
    """One complete Run scores answer for a benchmark and audience key."""

    __tablename__ = "authorized_benchmark_rounds"
    __table_args__ = (
        sa.CheckConstraint(
            "(priority = 4) = (organization_id IS NOT NULL)", name="organization_grant"
        ),
    )

    benchmark_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    key: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    priority: Mapped[int] = mapped_column(sa.SmallInteger)
    page_version: Mapped[UUID] = mapped_column(
        sa.Uuid, server_default=sa.text("gen_random_uuid()")
    )
    answer: Mapped[dict[str, Any]] = mapped_column(JSONB)
    organization_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    generation: Mapped[int] = mapped_column(sa.BigInteger)
    computed_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))
    request_seq: Mapped[int] = mapped_column(sa.BigInteger)


class PublicBenchmarkRoundAsk(Base):
    """The outstanding request for a benchmark, replaced even on a second withdrawal."""

    __tablename__ = "public_benchmark_round_asks"

    benchmark_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    request_seq: Mapped[int] = mapped_column(sa.BigInteger, sa.Identity(cycle=False))


class PublicBenchmarkRoundWatch(Base):
    """An input whose change requires a new answer, including after a denial."""

    __tablename__ = "public_benchmark_round_watches"
    __table_args__ = (
        sa.Index(
            "ix_public_benchmark_round_source", "kind", "source_id", "benchmark_id"
        ),
    )

    benchmark_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    kind: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    source_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)


class PublicBenchmarkRoundPending(Base):
    """A source endpoint awaiting the transaction's pass-3 withdrawal."""

    __tablename__ = "public_benchmark_round_pending"

    txid: Mapped[int] = mapped_column(
        Xid8(), primary_key=True, server_default=sa.text("pg_current_xact_id()")
    )
    kind: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    source_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)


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
    #: Whether the last build wrote each row's `public_row`; false on a header built
    #: before rows carried one, which the owed start pass rebuilds.
    public_rows: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.false()
    )
    #: The workflow modes its public tasks declare, which a page with no such round yet
    #: cannot show; null on a header built before the column, until the start pass.
    task_modes: Mapped[list[str] | None] = mapped_column(ARRAY(sa.Text))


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
        # Zero's replica identity: an update or delete replicates by this key alone.
        sa.Index("uq_stored_dataset_round_rows_row_id", "row_id", unique=True),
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
    #: A random key Zero publishes in place of the digest key; an upsert keeps it.
    row_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        nullable=False,
        default=uuid4,
        server_default=sa.text("gen_random_uuid()"),
    )
    #: The row as REST serializes it, less what REST resolves when read; a newly
    #: logged effort level serializes it again.
    public_row: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    #: The registered id of a complete round, set by the build and by its registration.
    round_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    #: Whether the round lacks a task public at its build; ADR-0053 keeps each such task
    #: public while the header is published, so REST pages these incomplete rows alone.
    has_public_gap: Mapped[bool] = mapped_column(
        sa.Boolean,
        sa.Computed("missing_ordinals IS NOT NULL", persisted=True),
        nullable=False,
    )
    #: Its place among rows REST's visible order keys leave tied.
    tie_rank: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
