"""Leaderboard totals kept current by the score drain, one row per owner, pool,
configuration and task (STA-125)."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at


class LeaderboardTaskTotals(Base):
    """One configuration's kept attempts on one task family in one owner's pool, in
    round order, as the owner's scope counts them; Zero does not publish it."""

    __tablename__ = "leaderboard_task_totals"

    #: A `BOARD_OWNERS` kind: "benchmark" (owner scope) or "dataset" (community pool).
    owner_kind: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    owner_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    round_pool: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    config_digest: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    #: The task family as `org/name`.
    task_key: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    attempts: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    successes: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    rewards: Mapped[list[float]] = mapped_column(ARRAY(sa.Float), nullable=False)
    trial_ids: Mapped[list[UUID]] = mapped_column(ARRAY(sa.Uuid), nullable=False)
    root_trial_ids: Mapped[list[UUID]] = mapped_column(ARRAY(sa.Uuid), nullable=False)
    #: Each kept attempt's judge document, in round order.
    judges: Mapped[list[Any]] = mapped_column(JSONB, nullable=False)
    updated_at: Mapped[datetime] = created_at()
