"""Authenticated comments pinned to retained output bytes."""

from datetime import datetime
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at


class TrialArtifactComment(Base):
    """One general or per-change comment on an immutable trial artifact."""

    __tablename__ = "trial_artifact_comments"
    __table_args__ = (
        sa.Index(
            "ix_trial_artifact_comments_trial_digest_created",
            "trial_id",
            "artifact_sha256",
            "created_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid4)
    trial_id: Mapped[UUID] = mapped_column(
        sa.Uuid, sa.ForeignKey("trials.trial_id", ondelete="CASCADE"), nullable=False
    )
    artifact_name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    archive_name: Mapped[str | None] = mapped_column(sa.Text)
    artifact_sha256: Mapped[str] = mapped_column(sa.Text, nullable=False)
    change_id: Mapped[str | None] = mapped_column(sa.Text)
    user_id: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id"), nullable=False
    )
    body: Mapped[str] = mapped_column(sa.Text, nullable=False)
    created_at: Mapped[datetime] = created_at()
