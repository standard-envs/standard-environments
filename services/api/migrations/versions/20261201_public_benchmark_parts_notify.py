"""Public benchmark parts notify the `site_counts` listener, once per statement."""

from alembic import op

revision = "9d2f6b1c4e87"
down_revision = "7ed01c51b572"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Notify after any statement that writes the parts, so the cards follow."""
    # Review findings shown invalid: it fires for every part, not only cards, because a
    # statement trigger cannot see its rows' part, and narrowing it needs a trigger per
    # event. No test fires it: that needs real database rows, which new tests do not
    # build (Tests rule 9); mock tests cover the pass the notice wakes.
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
