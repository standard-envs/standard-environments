"""Stored provider lists and gateway-scoped lists read by rosters and pickers."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, Timestamp


class PlatformCatalog(Base):
    """One unscoped provider model list, replaced by each sync."""

    __tablename__ = "platform_catalogs"
    __table_args__ = (
        sa.CheckConstraint("length(provider_id) > 0", name="provider_present"),
        sa.CheckConstraint("jsonb_typeof(models) = 'array'", name="models_is_array"),
    )

    provider_id: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    #: The base URL the list was fetched from.
    endpoint: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: The catalog's models, each without its price's own time: the row's is theirs.
    models: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    #: When the provider last answered with this list or a newer one.
    observed_at: Mapped[datetime] = mapped_column(Timestamp, nullable=False)


class GatewayPlatformCatalog(Base):
    """One gateway provider's list, isolated by the gateway's management URL."""

    __tablename__ = "gateway_platform_catalogs"
    __table_args__ = (
        sa.CheckConstraint("length(gateway_id) > 0", name="gateway_present"),
        sa.CheckConstraint("length(provider_id) > 0", name="provider_present"),
        sa.CheckConstraint("jsonb_typeof(models) = 'array'", name="models_is_array"),
    )

    gateway_id: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    provider_id: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    models: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    observed_at: Mapped[datetime] = mapped_column(Timestamp, nullable=False)
