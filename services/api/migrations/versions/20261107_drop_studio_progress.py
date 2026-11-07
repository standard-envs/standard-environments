"""Drop Studio load progress: Studio is read when a page asks; no row keeps it."""

import sqlalchemy as sa
from alembic import op

revision = "a8d41f6c0e92"
down_revision = "5cf673671c48"
branch_labels = None
depends_on = None

#: The columns the follower filled, typed as `20261103_studio_load_progress` made them.
PROGRESS_COLUMNS = (
    ("studio_load_phase", sa.Text),
    ("studio_load_bytes_loaded", sa.BigInteger),
    ("studio_load_bytes_total", sa.BigInteger),
    ("studio_load_fraction", sa.Float),
)
#: What the `model_endpoints` live trigger watched before the progress columns.
WATCHED = (
    "status",
    "label",
    "access",
    "public_url",
    "revoked_at",
    "last_probe_at",
    "probe_reason",
    "studio_load_expires_at",
)


def _watch(columns: tuple[str, ...]) -> None:
    """Recreate the table's update trigger over `columns`, as
    `20261103_live_changes_notify` made it."""
    old = ", ".join(f"OLD.{c}" for c in columns)
    new = ", ".join(f"NEW.{c}" for c in columns)
    op.execute("DROP TRIGGER live_change_update ON model_endpoints")
    op.execute(
        f"""CREATE TRIGGER live_change_update AFTER UPDATE ON model_endpoints
            FOR EACH ROW WHEN (({old}) IS DISTINCT FROM ({new}))
            EXECUTE FUNCTION live_change_model_endpoints()"""
    )


def upgrade() -> None:
    """Stop watching the progress columns, then drop them; nothing uses them."""
    # Until Deploy replaces it, the old API maps these columns, so its endpoint reads
    # and the old worker's Studio admission read fail; the owner accepts that window.
    _watch(WATCHED)
    for name, _ in reversed(PROGRESS_COLUMNS):
        op.drop_column("model_endpoints", name)


def downgrade() -> None:
    """Re-add the columns empty and nullable, and watch them again."""
    for name, kind in PROGRESS_COLUMNS:
        op.add_column("model_endpoints", sa.Column(name, kind, nullable=True))
    _watch(WATCHED + tuple(name for name, _ in PROGRESS_COLUMNS))
