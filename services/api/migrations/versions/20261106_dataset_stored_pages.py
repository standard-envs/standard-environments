"""Store a public dataset group's Standard page on its board row, as a benchmark's is.

`analyze_dataset_stats` gains the stored page columns, and the flag triggers keep its
`scores_updating` and `scores_stale` current too. No row holds a page yet: the worker's
start-up pass marks each built board, and that board's rebuild fills its row.
"""

from pathlib import Path
from runpy import run_path

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, JSONB

revision = "d4f7a1c93e2b"
down_revision = "51d4f9a07c32"
branch_labels = None
depends_on = None

#: The flag trigger functions' builder, and the tables they keep until this release.
_EARLIER = run_path(str(Path(__file__).with_name("20261102_model_setup_boards.py")))
_TABLE = "analyze_dataset_stats"
_INDEX = f"ix_{_TABLE}_page_id"


def _columns() -> tuple[sa.Column, ...]:
    """The stored page columns, new objects each call: a table keeps those it adds."""
    return (
        sa.Column("page", JSONB(), nullable=True),
        sa.Column("task_ids", ARRAY(sa.Uuid()), nullable=True),
        sa.Column("named_run_group_ids", ARRAY(sa.Uuid()), nullable=True),
        sa.Column("page_trial_ids", ARRAY(sa.Uuid()), nullable=True),
        sa.Column("page_id", sa.Uuid(), nullable=True),
        sa.Column("page_orders", JSONB(), nullable=True),
        sa.Column(
            "scores_updating", sa.Boolean(), server_default=sa.false(), nullable=False
        ),
        sa.Column(
            "scores_stale", sa.Boolean(), server_default=sa.false(), nullable=False
        ),
    )


def upgrade() -> None:
    """Add the empty page columns and extend the flag triggers to the table."""
    for column in _columns():
        op.add_column(_TABLE, column)
    op.create_index(_INDEX, _TABLE, ["page_id"])
    tables = (*_EARLIER["_STORED_PAGES"], _TABLE)
    for function in _EARLIER["_flag_functions"](tables):
        op.execute(function)


def downgrade() -> None:
    """Restore the flag triggers' earlier functions and drop the page columns; a page
    is derived, so a later rebuild stores it again."""
    for function in _EARLIER["_flag_functions"](_EARLIER["_STORED_PAGES"]):
        op.execute(function)
    op.drop_index(_INDEX, table_name=_TABLE)
    for column in reversed(_columns()):
        op.drop_column(_TABLE, column.name)
