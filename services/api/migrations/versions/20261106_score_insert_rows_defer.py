"""Mark score queue rows a change only added, so a bulk insert waits for the drain.

A dataset publish adds one task row per family. Each queued a family-wide row with no
job, which the commit read as a removal and projected inline, one family at a time.

Revision ID: 9c4e7b2a6d18
Revises: d4f7a1c93e2b
Create Date: 2026-11-06
"""

from __future__ import annotations

from pathlib import Path
from runpy import run_path

import sqlalchemy as sa
from alembic import op

revision = "9c4e7b2a6d18"
down_revision = "d4f7a1c93e2b"
branch_labels = None
depends_on = None

QUEUE_TABLE = "score_refresh_queue"


def _queue_function() -> str:
    """The 20261022 trigger function, which every score source's trigger calls."""
    return run_path(str(Path(__file__).with_name("20261022_in_transaction_scores.py")))[
        "QUEUE"
    ]


def _with_insert_flag(function: str) -> str:
    """The function, also recording whether the statement that queued a row inserted."""
    return function.replace(
        "INSERT INTO score_refresh_queue(task_org, task_name, job_id)\n"
        "   SELECT DISTINCT org, name, job_id FROM families WHERE org IS NOT NULL\n"
        " $query$, rows_sql, TG_ARGV[0]);",
        "INSERT INTO score_refresh_queue"
        "(task_org, task_name, job_id, queued_by_insert)\n"
        "   SELECT DISTINCT org, name, job_id, %L::boolean\n"
        "   FROM families WHERE org IS NOT NULL\n"
        " $query$, rows_sql, TG_ARGV[0], TG_OP = 'INSERT');",
    )


def upgrade() -> None:
    """Add the flag (false for rows already queued) and record it from every trigger."""
    function = _queue_function()
    flagged = _with_insert_flag(function)
    if flagged == function:
        raise RuntimeError("queue_score_refresh() no longer matches its 20261022 text")
    op.add_column(
        QUEUE_TABLE,
        sa.Column(
            "queued_by_insert",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.execute(flagged)


def downgrade() -> None:
    """Restore the 20261022 function, then drop the flag it no longer writes."""
    op.execute(_queue_function())
    op.drop_column(QUEUE_TABLE, "queued_by_insert")
