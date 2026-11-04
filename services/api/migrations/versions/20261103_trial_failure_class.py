"""Store a failed trial's failure class, and watch the job reason it derives from."""

import re

import sqlalchemy as sa
from alembic import op

revision = "2ff04b34923b"
down_revision = "f6363eb31e5e"
branch_labels = None
depends_on = None

TRIGGER = "score_refresh_update"
COLUMN = "failure_reason"


def _rewatch(add: bool) -> None:
    """Add or drop `failure_reason` in the watched columns of the job_submissions UPDATE
    trigger, keeping whatever its newest definition says, so no older list returns."""
    definition = op.get_bind().scalar(
        sa.text(
            "SELECT pg_get_triggerdef(oid) FROM pg_trigger"
            " WHERE tgname = :name AND tgrelid = 'job_submissions'::regclass"
        ),
        {"name": TRIGGER},
    )
    match = re.search(r", '([^']*)'\)$", definition)
    assert match is not None, definition
    columns = [c.strip() for c in match.group(1).split(",") if c.strip()]
    columns = [c for c in columns if c != COLUMN] + ([COLUMN] if add else [])
    op.execute(f"DROP TRIGGER {TRIGGER} ON job_submissions")
    op.execute(
        definition[: match.start()].replace("%", "%%") + f", '{', '.join(columns)}')"
    )


def upgrade() -> None:
    """Add the column and watch the reason it is classed from."""
    op.add_column(
        "trial_outcomes", sa.Column("failure_class", sa.Text(), nullable=True)
    )
    op.create_check_constraint(
        "failure_class", "trial_outcomes", "failure_class IN ('system','agent')"
    )
    _rewatch(True)


def downgrade() -> None:
    """Drop the column and stop watching the reason."""
    _rewatch(False)
    op.drop_constraint("failure_class", "trial_outcomes", type_="check")
    op.drop_column("trial_outcomes", "failure_class")
