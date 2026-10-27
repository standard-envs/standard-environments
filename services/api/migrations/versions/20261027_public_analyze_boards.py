"""Store each public dataset's Analyze board and judge pairing, queue a family's refresh
when its trials enter or leave the public pool, and queue every scored family and each
dataset's first member so the start-up pass builds or rebuilds each board."""

from pathlib import Path
from runpy import run_path

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, JSONB

revision = "e00393c4d6fd"
down_revision = "3c9e1a7d5b20"
branch_labels = None
depends_on = None

#: The tasks columns `20261023_analyze_group_stats` watches; visibility and state now
#: move a task's trials in or out of the public pool too.
TASK_COLUMNS = "task_id, org, name, version, case_key"
PUBLIC_TASK_COLUMNS = ", visibility, state"
#: An owner-only trial leaves the public pool.
PUBLIC_TRIAL_COLUMNS = ", owner_only"
#: A Skill2Env task's trials join the public pool when its security review approves it.
ORIGIN_FAMILIES = (
    "SELECT t.org, t.name, NULL::uuid FROM changed c"
    " JOIN tasks t ON t.task_id = c.task_id"
)
ORIGIN_COLUMNS = "task_id, security_approved_at"
#: Every scored family, as `20261023` queued them, and one member family of each
#: published dataset, so one no run has scored gets its board as a new one does.
QUEUE_FAMILIES = (
    "INSERT INTO score_refresh_queue(task_org, task_name) "
    "SELECT DISTINCT task_org, task_name FROM trial_outcomes UNION "
    "SELECT org, name FROM (SELECT DISTINCT ON (d.dataset_id) t.org, t.name"
    " FROM canonical_dataset_tasks d JOIN tasks t ON t.task_id = d.task_id"
    " ORDER BY d.dataset_id, d.ordinal) AS first_members"
)


def _sibling(name: str) -> dict:
    """The top-level names of an earlier migration in this folder."""
    return run_path(str(Path(__file__).with_name(name)))


def _trials_update_trigger(extra: str) -> None:
    """Re-create the score queue's update trigger on trials, watching `extra` too."""
    families, watched, update_extra = _sibling("20261022_in_transaction_scores.py")[
        "SOURCES"
    ]["trials"]
    argument = families.replace("'", "''")
    op.execute("DROP TRIGGER IF EXISTS score_refresh_update ON trials")
    op.execute(
        "CREATE TRIGGER score_refresh_update AFTER UPDATE ON trials"
        " REFERENCING OLD TABLE AS old_score_rows NEW TABLE AS new_score_rows"
        " FOR EACH STATEMENT EXECUTE FUNCTION queue_score_refresh("
        f"'{argument}', '{watched}{update_extra}{extra}')"
    )


def _board_table(
    name: str, *keys: sa.Column, extra: tuple[sa.Column, ...] = ()
) -> None:
    """A dataset board table: its keys, `extra`, then the columns every board shares."""
    op.create_table(
        name,
        sa.Column("dataset_id", sa.Uuid(), nullable=False),
        *keys,
        *extra,
        sa.Column("trial_ids", ARRAY(sa.Uuid()), nullable=False),
        sa.Column("run_group_ids", ARRAY(sa.Uuid()), nullable=False),
        sa.Column("document", JSONB(), nullable=False),
        sa.Column(
            "computed_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["dataset_id"],
            ["canonical_dataset_publications.dataset_id"],
            name=f"fk_{name}_dataset",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "dataset_id", *(key.name for key in keys), name=op.f(f"pk_{name}")
        ),
    )


def upgrade() -> None:
    """Create the dataset board tables, widen the queue triggers, queue the families."""
    _board_table(
        "analyze_dataset_stats",
        sa.Column("group_id", sa.Uuid(), nullable=False),
        sa.Column("partition_id", sa.Text(), nullable=False),
        extra=(sa.Column("revision", sa.Text(), nullable=True),),
    )
    _board_table("analyze_dataset_judge_stats")
    _sibling("20261023_analyze_group_stats.py")["_tasks_update_trigger"](
        TASK_COLUMNS + PUBLIC_TASK_COLUMNS
    )
    _trials_update_trigger(PUBLIC_TRIAL_COLUMNS)
    argument = ORIGIN_FAMILIES.replace("'", "''")
    # Review (2026-10-27), no INSERT trigger: guard_skill2env_task adds an origin
    # only to a private, unaccepted task, and public_task_clause admits benchmark or
    # accepted listed tasks only, so a new origin never moves a trial out of the pool.
    for event, transition in (
        ("UPDATE", "OLD TABLE AS old_score_rows NEW TABLE AS new_score_rows"),
        ("DELETE", "OLD TABLE AS old_score_rows"),
    ):
        op.execute(
            f"CREATE TRIGGER score_refresh_{event.lower()} AFTER {event}"
            f" ON skill2env_task_origins REFERENCING {transition} FOR EACH STATEMENT"
            f" EXECUTE FUNCTION queue_score_refresh('{argument}', '{ORIGIN_COLUMNS}')"
        )
    # The start-up pass stores each public board and rebuilds each custom one with its
    # run groups' trial lists, which Export reads.
    op.execute(QUEUE_FAMILIES)


def downgrade() -> None:
    """Drop the dataset board tables and restore the queue triggers."""
    for event in ("UPDATE", "DELETE"):
        op.execute(
            f"DROP TRIGGER IF EXISTS score_refresh_{event.lower()}"
            " ON skill2env_task_origins"
        )
    _trials_update_trigger("")
    _sibling("20261023_analyze_group_stats.py")["_tasks_update_trigger"](TASK_COLUMNS)
    op.drop_table("analyze_dataset_judge_stats")
    op.drop_table("analyze_dataset_stats")
