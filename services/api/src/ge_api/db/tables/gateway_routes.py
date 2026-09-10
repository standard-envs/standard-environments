"""Durable ownership of platform gateway keys; plaintext stays in SecretStore."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ge_api.db.base import Base, Timestamp, created_at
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
            "max_budget_usd > 0 AND max_budget_usd < 'Infinity'::double precision",
            name="max_budget_finite_positive",
        ),
        sa.CheckConstraint(
            "release_attempts >= 0", name="release_attempts_non_negative"
        ),
        sa.CheckConstraint(
            "(released_at IS NULL) OR (release_error IS NULL)",
            name="released_has_no_error",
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
    max_budget_usd: Mapped[float] = mapped_column(sa.Float, nullable=False)
    token_id: Mapped[str | None] = mapped_column(sa.Text, unique=True)
    secret_ref: Mapped[str] = mapped_column(sa.Text, nullable=False, unique=True)
    created_at: Mapped[datetime] = created_at()
    released_at: Mapped[datetime | None] = mapped_column(Timestamp)
    release_attempts: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, server_default="0"
    )
    release_error: Mapped[str | None] = mapped_column(sa.Text)

    job: Mapped[JobSubmission] = relationship(back_populates="gateway_route")
