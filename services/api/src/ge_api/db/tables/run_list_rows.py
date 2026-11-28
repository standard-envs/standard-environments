"""One stored row per listed run, its keys and parts, and the asks that keep them
current."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, pg_enum
from ge_core.ports.runner import RunStatus


class RunListRow(Base):
    """One listed run as all its viewers read it (`row`), and the facts its filters
    and sorts read with no join; what some read on top is in `run_list_parts`."""

    __tablename__ = "run_list_rows"
    __table_args__ = (
        sa.Index(
            "ix_run_list_rows_submitted",
            sa.desc("submitted_at"),
            sa.desc("job_id"),
        ),
        sa.Index("ix_run_list_rows_status_rank", "status_rank", "job_id"),
        sa.Index("ix_run_list_rows_reward", "has_reward", "best_reward", "job_id"),
        sa.Index("ix_run_list_rows_task_id", "task_id"),
        sa.Index(
            "ix_run_list_rows_active",
            sa.desc("submitted_at"),
            postgresql_where=sa.text("status IN ('pending', 'running')"),
        ),
        sa.Index(
            "ix_run_list_rows_search_text",
            "search_text",
            postgresql_using="gin",
            postgresql_ops={"search_text": "gin_trgm_ops"},
        ),
    )

    job_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("job_submissions.job_id", ondelete="CASCADE"),
        primary_key=True,
    )
    row: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    submitted_by: Mapped[str | None] = mapped_column(sa.Text)
    submitted_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False
    )
    status: Mapped[RunStatus] = mapped_column(
        pg_enum(RunStatus, "run_status"), nullable=False
    )
    #: The status's place in `run_status`, which is lifecycle order.
    status_rank: Mapped[int] = mapped_column(sa.SmallInteger, nullable=False)
    has_reward: Mapped[bool] = mapped_column(sa.Boolean, nullable=False)
    best_reward: Mapped[float | None] = mapped_column(sa.Float)
    task_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    grouped: Mapped[bool] = mapped_column(sa.Boolean, nullable=False)
    graded: Mapped[bool] = mapped_column(sa.Boolean, nullable=False)
    purged: Mapped[bool] = mapped_column(sa.Boolean, nullable=False)
    #: Counted trials, and those every reader of the run reads; unset until the pass
    #: writes the row, which a count read takes as not answered.
    counted_trials: Mapped[int | None] = mapped_column(sa.Integer)
    counted_trials_open: Mapped[int | None] = mapped_column(sa.Integer)
    #: Its share is answered per reader (`run_live_checks`), not by a key.
    live_check: Mapped[bool] = mapped_column(sa.Boolean, nullable=False)
    search_text: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: `search_text`'s fields one by one, so a match must fall inside one of them.
    search_fields: Mapped[list[str]] = mapped_column(sa.ARRAY(sa.Text), nullable=False)
    #: Moves only when the row does, so a pass that changes nothing writes nothing.
    digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: What the row was written for; worker start asks for a row of any other.
    shape: Mapped[str] = mapped_column(sa.Text, nullable=False)
    computed_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )


class RunListKey(Base):
    """One key a stored run carries: an audience, its submitter, a share, or a value of
    a filter a scalar column cannot hold (`dataset:`, `cb:`, `family:`, `agent:`)."""

    __tablename__ = "run_list_keys"
    __table_args__ = (sa.Index("ix_run_list_keys_key", "key", "job_id"),)

    job_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("run_list_rows.job_id", ondelete="CASCADE"),
        primary_key=True,
    )
    key: Mapped[str] = mapped_column(sa.Text, primary_key=True)


class RunListPart(Base):
    """What one key's holders read of a stored run on top of its `row`: a row per key,
    since a filtering reader shares rows, never columns (`run_list_rows.PARTS`)."""

    __tablename__ = "run_list_parts"
    __table_args__ = (
        sa.Index("ix_run_list_parts_key", "key", "job_id"),
        sa.Index(
            "ix_run_list_parts_preference_key",
            "key",
            postgresql_where=sa.text("has_preference IS TRUE"),
        ),
    )

    job_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("run_list_rows.job_id", ondelete="CASCADE"),
        primary_key=True,
    )
    part: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    key: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    #: The `RunRead` fields this key changes, laid over `row`.
    body: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    #: Only the preference is published; the body may hold restricted rewards.
    has_preference: Mapped[bool] = mapped_column(
        sa.Boolean, sa.Computed("body ? 'human_preference'", persisted=True)
    )
    preference: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        sa.Computed(
            "CASE WHEN body ? 'human_preference' THEN "
            "jsonb_set('{}'::jsonb, '{human_preference}', "
            "body -> 'human_preference') END",
            persisted=True,
        ),
    )


class RunListState(Base):
    """The one row naming the shape a finished build of the stored rows was for; a
    reader serves from the rows only while it equals the shape it was built for."""

    __tablename__ = "run_list_state"
    __table_args__ = (sa.CheckConstraint("id", name="one_row"),)

    id: Mapped[bool] = mapped_column(
        sa.Boolean, primary_key=True, server_default=sa.true()
    )
    shape: Mapped[str] = mapped_column(sa.Text, nullable=False)
    built_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )


class RunListAsk(Base):
    """One request to recalculate a run, made by triggers in the writing commit: at most
    one per run per commit, and no foreign key, so commits never wait on each other."""

    __tablename__ = "run_list_asks"
    __table_args__ = (sa.UniqueConstraint("job_id", "asked_in"),)

    ask_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.Identity(always=True), primary_key=True
    )
    job_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    asked_in: Mapped[int] = mapped_column(
        sa.BigInteger,
        nullable=False,
        server_default=sa.text("(pg_current_xact_id()::text::bigint)"),
    )


class RunListFloor(Base):
    """A pass that narrowed a run, kept per key of its old row: Zero serves the run to a
    holder of *key* only from a replica row computed at or after *floor_at*."""

    __tablename__ = "run_list_floors"
    __table_args__ = (sa.Index("ix_run_list_floors_key", "key"),)

    job_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    key: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    floor_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )


class RunListHold(Base):
    """A run and its exact old keys, held until the pass rewrites its row and access."""

    __tablename__ = "run_list_holds"
    __table_args__ = (sa.UniqueConstraint("job_id", "held_in"),)

    hold_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.Identity(always=True), primary_key=True
    )
    job_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    keys: Mapped[list[str]] = mapped_column(
        sa.ARRAY(sa.Text), nullable=False, server_default=sa.text("'{}'")
    )
    held_in: Mapped[int] = mapped_column(
        sa.BigInteger,
        nullable=False,
        server_default=sa.text("(pg_current_xact_id()::text::bigint)"),
    )


class ViewerKey(Base):
    """One key a signed-in account holds (`viewer_run_keys`), so Zero matches a run's
    keys to its reader in the replica and a revoke is a deleted row."""

    __tablename__ = "viewer_keys"
    __table_args__ = (sa.Index("ix_viewer_keys_key", "key"),)

    viewer: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    key: Mapped[str] = mapped_column(sa.Text, primary_key=True)
