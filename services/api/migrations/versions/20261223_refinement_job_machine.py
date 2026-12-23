"""Record which Google Batch job a refinement job runs as, and what of its machine is
priced (STA-1415)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "5c7e2b9d4f16"
down_revision: str | None = "8c41f0b7d6e2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LOCK_TIMEOUT_SQL = "SET LOCAL lock_timeout = '2s'"


def upgrade() -> None:
    """Add required columns to an empty table: rows come only from the refinement
    service, which has not run yet (ADR-0092)."""
    # bounded: sets the transaction's lock_timeout, so a busy table fails the migration.
    op.execute(_LOCK_TIMEOUT_SQL)
    for column in (
        sa.Column("batch_job", sa.Text(), nullable=False),
        sa.Column("region", sa.Text(), nullable=False),
        sa.Column("disk_gib", sa.Integer(), nullable=False),
        sa.Column("external_ip", sa.Boolean(), nullable=False),
    ):
        op.add_column("refinement_jobs", column)
    op.create_unique_constraint(
        "uq_refinement_jobs_batch_job", "refinement_jobs", ["batch_job"]
    )


def downgrade() -> None:
    """Drop the machine; the usage lines already written stay."""
    # bounded: sets the transaction's lock_timeout, so a busy table fails the migration.
    op.execute(_LOCK_TIMEOUT_SQL)
    for column in ("external_ip", "disk_gib", "region", "batch_job"):
        op.drop_column("refinement_jobs", column)
