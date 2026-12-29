"""Add open member labels JSONB column to team seat tables (STA-1836)."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from runpy import run_path

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "6b3d9f12a4e8"
down_revision: str | None = "5c9e27d1f4a8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LOCK_TIMEOUT_SQL = "SET LOCAL lock_timeout = '2s'"
_TABLES: tuple[str, ...] = (
    "run_group_team_target_seats",
    "job_team_seats",
    "trial_team_members",
)
_TRG = run_path(str(Path(__file__).with_name("20261229_trial_team_member_triggers.py")))
_CREATE_SCORE_TRIGGER = _TRG["_create"]
_TRIAL_JOB: str = _TRG["TRIAL_JOB"]
_UPDATE_ROWS: str = dict(_TRG["_EVENTS"])["UPDATE"]
_OLD_SCORE_COLUMNS: str = _TRG["SCORE_COLUMNS"]
_NEW_SCORE_COLUMNS: str = f"{_OLD_SCORE_COLUMNS}, labels"
_OLD_LIVE_COLUMNS: tuple[str, ...] = tuple(_TRG["LIVE_COLUMNS"])
_NEW_LIVE_COLUMNS: tuple[str, ...] = (*_OLD_LIVE_COLUMNS, "labels")


def _check_name(table: str) -> str:
    """Return the conventional CHECK constraint name for *table*.labels."""
    return f"ck_{table}_labels_is_object"


def _live_update_trigger(columns: Sequence[str]) -> str:
    """Build the guarded `live_change_update` trigger DDL watching *columns*."""
    old = ", ".join(f"OLD.{name}" for name in columns)
    new = ", ".join(f"NEW.{name}" for name in columns)
    return (
        "CREATE TRIGGER live_change_update AFTER UPDATE ON trial_team_members"
        f" FOR EACH ROW WHEN (({old}) IS DISTINCT FROM ({new}))"
        " EXECUTE FUNCTION live_change_trial_team_members()"
    )


def upgrade() -> None:
    """Add instant default-empty JSONB labels, re-watch triggers, validate CHECKs."""
    # bounded: sets session-local lock_timeout so busy tables fail fast.
    op.execute(_LOCK_TIMEOUT_SQL)
    for table in _TABLES:
        check = _check_name(table)
        op.add_column(
            table,
            sa.Column(
                "labels",
                JSONB(),
                nullable=False,
                server_default=sa.text("'{}'::jsonb"),
            ),
            if_not_exists=True,
        )
        # bounded: DDL-only constraint drop for idempotent replay on fixed table tuple.
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {check}")
        op.create_check_constraint(
            op.f(check),
            table,
            "jsonb_typeof(labels) = 'object'",
            postgresql_not_valid=True,
        )
    # bounded: DDL-only trigger replace to watch `labels` on `trial_team_members`.
    op.execute("DROP TRIGGER IF EXISTS score_refresh_update ON trial_team_members")
    op.execute(  # bounded: DDL creating updated score_refresh_update trigger.
        _CREATE_SCORE_TRIGGER(
            "trial_team_members",
            "UPDATE",
            _UPDATE_ROWS,
            _TRIAL_JOB,
            _NEW_SCORE_COLUMNS,
        )
    )
    # bounded: DDL-only trigger replace to watch `labels` on `trial_team_members`.
    op.execute("DROP TRIGGER IF EXISTS live_change_update ON trial_team_members")
    op.execute(  # bounded: DDL creating updated live_change_update trigger.
        _live_update_trigger(_NEW_LIVE_COLUMNS)
    )
    with op.get_context().autocommit_block():
        for table in _TABLES:
            # bounded: DDL-only VALIDATE CONSTRAINT on fixed table tuple after commit.
            op.execute(
                f"ALTER TABLE {table} VALIDATE CONSTRAINT {_check_name(table)}"
            )


def downgrade() -> None:
    """Restore pre-labels triggers and drop labels CHECKs/columns in one txn."""
    # bounded: sets session-local lock_timeout so busy tables fail fast.
    op.execute(_LOCK_TIMEOUT_SQL)
    # bounded: DDL-only trigger restore before dropping `labels`.
    op.execute("DROP TRIGGER IF EXISTS live_change_update ON trial_team_members")
    op.execute(  # bounded: DDL restoring pre-labels live_change_update trigger.
        _live_update_trigger(_OLD_LIVE_COLUMNS)
    )
    # bounded: DDL-only trigger restore before dropping `labels`.
    op.execute("DROP TRIGGER IF EXISTS score_refresh_update ON trial_team_members")
    op.execute(  # bounded: DDL restoring pre-labels score_refresh_update trigger.
        _CREATE_SCORE_TRIGGER(
            "trial_team_members",
            "UPDATE",
            _UPDATE_ROWS,
            _TRIAL_JOB,
            _OLD_SCORE_COLUMNS,
        )
    )
    for table in reversed(_TABLES):
        op.drop_constraint(op.f(_check_name(table)), table, type_="check")
        op.drop_column(table, "labels")
