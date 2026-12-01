"""Public benchmark parts notify the `site_counts` listener, once per statement."""

from alembic import op

revision = "9d2f6b1c4e87"
down_revision = "e3b9c7a1d5f2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Notify after any statement that writes the parts, so the cards follow."""
    op.execute(
        """CREATE TRIGGER site_counts_public_benchmark_parts
           AFTER INSERT OR DELETE OR UPDATE OR TRUNCATE ON public_benchmark_parts
           FOR EACH STATEMENT EXECUTE FUNCTION mark_site_counts_stale()"""
    )


def downgrade() -> None:
    """Stop notifying on part writes."""
    op.execute(
        "DROP TRIGGER site_counts_public_benchmark_parts ON public_benchmark_parts"
    )
