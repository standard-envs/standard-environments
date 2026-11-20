"""A finished trial's trajectories, logs and grading output as rows. The files stay the
source: a record is a copy that `services.trial_records` can rebuild from them."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base


class TrialRecord(Base):
    """One copy of a trial's files. Readers use only the complete one, and a new copy
    replaces it in a single transaction, so nobody sees half of either."""

    __tablename__ = "trial_records"
    __table_args__ = (
        sa.Index(
            "uq_trial_records_complete",
            "trial_id",
            unique=True,
            postgresql_where=sa.text("complete"),
        ),
        sa.Index("ix_trial_records_trial_id", "trial_id"),
        # Readers pick a copy by `complete` alone, so a refused one is never complete.
        sa.CheckConstraint("NOT (complete AND refused)", name="refused_not_complete"),
    )

    record_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid4)
    trial_id: Mapped[UUID] = mapped_column(
        sa.Uuid, sa.ForeignKey("trials.trial_id", ondelete="CASCADE"), nullable=False
    )
    source_revision: Mapped[str] = mapped_column(sa.Text, nullable=False)
    extractor_version: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    #: Rows are scrubbed once, so a copy under older rules is not a current one.
    scrub_version: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    complete: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )
    #: A copy the run's stored rows refused: never read, not retried at its revision.
    refused: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )


class TrialRecordFile(Base):
    """One recorded file: what it is, and the identity of the exact bytes a reader of
    the file is served, so a citation reads the same from rows or from storage."""

    __tablename__ = "trial_record_files"
    __table_args__ = (
        sa.CheckConstraint(
            "kind IN ('trajectory', 'log', 'grading')", name="kind_known"
        ),
    )

    record_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("trial_records.record_id", ondelete="CASCADE"),
        primary_key=True,
    )
    path: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    kind: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: The step the file belongs to; None for a single-phase trial or the job itself.
    phase: Mapped[str | None] = mapped_column(sa.Text)
    media_type: Mapped[str] = mapped_column(sa.Text, nullable=False)
    size_bytes: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: A trajectory's steps, and its members beside them; None for other files.
    step_count: Mapped[int | None] = mapped_column(sa.Integer)
    details: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))


class TrialStep(Base):
    """One ATIF step: the outline's columns to query, and the whole step in `body`."""

    __tablename__ = "trial_steps"

    record_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("trial_records.record_id", ondelete="CASCADE"),
        primary_key=True,
    )
    path: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    position: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    step_id: Mapped[int | None] = mapped_column(sa.BigInteger)
    source: Mapped[str | None] = mapped_column(sa.Text)
    tool_names: Mapped[list[str]] = mapped_column(ARRAY(sa.Text), nullable=False)
    prompt_tokens: Mapped[int | None] = mapped_column(sa.BigInteger)
    completion_tokens: Mapped[int | None] = mapped_column(sa.BigInteger)
    cached_tokens: Mapped[int | None] = mapped_column(sa.BigInteger)
    size_chars: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    tool_errors: Mapped[int | None] = mapped_column(sa.Integer)
    body: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)


class TrialRecordText(Base):
    """One chunk of a log or grading file; `position` orders a file's chunks."""

    __tablename__ = "trial_record_text"

    record_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("trial_records.record_id", ondelete="CASCADE"),
        primary_key=True,
    )
    path: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    position: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    text: Mapped[str] = mapped_column(sa.Text, nullable=False)
