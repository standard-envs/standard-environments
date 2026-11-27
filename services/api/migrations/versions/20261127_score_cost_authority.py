"""Queue a score refresh when a trial's measured-cost authority changes."""

import re

import sqlalchemy as sa
from alembic import op

revision = "e59b6c2a174d"
down_revision = "3c5e91a7d2b4"
branch_labels = None
depends_on = None


def _rewatch(add: bool) -> None:
    """Change the trials trigger's watched columns, preserving its other arguments."""
    definition = op.get_bind().scalar(
        sa.text(
            "SELECT pg_get_triggerdef(oid) FROM pg_trigger"
            " WHERE tgname = 'score_refresh_update' AND tgrelid = 'trials'::regclass"
        )
    )
    match = re.search(r", '([^']*)'((?:, '[^']*')?\))$", definition)
    assert match is not None, definition
    columns = [column.strip() for column in match.group(1).split(",") if column.strip()]
    columns = [column for column in columns if column != "cost_measurement_source"]
    if add:
        columns.append("cost_measurement_source")
    op.execute("DROP TRIGGER score_refresh_update ON trials")
    op.execute(
        definition[: match.start()].replace("%", "%%")
        + f", '{', '.join(columns)}'{match.group(2)}"
    )


def upgrade() -> None:
    """Queue a trial's family when its cost authority changes."""
    _rewatch(True)


def downgrade() -> None:
    """Restore the previous trial trigger's watched columns."""
    _rewatch(False)
