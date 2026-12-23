"""Save a workflow's database connection for its refinement jobs (STA-1431)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b64e1f9a27d3"
down_revision: str | None = "9d3e5b7a41c8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LOCK_TIMEOUT_SQL = "SET LOCAL lock_timeout = '2s'"


def upgrade() -> None:
    """Add one empty table and the day a Tailscale key was saved, unknown until now."""
    # bounded: sets the transaction's lock_timeout, so a busy table fails the migration.
    op.execute(_LOCK_TIMEOUT_SQL)
    op.add_column("user_tailnets", sa.Column("saved_at", sa.DateTime(timezone=True)))
    op.create_table(
        "workflow_databases",
        sa.Column(
            "workflow_id",
            sa.Uuid(),
            sa.ForeignKey("trace_folders.folder_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("lane", sa.Text(), primary_key=True),
        sa.Column("tailnet_id", sa.Uuid(), sa.ForeignKey("user_tailnets.tailnet_id")),
        sa.Column("host", sa.Text(), nullable=False),
        sa.Column("port", sa.Integer(), nullable=False),
        sa.Column("database", sa.Text(), nullable=False),
        sa.Column("login", sa.Text(), nullable=False),
        sa.Column("secret_ref", sa.Text(), nullable=False, unique=True),
        sa.Column("ca_certificate", sa.Text()),
        sa.Column(
            "saved_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint("port BETWEEN 1 AND 65535", name="port_in_range"),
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
    )
    op.create_index(
        "ix_workflow_databases_tailnet_id",
        "workflow_databases",
        ["tailnet_id"],
        postgresql_where=sa.text("tailnet_id IS NOT NULL"),
    )


def downgrade() -> None:
    """Drop the saved connections; the vault's sweep deletes their passwords."""
    # bounded: sets the transaction's lock_timeout, so a busy table fails the migration.
    op.execute(_LOCK_TIMEOUT_SQL)
    op.drop_table("workflow_databases")
    op.drop_column("user_tailnets", "saved_at")
