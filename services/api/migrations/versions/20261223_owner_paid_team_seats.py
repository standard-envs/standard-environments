"""Let a team seat run on the platform's gateway with no saved key (STA-1072)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "9d3e5b7a41c8"
down_revision: str | None = "c3f81d6a2b57"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_COLUMNS: tuple[tuple[str, str, sa.types.TypeEngine], ...] = (
    ("job_seat_credentials", "credential_id", sa.Uuid()),
    ("plugin_run_gateway_routes", "credential_id", sa.Uuid()),
    ("plugin_run_gateway_routes", "credential_secret_ref", sa.Text()),
    ("plugin_run_gateway_routes", "catalog_observed_at", sa.DateTime(timezone=True)),
)


def upgrade() -> None:
    """Drop NOT NULL, a catalog change that reads no rows."""
    for table, column, kind in _COLUMNS:
        op.alter_column(table, column, existing_type=kind, nullable=True)


def downgrade() -> None:
    """Restore NOT NULL. It fails while a seat with no saved key is stored."""
    for table, column, kind in reversed(_COLUMNS):
        op.alter_column(table, column, existing_type=kind, nullable=False)
