"""Leaderboard totals kept current by the score drain, one row per owner, pool,
configuration and task (STA-125), with each eligible attempt a fold reads (STA-136)."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at


class LeaderboardTaskTotals(Base):
    """One configuration's eligible attempts on one task family in one owner's pool, in
    sample order, and its kept attempts and successes; Zero does not publish it."""

    __tablename__ = "leaderboard_task_totals"

    #: A `BOARD_OWNERS` kind: "benchmark" (owner scope) or "dataset" (community pool).
    owner_kind: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    owner_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    #: A dataset creator's own pool (`creator_scope`), or "" for the owner's scope.
    creator: Mapped[str] = mapped_column(sa.Text, primary_key=True, server_default="")
    round_pool: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    config_digest: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    #: The task family as `org/name`.
    task_key: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    #: The configuration's round document, the same for every trial of its digest.
    config: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    #: Kept attempts (one per run root) and the solved ones among them.
    attempts: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    successes: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    # Each array below holds one entry per eligible attempt, in sample order.
    rewards: Mapped[list[float]] = mapped_column(ARRAY(sa.Float), nullable=False)
    solved: Mapped[list[bool]] = mapped_column(ARRAY(sa.Boolean), nullable=False)
    trial_ids: Mapped[list[UUID]] = mapped_column(ARRAY(sa.Uuid), nullable=False)
    root_trial_ids: Mapped[list[UUID]] = mapped_column(ARRAY(sa.Uuid), nullable=False)
    #: The sample order key: agent-root finish, root agent job, root finish.
    order_started_at: Mapped[list[datetime]] = mapped_column(
        ARRAY(sa.DateTime(timezone=True)), nullable=False
    )
    root_agent_job_ids: Mapped[list[UUID]] = mapped_column(
        ARRAY(sa.Uuid), nullable=False
    )
    root_finished_at: Mapped[list[datetime]] = mapped_column(
        ARRAY(sa.DateTime(timezone=True)), nullable=False
    )
    #: The slot task each attempt fills, and the task, version and digest it ran.
    task_ids: Mapped[list[UUID]] = mapped_column(ARRAY(sa.Uuid), nullable=False)
    ran_task_ids: Mapped[list[UUID]] = mapped_column(ARRAY(sa.Uuid), nullable=False)
    task_orgs: Mapped[list[str]] = mapped_column(ARRAY(sa.Text), nullable=False)
    family_names: Mapped[list[str]] = mapped_column(ARRAY(sa.Text), nullable=False)
    executed_versions: Mapped[list[int]] = mapped_column(
        ARRAY(sa.Integer), nullable=False
    )
    task_digests: Mapped[list[str]] = mapped_column(ARRAY(sa.Text), nullable=False)
    task_names: Mapped[list[str]] = mapped_column(ARRAY(sa.Text), nullable=False)
    job_ids: Mapped[list[UUID]] = mapped_column(ARRAY(sa.Uuid), nullable=False)
    judges: Mapped[list[Any]] = mapped_column(JSONB, nullable=False)
    #: The code version that wrote the row; `stored_owners` reads an owner with a row
    #: below `WRITER_VERSION` as unstored; pre-column code leaves the default.
    writer_version: Mapped[int] = mapped_column(
        sa.SmallInteger, nullable=False, server_default="1"
    )
    updated_at: Mapped[datetime] = created_at()


class LeaderboardTotalsCreator(Base):
    """A dataset creator whose private-family totals are synced and kept by the score
    drain; `folded_evidence` reads one row here instead of scanning trials (STA-326)."""

    __tablename__ = "leaderboard_totals_creators"

    dataset_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    creator: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    #: Code version that wrote this row; below `CREATOR_WRITER_VERSION` reads unstored.
    writer_version: Mapped[int] = mapped_column(
        sa.SmallInteger, nullable=False, server_default="1"
    )
    updated_at: Mapped[datetime] = created_at()


class LeaderboardTotalsAudience(Base):
    """A custom benchmark's totals per audience: `''` holds the owner's generation, a
    trigger's count of owner row writes; a reader audience holds its manifest."""

    __tablename__ = "leaderboard_totals_audiences"

    benchmark_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    #: "" for the owner's own rows, else a reader audience (`ORDINARY_AUDIENCE`).
    audience: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    #: The owner's row writes (`raise_benchmark_owner_generation`), or this answer's.
    generation: Mapped[int] = mapped_column(
        sa.BigInteger, nullable=False, server_default="0"
    )
    #: The owner generation this answer was compared with.
    base_generation: Mapped[int] = mapped_column(
        sa.BigInteger, nullable=False, server_default="0"
    )
    #: Every family key the answer covers, sorted.
    families: Mapped[list[str]] = mapped_column(
        ARRAY(sa.Text), nullable=False, server_default="{}"
    )
    #: Each replaced family and the rows it holds (0 for none), in key order.
    replaced_keys: Mapped[list[str]] = mapped_column(
        ARRAY(sa.Text), nullable=False, server_default="{}"
    )
    replaced_rows: Mapped[list[int]] = mapped_column(
        ARRAY(sa.Integer), nullable=False, server_default="{}"
    )
    #: The writer that stamped the manifest; 0 on the owner's row.
    writer_version: Mapped[int] = mapped_column(
        sa.SmallInteger, nullable=False, server_default="0"
    )
    updated_at: Mapped[datetime] = created_at()
