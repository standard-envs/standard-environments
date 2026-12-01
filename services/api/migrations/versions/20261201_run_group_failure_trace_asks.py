"""Ask for a stored row when a failed job's stage or reason changes (revision
d9c2e7a41b58, revises e7b3c1d9a4f2)."""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "d9c2e7a41b58"
down_revision: str | Sequence[str] | None = "e7b3c1d9a4f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: The `job_submissions` columns the group summary ask watched before this revision,
#: copied from `c17a6f4b92de` and `b4d81f3c6e27`, which a migration may not import.
_ASKED_BEFORE = (
    "status",
    "terminal_status",
    "last_error",
    "environment",
    "external_ref",
    "wait_reason",
    "harbor_job_config",
    "credential_source",
    "source_agent_job_id",
    "retry_of_trial_id",
    "grading_purpose",
    "submitted_at",
    "purged_at",
    "output_dir",
    "retained_output_ref",
    "submitted_by",
    "task_id",
)
#: The registry's `job_submissions` columns from this revision on, read by its tests:
#: a group's failure trace now reads the stage and reason stored with `last_error`.
ASK_COLUMNS = {
    "job_submissions": (*_ASKED_BEFORE, "failure_stage", "failure_reason"),
}


def _ask_on(columns: Sequence[str]) -> None:
    """Fire the `job_submissions` update ask when any of *columns* moves; replacing
    the trigger blocks writes, not reads, until the commit."""
    old = ", ".join(f"OLD.{column}" for column in columns)
    new = ", ".join(f"NEW.{column}" for column in columns)
    op.execute(
        f"""CREATE OR REPLACE TRIGGER run_group_ask_update AFTER UPDATE
            ON job_submissions FOR EACH ROW WHEN (({old}) IS DISTINCT FROM ({new}))
            EXECUTE FUNCTION run_group_ask_update_job_submissions()"""
    )


def upgrade() -> None:
    """Ask when a job's stored failure stage or reason moves."""
    _ask_on(ASK_COLUMNS["job_submissions"])


def downgrade() -> None:
    """Watch the columns the calculator read before this revision."""
    _ask_on(_ASKED_BEFORE)
