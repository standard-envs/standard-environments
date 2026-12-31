"""Store seat-grade reports and root activity without rebuilding boards in ingest."""

from __future__ import annotations

from pathlib import Path
from runpy import run_path

import sqlalchemy as sa
from alembic import op

revision = "1952a1b4c7d0"
down_revision = "3f6d1c8a25e7"
branch_labels = None
depends_on = None

_LABELS = run_path(str(Path(__file__).with_name("20261229_team_member_labels.py")))
_CREATE = _LABELS["_CREATE_SCORE_TRIGGER"]
_UPDATE_ROWS = _LABELS["_UPDATE_ROWS"]
_TRIAL_JOB = _LABELS["_TRIAL_JOB"]
_OLD_SCORE = _LABELS["_NEW_SCORE_COLUMNS"]
_OLD_LIVE = _LABELS["_NEW_LIVE_COLUMNS"]
_LIVE_UPDATE = _LABELS["_live_update_trigger"]
_ACTIVITY = ("activity_state", "activity_provenance")
_CHECK = "ck_trial_team_members_activity_state_known"
_EVENTS = (
    ("INSERT", "NEW TABLE AS new_score_rows"),
    ("UPDATE", "OLD TABLE AS old_score_rows NEW TABLE AS new_score_rows"),
    ("DELETE", "OLD TABLE AS old_score_rows"),
)
_GRADE_JOB = (
    "SELECT t.org, t.name, r.job_id FROM changed c JOIN trials r"
    " ON r.trial_id = c.grade_trial_id JOIN tasks t ON t.task_id = r.task_id"
)
_SOURCES = {
    "trial_seat_grade_reports": "grade_trial_id, contract_version, status, detail",
    "trial_seat_grades": "grade_trial_id, seat_name, score, grader_not_used",
}


def _member_triggers(score_columns: str, live_columns: tuple[str, ...]) -> None:
    """Replace the existing member update triggers with the supplied columns."""
    op.execute("DROP TRIGGER IF EXISTS score_refresh_update ON trial_team_members")
    op.execute(  # bounded: replace one member score trigger with fixed columns.
        _CREATE("trial_team_members", "UPDATE", _UPDATE_ROWS, _TRIAL_JOB, score_columns)
    )
    op.execute("DROP TRIGGER IF EXISTS live_change_update ON trial_team_members")
    op.execute(_LIVE_UPDATE(live_columns))  # bounded: replace one notice trigger.


def upgrade() -> None:
    """Create grade evidence, watch its writes, and add nullable root activity."""
    op.execute("SET LOCAL lock_timeout = '2s'")
    op.create_table(
        "trial_seat_grade_reports",
        sa.Column("grade_trial_id", sa.Uuid(), primary_key=True),
        sa.Column("contract_version", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("detail", sa.Text(), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.ForeignKeyConstraint(
            ["grade_trial_id"], ["trials.trial_id"], ondelete="CASCADE"
        ),
        sa.CheckConstraint(
            "status IN ('ok', 'unavailable', 'malformed', 'conflict')",
            name=op.f("ck_trial_seat_grade_reports_status"),
        ),
        if_not_exists=True,
    )
    op.create_table(
        "trial_seat_grades",
        sa.Column("grade_trial_id", sa.Uuid(), primary_key=True),
        sa.Column("seat_name", sa.Text(), primary_key=True),
        sa.Column("score", sa.Float(), nullable=True),
        sa.Column(
            "grader_not_used", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
        sa.ForeignKeyConstraint(
            ["grade_trial_id"],
            ["trial_seat_grade_reports.grade_trial_id"],
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "length(btrim(seat_name)) > 0",
            name=op.f("ck_trial_seat_grades_seat_name_nonempty"),
        ),
        sa.CheckConstraint(
            "score IS NULL OR (score > '-Infinity'::float8 "
            "AND score < 'Infinity'::float8)",
            name=op.f("ck_trial_seat_grades_score_finite"),
        ),
        sa.CheckConstraint(
            "NOT (score IS NOT NULL AND grader_not_used) "
            "AND (score IS NOT NULL OR grader_not_used)",
            name=op.f("ck_trial_seat_grades_score_or_not_used"),
        ),
        if_not_exists=True,
    )
    for name in _ACTIVITY:
        op.add_column(
            "trial_team_members",
            sa.Column(name, sa.Text(), nullable=True),
            if_not_exists=True,
        )
    op.execute(f"ALTER TABLE trial_team_members DROP CONSTRAINT IF EXISTS {_CHECK}")
    op.create_check_constraint(
        op.f(_CHECK),
        "trial_team_members",
        "activity_state IS NULL OR activity_state IN ('used', 'not_used', 'unknown')",
        postgresql_not_valid=True,
    )
    _member_triggers(f"{_OLD_SCORE}, {', '.join(_ACTIVITY)}", (*_OLD_LIVE, *_ACTIVITY))
    for table, columns in _SOURCES.items():
        for event, rows in _EVENTS:
            op.execute(  # bounded: drop one trigger on a fixed source table.
                f"DROP TRIGGER IF EXISTS score_refresh_{event.lower()} ON {table}"
            )
            op.execute(  # bounded: create one trigger on a fixed source table.
                _CREATE(table, event, rows, _GRADE_JOB, columns)
            )
    with op.get_context().autocommit_block():
        op.execute(f"ALTER TABLE trial_team_members VALIDATE CONSTRAINT {_CHECK}")


def downgrade() -> None:
    """Restore member triggers and remove the new evidence tables and columns."""
    op.execute("SET LOCAL lock_timeout = '2s'")
    for table in reversed(_SOURCES):
        for event, _rows in _EVENTS:
            op.execute(  # bounded: drop one trigger on a fixed source table.
                f"DROP TRIGGER IF EXISTS score_refresh_{event.lower()} ON {table}"
            )
    _member_triggers(_OLD_SCORE, _OLD_LIVE)
    op.drop_constraint(op.f(_CHECK), "trial_team_members", type_="check")
    for name in reversed(_ACTIVITY):
        op.drop_column("trial_team_members", name)
    op.drop_table("trial_seat_grades")
    op.drop_table("trial_seat_grade_reports")
