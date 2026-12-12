"""The harness catalog as Zero reads it, written on release apply when a row moved."""

from __future__ import annotations

from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base


class HarnessCatalogRow(Base):
    """One catalog entry as `GET /agents/catalog` lists it, with why each source view
    cannot be browsed here (NULL when it can)."""

    __tablename__ = "harness_catalog"

    id: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    position: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    item: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    original_unavailable: Mapped[str | None] = mapped_column(sa.Text)
    adapter_unavailable: Mapped[str | None] = mapped_column(sa.Text)
    #: The row's content digest; a release rewrites only rows whose digest moved.
    digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
