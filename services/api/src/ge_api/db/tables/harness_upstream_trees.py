"""Each upstream repository commit's file sizes, stored on its first listing."""

from __future__ import annotations

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, Timestamp


class HarnessUpstreamTree(Base):
    """One `(repo, revision)`'s path-to-size map; a commit's files never change, so
    the row is never updated or deleted."""

    __tablename__ = "harness_upstream_trees"

    repo: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    revision: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    sizes: Mapped[dict[str, int]] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        Timestamp, nullable=False, server_default=sa.func.now()
    )
