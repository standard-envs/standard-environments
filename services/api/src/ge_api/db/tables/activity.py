"""Owner-only Activity projection tables for Zero live sync."""

from __future__ import annotations

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base

#: Zero permission key granted only to the owner role (`people_owner`).
_OWNER_AUDIENCE_KEY = "audience:owner"


class ActivityInFlightCount(Base):
    """Folded in-flight work counts per source table, kind/plugin, and status."""

    __tablename__ = "activity_in_flight_counts"

    source_table: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    source: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    name: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    status: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    count: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    owner_key: Mapped[str] = mapped_column(
        sa.Text,
        nullable=False,
        default=_OWNER_AUDIENCE_KEY,
        server_default=_OWNER_AUDIENCE_KEY,
    )


class ActivityInFlightDelta(Base):
    """Uncontended append-only in-flight deltas folded by the single reconcile."""

    __tablename__ = "activity_in_flight_deltas"

    delta_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.Identity(), primary_key=True
    )
    source_table: Mapped[str] = mapped_column(sa.Text, nullable=False)
    source: Mapped[str] = mapped_column(sa.Text, nullable=False)
    name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    status: Mapped[str] = mapped_column(sa.Text, nullable=False)
    delta: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    owner_key: Mapped[str] = mapped_column(
        sa.Text,
        nullable=False,
        default=_OWNER_AUDIENCE_KEY,
        server_default=_OWNER_AUDIENCE_KEY,
    )


class ActivityLaunchBucket(Base):
    """1-ms plugin-launch buckets per table, plugin, and user (pruned at 30d)."""

    __tablename__ = "activity_launch_buckets"
    __table_args__ = (sa.Index("ix_activity_launch_buckets_bucket_at", "bucket_at"),)

    source_table: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    plugin: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    user_key: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    bucket_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), primary_key=True
    )
    user_id: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    launches: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    owner_key: Mapped[str] = mapped_column(
        sa.Text,
        nullable=False,
        default=_OWNER_AUDIENCE_KEY,
        server_default=_OWNER_AUDIENCE_KEY,
    )
