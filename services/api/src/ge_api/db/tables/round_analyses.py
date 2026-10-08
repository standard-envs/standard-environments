"""Published analyses of completed benchmark rounds."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at, digest_check


class RoundAnalysis(Base):
    """One report a plugin wrote about a round, stored as a layer manifest in CAS.

    A round keeps every analysis; `round_revision` says which membership it read.
    """

    __tablename__ = "round_analyses"
    __table_args__ = (
        sa.CheckConstraint("round_revision > 0", name="round_revision_positive"),
        sa.CheckConstraint("file_count > 0", name="file_count_positive"),
        sa.CheckConstraint("unpacked_bytes >= 0", name="unpacked_bytes_nonnegative"),
        sa.CheckConstraint(
            "char_length(producer) BETWEEN 1 AND 200", name="producer_length"
        ),
        sa.CheckConstraint(
            "model IS NULL OR char_length(model) BETWEEN 1 AND 200",
            name="model_length",
        ),
        # Not `digest_check`: that marks a CAS root, and this digest names no object.
        sa.CheckConstraint(
            "membership_digest ~ '^sha256:[a-f0-9]{64}$'",
            name="membership_digest_shape",
        ),
        digest_check("manifest_digest"),
        sa.Index("ix_round_analyses_round_created", "round_id", "created_at"),
    )

    analysis_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid4)
    round_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("completed_rounds.round_id", ondelete="CASCADE"),
        nullable=False,
    )
    round_revision: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    #: The round's membership digest when the analysis read its current revision;
    #: NULL for an earlier revision, whose digest the round no longer holds.
    membership_digest: Mapped[str | None] = mapped_column(sa.Text)
    manifest_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    file_count: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    unpacked_bytes: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    producer: Mapped[str] = mapped_column(sa.Text, nullable=False)
    model: Mapped[str | None] = mapped_column(sa.Text)
    submitted_by: Mapped[str | None] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="SET NULL"), index=True
    )
    created_at: Mapped[datetime] = created_at()
