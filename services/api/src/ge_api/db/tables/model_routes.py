"""Immutable, normalized model routes admitted for Harbor jobs (ticket 118 S2)."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ge_api.db.base import Base, Timestamp, created_at, pg_enum
from ge_core.models.credential import CredentialProvider
from ge_core.models.market import CredentialSource
from ge_core.ports.model_gateway import GatewayKind

if TYPE_CHECKING:
    from ge_api.db.tables.jobs import JobSubmission


class JobModelRoute(Base):
    __tablename__ = "job_model_routes"
    __table_args__ = (
        sa.CheckConstraint(
            "length(endpoint) BETWEEN 1 AND 2048", name="endpoint_bounded"
        ),
        sa.CheckConstraint(
            "api_key_env = 'OPENROUTER_API_KEY' AND "
            "base_url_env = 'OPENROUTER_BASE_URL'",
            name="runtime_names_exact",
        ),
        sa.CheckConstraint(
            "gateway_kind::text = 'direct_openrouter' "
            "AND provider::text = 'openrouter' "
            "AND credential_source::text = 'byo_api_key'",
            name="gateway_provider_source_exact",
        ),
        sa.CheckConstraint(
            "fresh_until > catalog_observed_at", name="freshness_ordered"
        ),
        sa.CheckConstraint("total_estimated_usd >= 0", name="estimate_non_negative"),
    )

    route_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    job_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("job_submissions.job_id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    gateway_kind: Mapped[GatewayKind] = mapped_column(
        pg_enum(GatewayKind, "gateway_kind"), nullable=False
    )
    provider: Mapped[CredentialProvider] = mapped_column(
        pg_enum(CredentialProvider, "credential_provider"),
        nullable=False,
    )
    credential_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("user_credentials.credential_id", ondelete="RESTRICT"),
        nullable=False,
    )
    credential_source: Mapped[CredentialSource] = mapped_column(
        pg_enum(CredentialSource, "credential_source"),
        nullable=False,
    )
    endpoint: Mapped[str] = mapped_column(sa.Text, nullable=False)
    api_key_env: Mapped[str] = mapped_column(sa.Text, nullable=False)
    base_url_env: Mapped[str] = mapped_column(sa.Text, nullable=False)
    catalog_observed_at: Mapped[datetime] = mapped_column(Timestamp, nullable=False)
    fresh_until: Mapped[datetime] = mapped_column(Timestamp, nullable=False)
    total_estimated_usd: Mapped[Decimal] = mapped_column(
        sa.Numeric(30, 18), nullable=False
    )
    created_at: Mapped[datetime] = created_at()

    job: Mapped[JobSubmission] = relationship(back_populates="model_route")
    targets: Mapped[list[JobModelTarget]] = relationship(
        back_populates="route",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="JobModelTarget.ordinal",
    )


class JobModelTarget(Base):
    __tablename__ = "job_model_targets"
    __table_args__ = (
        sa.UniqueConstraint(
            "route_id",
            "harness_name",
            "provider_model_id",
            name="uq_job_model_targets_identity",
        ),
        sa.CheckConstraint("ordinal BETWEEN 0 AND 31", name="ordinal_bounded"),
        sa.CheckConstraint(
            "length(harness_name) BETWEEN 1 AND 200", name="harness_bounded"
        ),
        sa.CheckConstraint(
            "length(provider_model_id) BETWEEN 1 AND 200", name="provider_model_bounded"
        ),
        sa.CheckConstraint(
            "length(harbor_model_name) BETWEEN 1 AND 211", name="harbor_model_bounded"
        ),
        sa.CheckConstraint(
            "(input_usd_per_token IS NULL AND output_usd_per_token IS NULL "
            "AND price_observed_at IS NULL) OR (input_usd_per_token IS NOT NULL "
            "AND output_usd_per_token IS NOT NULL AND price_observed_at IS NOT NULL)",
            name="price_complete",
        ),
        sa.CheckConstraint(
            "input_usd_per_token >= 0 AND output_usd_per_token >= 0 "
            "AND (request_usd IS NULL OR request_usd >= 0) "
            "AND (image_usd IS NULL OR image_usd >= 0) "
            "AND (web_search_usd IS NULL OR web_search_usd >= 0) "
            "AND (internal_reasoning_usd IS NULL OR internal_reasoning_usd >= 0) "
            "AND (input_cache_read_usd_per_token IS NULL "
            "OR input_cache_read_usd_per_token >= 0) "
            "AND (input_cache_write_usd_per_token IS NULL "
            "OR input_cache_write_usd_per_token >= 0)",
            name="prices_non_negative",
        ),
        sa.CheckConstraint(
            "currency = 'USD' AND token_unit = 'token' "
            "AND request_unit = 'request' AND image_unit = 'image'",
            name="price_units_exact",
        ),
    )

    route_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("job_model_routes.route_id", ondelete="CASCADE"),
        primary_key=True,
    )
    ordinal: Mapped[int] = mapped_column(sa.SmallInteger, primary_key=True)
    harness_name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    provider_model_id: Mapped[str] = mapped_column(sa.Text, nullable=False)
    harbor_model_name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    input_usd_per_token: Mapped[Decimal | None] = mapped_column(sa.Numeric(30, 18))
    output_usd_per_token: Mapped[Decimal | None] = mapped_column(sa.Numeric(30, 18))
    request_usd: Mapped[Decimal | None] = mapped_column(sa.Numeric(30, 18))
    image_usd: Mapped[Decimal | None] = mapped_column(sa.Numeric(30, 18))
    web_search_usd: Mapped[Decimal | None] = mapped_column(sa.Numeric(30, 18))
    internal_reasoning_usd: Mapped[Decimal | None] = mapped_column(sa.Numeric(30, 18))
    input_cache_read_usd_per_token: Mapped[Decimal | None] = mapped_column(
        sa.Numeric(30, 18)
    )
    input_cache_write_usd_per_token: Mapped[Decimal | None] = mapped_column(
        sa.Numeric(30, 18)
    )
    price_observed_at: Mapped[datetime | None] = mapped_column(Timestamp)
    currency: Mapped[str] = mapped_column(sa.Text, nullable=False, server_default="USD")
    token_unit: Mapped[str] = mapped_column(
        sa.Text, nullable=False, server_default="token"
    )
    request_unit: Mapped[str] = mapped_column(
        sa.Text, nullable=False, server_default="request"
    )
    image_unit: Mapped[str] = mapped_column(
        sa.Text, nullable=False, server_default="image"
    )

    route: Mapped[JobModelRoute] = relationship(back_populates="targets")
