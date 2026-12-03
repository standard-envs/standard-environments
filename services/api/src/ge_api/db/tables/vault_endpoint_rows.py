"""Safe endpoint display snapshots, with private event-driven rebuild markers."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, Timestamp


class VaultEndpointRow(Base):
    """One owner-scoped display; liveness transitions commit with their source."""

    __tablename__ = "vault_endpoint_rows"
    __table_args__ = (
        sa.Index(
            "ix_vault_endpoint_rows_dirty",
            "endpoint_id",
            postgresql_where=sa.text("dirty_version IS NOT NULL"),
        ),
    )

    endpoint_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("model_endpoints.endpoint_id", ondelete="CASCADE"),
        primary_key=True,
    )
    user_id: Mapped[str] = mapped_column(sa.Text, nullable=False, index=True)
    label: Mapped[str] = mapped_column(sa.Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(Timestamp, nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(Timestamp)
    status: Mapped[str] = mapped_column(sa.Text, nullable=False)
    last_seen_at: Mapped[datetime | None] = mapped_column(Timestamp)
    display: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    dirty_version: Mapped[UUID | None] = mapped_column(sa.Uuid)
