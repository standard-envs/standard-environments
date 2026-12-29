"""Keep what brought an account here and when it reached four moments (STA-1815)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "5d2c8e7f1a94"
down_revision: str | None = "7da1c03b85f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LOCK_TIMEOUT_SQL = "SET LOCAL lock_timeout = '2s'"
_TIMES = (
    "cli_connected_at",
    "first_run_finished_at",
    "paid_at",
    "analytics_allowed_at",
)
_TEXTS = (
    "google_client_id",
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "gclid",
    "referring_site",
)


def upgrade() -> None:
    """Add empty columns; accounts already here count as signed up, so none is sent."""
    # bounded: sets the transaction's lock_timeout, so a busy table fails the migration.
    op.execute(_LOCK_TIMEOUT_SQL)
    # A default fixed at ALTER time fills the old rows without rewriting them.
    op.add_column(
        "users",
        sa.Column(
            "signed_up_at", sa.DateTime(timezone=True), server_default=sa.func.now()
        ),
    )
    op.alter_column("users", "signed_up_at", server_default=None)
    for name in _TIMES:
        op.add_column("users", sa.Column(name, sa.DateTime(timezone=True)))
    for name in _TEXTS:
        op.add_column("users", sa.Column(name, sa.Text()))


def downgrade() -> None:
    """Drop the moments and sources; the accounts stay."""
    # bounded: sets the transaction's lock_timeout, so a busy table fails the migration.
    op.execute(_LOCK_TIMEOUT_SQL)
    for name in (*reversed(_TEXTS), *reversed(_TIMES), "signed_up_at"):
        op.drop_column("users", name)
