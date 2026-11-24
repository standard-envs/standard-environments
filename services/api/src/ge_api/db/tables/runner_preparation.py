"""The control lease selects one runner preparation policy per deployment lane."""

from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base


class HeldImageHandoffAsk(Base):
    """One committed departure whose old held group still needs a handoff."""

    __tablename__ = "held_image_handoff_asks"
    __table_args__ = (
        sa.Index(
            "ix_held_image_handoff_asks_deployment_group", "deployment", "group_key"
        ),
    )

    ask_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.Identity(always=True), primary_key=True
    )
    deployment: Mapped[str] = mapped_column(sa.Text, nullable=False)
    group_key: Mapped[str] = mapped_column(sa.Text, nullable=False)


class RunnerPreparationPolicy(Base):
    """Shared selection fences worker-local contracts and configured image rotations."""

    __tablename__ = "runner_preparation_policies"

    deployment: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    environment: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    preparation_identity: Mapped[str] = mapped_column(sa.Text, nullable=False)
    request_workflow_id: Mapped[str] = mapped_column(sa.Text, nullable=False)
    configured_reference: Mapped[str] = mapped_column(sa.Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )


class RunnerContractCheck(Base):
    """The probe claim and stored runner contract verdict for a deployment lane."""

    __tablename__ = "runner_contract_checks"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["deployment", "environment"],
            [
                "runner_preparation_policies.deployment",
                "runner_preparation_policies.environment",
            ],
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "(checked_at IS NOT NULL) = (digest IS NOT NULL OR reason IS NOT NULL)"
            " AND (digest IS NULL OR reason IS NULL)",
            name="verdict_matches_completion",
        ),
    )

    deployment: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    environment: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    preparation_identity: Mapped[str] = mapped_column(sa.Text, nullable=False)
    policy_updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False
    )
    probe_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    checked_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    digest: Mapped[str | None] = mapped_column(sa.Text)
    reason: Mapped[str | None] = mapped_column(sa.Text)


class PreparationBuild(Base):
    """The shared verdict on one image build a deployment's queued jobs wait on: a
    runner image keyed by its build workflow, or a dataset's image publish."""

    __tablename__ = "preparation_builds"
    __table_args__ = (
        sa.CheckConstraint(
            "kind IN ('runner_image', 'image_publish')", name="preparation_kind_known"
        ),
        sa.CheckConstraint(
            "state IN ('building', 'ready', 'failed')", name="preparation_state_known"
        ),
        sa.CheckConstraint(
            "state <> 'ready' OR kind <> 'runner_image' OR digest IS NOT NULL",
            name="ready_runner_image_has_digest",
        ),
    )

    deployment: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    workflow_id: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    kind: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: The lane a runner image is for; NULL for a dataset publish.
    environment: Mapped[str | None] = mapped_column(sa.Text)
    #: A job that waits on the build, whose runner verifies it; NULL for a lane's
    #: default runner (a build started at worker start).
    exemplar_job_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    #: The build attempt in flight, or the one that settled the verdict.
    run_id: Mapped[str | None] = mapped_column(sa.Text)
    state: Mapped[str] = mapped_column(sa.Text, nullable=False)
    digest: Mapped[str | None] = mapped_column(sa.Text)
    #: The last attempt's error while building; the build's own failure once failed.
    error: Mapped[str | None] = mapped_column(sa.Text)
    started_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )
