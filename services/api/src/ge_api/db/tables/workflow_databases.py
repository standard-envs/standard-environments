"""The team database a workflow's owner saved for its refinement jobs (ADR-0092)."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at


class WorkflowDatabase(Base):
    """How to reach one Postgres, for a whole workflow or one of its lanes; the password
    is in the vault. Removing the connection deletes the row."""

    __tablename__ = "workflow_databases"
    __table_args__ = (
        sa.CheckConstraint("port BETWEEN 1 AND 65535", name="port_in_range"),
        # One DNS name: libpq would read a comma as several hosts, a slash as a folder.
        sa.CheckConstraint(
            r"host ~ '^([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z]([a-z0-9-]*[a-z0-9])?$'",
            name="host_is_one_name",
        ),
        sa.CheckConstraint(
            "(tailnet_id IS NOT NULL) = (host LIKE '%.ts.net')",
            name="tailnet_name_has_its_key",
        ),
        sa.CheckConstraint(
            "ca_certificate IS NULL OR tailnet_id IS NULL", name="ca_only_for_public"
        ),
        sa.Index(
            "ix_workflow_databases_tailnet_id",
            "tailnet_id",
            postgresql_where=sa.text("tailnet_id IS NOT NULL"),
        ),
    )

    workflow_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("trace_folders.folder_id", ondelete="CASCADE"),
        primary_key=True,
    )
    #: The lane whose runs use it; empty for every lane without one of its own.
    lane: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    #: The owner's Tailscale key that reaches it; null for a public address.
    tailnet_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("user_tailnets.tailnet_id")
    )
    host: Mapped[str] = mapped_column(sa.Text, nullable=False)
    port: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    database: Mapped[str] = mapped_column(sa.Text, nullable=False)
    login: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: The password's place in the vault.
    secret_ref: Mapped[str] = mapped_column(sa.Text, unique=True, nullable=False)
    #: The certificates that sign the server's; null to trust the public ones.
    ca_certificate: Mapped[str | None] = mapped_column(sa.Text)
    saved_at: Mapped[datetime] = created_at()
