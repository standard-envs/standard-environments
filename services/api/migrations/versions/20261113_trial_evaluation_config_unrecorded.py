"""Store why a trial has no leaderboard record, never beside one (issue 1777).
Revision ID: 7c4e1a9d2f60. Revises: 3b8f6d2a9e71."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "7c4e1a9d2f60"
down_revision: str | None = "3b8f6d2a9e71"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: The `trials` columns `run_group_summaries` asked on before this revision.
_ASKED_BEFORE = (
    "job_id",
    "exception_type",
    "finished_at",
    "harbor_payload",
    "cost_usd",
    "cost_measurement_source",
    "n_output_tokens",
)
#: The ask registry's `trials` columns from this revision on, read by its tests.
ASK_COLUMNS = {
    "trials": (
        *_ASKED_BEFORE,
        "evaluation_config_digest",
        "evaluation_config_unrecorded",
    )
}


def _ask_on(columns: Sequence[str]) -> None:
    """Replace the `trials` update ask so it fires when any of *columns* moves."""
    old = ", ".join(f"OLD.{column}" for column in columns)
    new = ", ".join(f"NEW.{column}" for column in columns)
    op.execute("DROP TRIGGER run_group_ask_update ON trials")
    op.execute(
        f"""CREATE TRIGGER run_group_ask_update AFTER UPDATE ON trials
            FOR EACH ROW WHEN (({old}) IS DISTINCT FROM ({new}))
            EXECUTE FUNCTION run_group_ask_update_trials()"""
    )


def upgrade() -> None:
    """Add the label column, the check that a record and a reason never coexist, and
    the group ask on both."""
    op.add_column("trials", sa.Column("evaluation_config_unrecorded", sa.Text))
    op.execute(
        "ALTER TABLE trials ADD CONSTRAINT ck_trials_evaluation_config_or_unrecorded"
        " CHECK (evaluation_config IS NULL OR evaluation_config_unrecorded IS NULL)"
        " NOT VALID"
    )
    _ask_on(ASK_COLUMNS["trials"])
    # The adds' exclusive lock ends at this commit; the scan then blocks no writes.
    with op.get_context().autocommit_block():
        op.execute(
            "ALTER TABLE trials VALIDATE CONSTRAINT"
            " ck_trials_evaluation_config_or_unrecorded"
        )


def downgrade() -> None:
    """Put the earlier ask back, then drop the check and the column with its labels."""
    _ask_on(_ASKED_BEFORE)
    # Raw SQL: op.drop_constraint would add the ck_%(table)s_ prefix a second time.
    op.execute(
        "ALTER TABLE trials DROP CONSTRAINT ck_trials_evaluation_config_or_unrecorded"
    )
    op.drop_column("trials", "evaluation_config_unrecorded")
