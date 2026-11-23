"""Durable Studio load identity and outcome, separate from observed model facts."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, Timestamp


class StudioLoadJob(Base):
    """The latest load request for one endpoint, shared by API and worker readers."""

    __tablename__ = "studio_load_jobs"
    __table_args__ = (
        sa.CheckConstraint(
            "state IN ('loading', 'loaded', 'failed')", name="state_valid"
        ),
    )

    endpoint_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("model_endpoints.endpoint_id", ondelete="CASCADE"),
        primary_key=True,
    )
    load_request_id: Mapped[str] = mapped_column(sa.Text, nullable=False)
    gateway_alias: Mapped[str] = mapped_column(sa.Text, nullable=False)
    model_id: Mapped[str] = mapped_column(sa.Text, nullable=False)
    started_at: Mapped[datetime] = mapped_column(Timestamp, nullable=False)
    #: ``loaded`` is this request's outcome; ``endpoint_models.loaded`` records
    #: whether the model is currently loaded.
    state: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: Failure text scrubbed before persistence; no endpoint secrets are stored.
    error: Mapped[str | None] = mapped_column(sa.Text)
    #: Only worker-started failures may be taken by a queued job.
    started_by_worker: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.false()
    )
    #: The one job that took this failure; retained even after that job is deleted.
    failure_consumed_by_job_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
