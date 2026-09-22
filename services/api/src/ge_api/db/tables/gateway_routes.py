"""Durable ownership of platform gateway keys; plaintext stays in SecretStore."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ge_api.db.base import Base, Timestamp, created_at, pg_enum
from ge_core.models.credential import CredentialProvider
from ge_core.ports.gateway_route import GatewayProtocol

if TYPE_CHECKING:
    from ge_api.db.tables.jobs import JobSubmission


class JobGatewayRoute(Base):
    __tablename__ = "job_gateway_routes"
    __table_args__ = (
        sa.CheckConstraint(
            "token_id IS NULL OR length(token_id) BETWEEN 1 AND 500",
            name="token_id_bounded",
        ),
        sa.CheckConstraint(
            "length(secret_ref) BETWEEN 1 AND 1000",
            name="secret_ref_bounded",
        ),
        sa.CheckConstraint(
            "length(gateway_id) BETWEEN 1 AND 2000", name="gateway_id_bounded"
        ),
        sa.CheckConstraint(
            "length(key_alias) BETWEEN 1 AND 500", name="key_alias_bounded"
        ),
        sa.CheckConstraint("length(model) BETWEEN 1 AND 500", name="model_bounded"),
        sa.CheckConstraint(
            "judge_model IS NULL OR length(judge_model) BETWEEN 1 AND 500",
            name="judge_model_bounded",
        ),
        sa.CheckConstraint(
            "model_quantization IS NULL OR "
            "length(model_quantization) BETWEEN 1 AND 100",
            name="model_quantization_bounded",
        ),
        sa.CheckConstraint(
            "judge_model_quantization IS NULL OR "
            "length(judge_model_quantization) BETWEEN 1 AND 100",
            name="judge_model_quantization_bounded",
        ),
        sa.CheckConstraint(
            "protocol IN ('openai_compatible', 'anthropic_compatible')",
            name="protocol_supported",
        ),
        sa.CheckConstraint(
            "max_budget_usd IS NULL OR (max_budget_usd > 0 AND "
            "max_budget_usd < 'Infinity'::double precision)",
            name="max_budget_finite_positive",
        ),
        sa.CheckConstraint(
            "release_attempts >= 0", name="release_attempts_non_negative"
        ),
        sa.CheckConstraint(
            "(released_at IS NULL) OR (release_error IS NULL)",
            name="released_has_no_error",
        ),
        sa.CheckConstraint(
            "(funding_route = 'platform' AND credential_id IS NULL AND "
            "provider IS NULL AND upstream_model IS NULL AND "
            "deployment_alias IS NULL AND input_cost_per_token IS NULL AND "
            "output_cost_per_token IS NULL AND cache_read_input_token_cost IS NULL "
            "AND cache_creation_input_token_cost IS NULL "
            "AND catalog_endpoint IS NULL AND "
            "catalog_observed_at IS NULL) OR "
            "(funding_route = 'byo_api_key' AND credential_id IS NOT NULL AND "
            "provider::text = 'cheaperinference' AND upstream_model IS NOT NULL "
            "AND deployment_alias IS NOT NULL AND input_cost_per_token IS NOT NULL "
            "AND input_cost_per_token >= 0 AND output_cost_per_token IS NOT NULL "
            "AND output_cost_per_token >= 0 "
            "AND (cache_read_input_token_cost IS NULL "
            "OR cache_read_input_token_cost >= 0) "
            "AND (cache_creation_input_token_cost IS NULL "
            "OR cache_creation_input_token_cost >= 0) "
            "AND catalog_endpoint IS NOT NULL AND "
            "catalog_observed_at IS NOT NULL)",
            name="funding_route_coherent",
        ),
        sa.Index(
            "ix_job_gateway_routes_unreleased",
            "created_at",
            postgresql_where=sa.text("released_at IS NULL"),
        ),
    )

    job_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("job_submissions.job_id", ondelete="RESTRICT"),
        primary_key=True,
    )
    gateway_id: Mapped[str] = mapped_column(sa.Text, nullable=False)
    key_alias: Mapped[str] = mapped_column(sa.Text, nullable=False, unique=True)
    model: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: A self-hosted judge alias the same key must also reach (ticket 144).
    judge_model: Mapped[str | None] = mapped_column(sa.Text)
    model_quantization: Mapped[str | None] = mapped_column(sa.Text)
    judge_model_quantization: Mapped[str | None] = mapped_column(sa.Text)
    protocol: Mapped[str] = mapped_column(
        sa.Text, nullable=False, default=GatewayProtocol.OPENAI_COMPATIBLE.value
    )
    #: 461: the submitter's per-run cap when the key was minted; NULL is no cap.
    max_budget_usd: Mapped[float | None] = mapped_column(sa.Float)
    token_id: Mapped[str | None] = mapped_column(sa.Text, unique=True)
    secret_ref: Mapped[str] = mapped_column(sa.Text, nullable=False, unique=True)
    funding_route: Mapped[str] = mapped_column(
        sa.Text, nullable=False, default="platform", server_default="platform"
    )
    credential_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("user_credentials.credential_id", ondelete="RESTRICT"),
    )
    provider: Mapped[CredentialProvider | None] = mapped_column(
        pg_enum(CredentialProvider, "credential_provider"),
    )
    upstream_model: Mapped[str | None] = mapped_column(sa.Text)
    deployment_alias: Mapped[str | None] = mapped_column(sa.Text, unique=True)
    input_cost_per_token: Mapped[float | None] = mapped_column(sa.Float)
    output_cost_per_token: Mapped[float | None] = mapped_column(sa.Float)
    cache_read_input_token_cost: Mapped[float | None] = mapped_column(sa.Float)
    cache_creation_input_token_cost: Mapped[float | None] = mapped_column(sa.Float)
    catalog_endpoint: Mapped[str | None] = mapped_column(sa.Text)
    catalog_observed_at: Mapped[datetime | None] = mapped_column(Timestamp)
    created_at: Mapped[datetime] = created_at()
    released_at: Mapped[datetime | None] = mapped_column(Timestamp)
    release_attempts: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, server_default="0"
    )
    release_error: Mapped[str | None] = mapped_column(sa.Text)

    job: Mapped[JobSubmission] = relationship(back_populates="gateway_route")
