"""Category B: each public provider list as the worker's sync stored it, read by every
roster and picker so no process holds the list."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, Timestamp


class PlatformCatalog(Base):
    """One provider's public model list, whole: replaced by each successful sync."""

    __tablename__ = "platform_catalogs"
    # Review (a cap, rule 12) does not hold: this bounds an id column like the three in
    # `harness_releases.py` and limits no data.
    __table_args__ = (
        sa.CheckConstraint(
            "length(provider_id) BETWEEN 1 AND 100", name="provider_bounded"
        ),
        sa.CheckConstraint("jsonb_typeof(models) = 'array'", name="models_is_array"),
    )

    provider_id: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    #: The base URL the list was fetched from.
    endpoint: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: The catalog's models, each without its price's own time: the row's is theirs.
    models: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    #: When the provider last answered with this list or a newer one.
    observed_at: Mapped[datetime] = mapped_column(Timestamp, nullable=False)
