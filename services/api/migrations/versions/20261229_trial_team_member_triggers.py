"""A write to a team's stored seats marks the boards that count its run and wakes the
pages open on it (STA-1838). Revision ID: 5c9e27d1f4a8."""

from __future__ import annotations

from pathlib import Path
from runpy import run_path

from alembic import op

revision = "5c9e27d1f4a8"
down_revision = "3e9a51c7d08b"
branch_labels = None
depends_on = None

_HERE = Path(__file__)
_LIVE = run_path(str(_HERE.with_name("20261103_live_changes_notify.py")))
_create = run_path(str(_HERE.with_name("20261202_benchmark_access_marks_boards.py")))[
    "_create"
]
#: A seat's family and job are its trial's.
TRIAL_JOB = run_path(str(_HERE.with_name("20261022_in_transaction_scores.py")))[
    "TRIAL_JOB"
]

_TABLE = "trial_team_members"
#: What a board may read of a seat.
BOARD_COLUMNS = (
    "role",
    "planned_cli",
    "planned_model",
    "planned_reasoning",
    "observed_cli",
    "observed_model",
    "observed_version",
    "observed_reasoning",
    "lifecycle_status",
    "assigned",
    "assignment_count",
    "n_steps",
    "n_input_tokens",
    "n_cache_tokens",
    "n_output_tokens",
    "cost_usd",
    "unpriced_requests",
)
#: What only the trial page reads; no board holds them.
PAGE_COLUMNS = ("startup_error", "trajectory_path", "trace_digest")
#: The key too, since the queue compares whole sets and two seats can swap values.
SCORE_COLUMNS = ", ".join(("trial_id", "seat_name", *BOARD_COLUMNS))
LIVE_COLUMNS = (*BOARD_COLUMNS, *PAGE_COLUMNS)

_NEW, _OLD = "NEW TABLE AS new_score_rows", "OLD TABLE AS old_score_rows"
_EVENTS = (("INSERT", _NEW), ("UPDATE", f"{_OLD} {_NEW}"), ("DELETE", _OLD))

_JOB = "(SELECT t.job_id FROM trials t WHERE t.trial_id = r.trial_id)"
SUBJECTS = (
    f"SELECT 'trial:' || r.trial_id UNION ALL SELECT 'job:' || {_JOB} UNION ALL "
    + _LIVE["_GROUPS_OF_JOB"].format(job=_JOB)
)


def upgrade() -> None:
    """Add the queue triggers, which take no score away and wait for the drain, then the
    notify function and its triggers."""
    # bounded: sets session-local lock_timeout matching MIGRATION_LOCK_TIMEOUT_SECONDS.
    op.execute("SET LOCAL lock_timeout = '2s'")
    for event, rows in _EVENTS:
        op.execute(  # bounded: DDL creating one score_refresh trigger
            _create(_TABLE, event, rows, TRIAL_JOB, SCORE_COLUMNS)
        )
    op.execute(  # bounded: DDL defining the notify function
        _LIVE["_function"](_TABLE, SUBJECTS)
    )
    op.execute(f"ALTER FUNCTION live_change_{_TABLE}() SET jit = off")
    old = ", ".join(f"OLD.{name}" for name in LIVE_COLUMNS)
    new = ", ".join(f"NEW.{name}" for name in LIVE_COLUMNS)
    op.execute(
        f"CREATE TRIGGER live_change_write AFTER INSERT OR DELETE ON {_TABLE}"
        f" FOR EACH ROW EXECUTE FUNCTION live_change_{_TABLE}()"
    )
    op.execute(  # bounded: DDL creating the guarded update trigger
        f"CREATE TRIGGER live_change_update AFTER UPDATE ON {_TABLE}"
        f" FOR EACH ROW WHEN (({old}) IS DISTINCT FROM ({new}))"
        f" EXECUTE FUNCTION live_change_{_TABLE}()"
    )


def downgrade() -> None:
    """Remove the triggers and the notify function; the queue function is shared."""
    # bounded: sets session-local lock_timeout matching MIGRATION_LOCK_TIMEOUT_SECONDS.
    op.execute("SET LOCAL lock_timeout = '2s'")
    for name in ("live_change_update", "live_change_write"):
        op.execute(f"DROP TRIGGER {name} ON {_TABLE}")
    for event, _rows in _EVENTS:
        op.execute(  # bounded: DDL dropping one score_refresh trigger
            f"DROP TRIGGER score_refresh_{event.lower()} ON {_TABLE}"
        )
    op.execute(f"DROP FUNCTION live_change_{_TABLE}()")
