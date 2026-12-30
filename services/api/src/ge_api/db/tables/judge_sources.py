"""Stored judge sources for each viewer, with model lists shared by deployment."""

from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, Timestamp


class JudgeSharedModels(Base):
    """One deployment-wide default model list for a judge source."""

    __tablename__ = "judge_shared_models"

    provider_id: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    models: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)


class JudgeSource(Base):
    """One default or selected-credential judge source for its viewer."""

    __tablename__ = "judge_sources"

    user_id: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="CASCADE"), primary_key=True
    )
    #: Empty for the default source, otherwise the viewer's selected credential UUID.
    credential_key: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    source_id: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    position: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    shared_provider_id: Mapped[str | None] = mapped_column(
        sa.Text, sa.ForeignKey("judge_shared_models.provider_id")
    )
    source: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(Timestamp, nullable=False)
