"""Stored versions of the catalog search index."""

from __future__ import annotations

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, Timestamp


class CatalogSearchIndexVersion(Base):
    """One built index in the CAS; each API process serves the newest row."""

    __tablename__ = "catalog_search_indexes"

    digest: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    task_count: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    built_at: Mapped[datetime] = mapped_column(
        Timestamp, nullable=False, server_default=sa.func.now()
    )
