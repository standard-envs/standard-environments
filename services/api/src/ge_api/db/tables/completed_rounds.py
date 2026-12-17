"""Stored identities for complete community benchmark rounds."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at, digest_check


class CompletedRound(Base):
    """One leaderboard round position, given an id the first time it is complete.

    The id never changes; recomputation that changes the member trials bumps
    `revision`, and a round that loses coverage keeps its row with `incomplete_since`.
    """

    __tablename__ = "completed_rounds"
    __table_args__ = (
        sa.UniqueConstraint(
            "dataset_id",
            "config_digest",
            "round_pool",
            "round_number",
            name="uq_completed_round_position",
        ),
        sa.CheckConstraint("round_number >= 1", name="round_number_positive"),
        sa.CheckConstraint("revision >= 1", name="revision_positive"),
        sa.CheckConstraint(
            "cardinality(member_trial_ids) > 0", name="members_nonempty"
        ),
        digest_check("membership_digest"),
    )

    round_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid4)
    dataset_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("canonical_dataset_publications.dataset_id", ondelete="CASCADE"),
        nullable=False,
    )
    config_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    round_pool: Mapped[str] = mapped_column(sa.Text, nullable=False)
    round_number: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    member_trial_ids: Mapped[list[UUID]] = mapped_column(ARRAY(sa.Uuid), nullable=False)
    membership_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    revision: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=1)
    completed_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False
    )
    incomplete_since: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True)
    )
    #: Latest ready, non-owner-only analysis id for this round, kept by DB triggers.
    latest_analysis_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    registered_at: Mapped[datetime] = created_at()
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
    )


class RoundRegistryMark(Base):
    """A dataset marked for the registry's next sweep; insert-only, so drains never wait
    on a row, and no foreign key, so a deleted dataset's marks just drop."""

    __tablename__ = "round_registry_marks"

    mark_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.Identity(always=True), primary_key=True
    )
    dataset_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    marked_at: Mapped[datetime] = created_at()
