"""Add the nullable ATIF v2 manifest digest to trace lanes (STA-2156)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e38f2a6c91b4"
down_revision: str | None = "a7c4e18b2d5f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the digest and enforce its format on writes."""
    op.add_column("trace_lanes", sa.Column("atif_v2_manifest_digest", sa.Text()))
    # Existing rows get NULL and already satisfy the check. Skip their scan.
    op.create_check_constraint(
        op.f("ck_trace_lanes_atif_v2_manifest_digest_format"),
        "trace_lanes",
        "atif_v2_manifest_digest IS NULL OR "
        "atif_v2_manifest_digest ~ '^sha256:[a-f0-9]{64}$'",
        postgresql_not_valid=True,
    )


def downgrade() -> None:
    """Remove the digest and its dependent format check."""
    op.drop_column("trace_lanes", "atif_v2_manifest_digest")
