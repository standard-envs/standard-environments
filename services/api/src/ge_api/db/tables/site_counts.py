"""The public site's catalog counts: one row that database triggers keep current."""

from __future__ import annotations

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, Timestamp


class SiteCounts(Base):
    """Benchmarks and tasks recount at commit via triggers; harnesses at API start."""

    __tablename__ = "site_counts"
    __table_args__ = (sa.CheckConstraint("id", name="one_row"),)

    id: Mapped[bool] = mapped_column(
        sa.Boolean, primary_key=True, server_default=sa.true()
    )
    benchmarks: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    tasks: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    #: NULL until an API process has started against this schema and counted its roster.
    harnesses: Mapped[int | None] = mapped_column(sa.Integer)
    updated_at: Mapped[datetime] = mapped_column(
        Timestamp, nullable=False, server_default=sa.func.now()
    )


class SiteCountsPending(Base):
    """A catalog write's transaction, marked once so a deferred trigger recounts it."""

    __tablename__ = "site_counts_pending"

    txid: Mapped[int] = mapped_column(
        sa.BigInteger, primary_key=True, autoincrement=False
    )
