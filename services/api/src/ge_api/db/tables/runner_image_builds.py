"""233c-2: one row per runner-image rebuild, keyed by the wanted contract digest."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, Timestamp, pg_enum
from ge_core.ports.runner import RunStatus


class RunnerImageBuild(Base):
    """A batch-runner image build for one *wanted* contract digest (the worker's
    own, never the stale image's); the partial unique index makes requests join."""

    __tablename__ = "runner_image_builds"
    __table_args__ = (
        # One active build per digest -- a second request while pending/running
        # joins this row instead of starting a second build.
        sa.Index(
            "ix_runner_image_builds_digest_active",
            "provider",
            "contract_digest",
            unique=True,
            postgresql_where=sa.text(
                "status IN ('pending'::run_status, 'running'::run_status)"
            ),
        ),
        # The worker poller claims the oldest pending row.
        sa.Index(
            "ix_runner_image_builds_claimable",
            "requested_at",
            postgresql_where=sa.text("status = 'pending'::run_status"),
        ),
        # The stale-running sweep (finding 2) scans this set every tick.
        sa.Index(
            "ix_runner_image_builds_running",
            "heartbeat_at",
            postgresql_where=sa.text("status = 'running'::run_status"),
        ),
        # 233c-2b: the worker's `claim()` admission gate EXISTS-checks this.
        sa.Index(
            "ix_runner_image_builds_digest_succeeded",
            "contract_digest",
            postgresql_where=sa.text("status = 'succeeded'::run_status"),
        ),
    )

    id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    provider: Mapped[str] = mapped_column(
        sa.Text, nullable=False, default="gcpbatch", server_default="gcpbatch"
    )
    contract_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: Registry key into `RUNNER_IMAGE_BUILD_EXECUTORS` (ge_core), e.g. `beast_ssh`.
    executor: Mapped[str] = mapped_column(sa.Text, nullable=False)
    status: Mapped[RunStatus] = mapped_column(
        pg_enum(RunStatus, "run_status"),
        nullable=False,
        default=RunStatus.PENDING,
    )
    requested_at: Mapped[datetime] = mapped_column(
        Timestamp, nullable=False, server_default=sa.func.now()
    )
    started_at: Mapped[datetime | None] = mapped_column(Timestamp)
    finished_at: Mapped[datetime | None] = mapped_column(Timestamp)
    #: Refreshed every ~30s while running; a stale one is swept as `worker lost`.
    heartbeat_at: Mapped[datetime | None] = mapped_column(Timestamp)
    #: Set on success: the registry@digest the build pushed.
    pushed_digest: Mapped[str | None] = mapped_column(sa.Text)
    error: Mapped[str | None] = mapped_column(sa.Text)
    #: The exact argv the executor ran -- diagnosable from the row alone
    #: without reaching for worker logs.
    build_command: Mapped[str | None] = mapped_column(sa.Text)
    #: Env var *names* the executor set, never values (may include secrets).
    build_env_keys: Mapped[list[str]] = mapped_column(
        ARRAY(sa.Text), nullable=False, server_default="{}"
    )
    requested_by: Mapped[str | None] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="SET NULL")
    )
