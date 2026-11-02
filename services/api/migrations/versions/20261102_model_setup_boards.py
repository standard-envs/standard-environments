"""Store each model setup's page and board on the stored-page path, as Standard's are.

A benchmark's setups land in `analyze_model_stats`, a dataset's (shared or personal)
in `analyze_dataset_model_stats`; the setup's own prepared page columns go. The stored
page flag triggers keep these rows' `scores_updating` and `scores_stale` current too.
"""

from pathlib import Path
from runpy import run_path

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, JSONB

revision = "b8c2d4e6f1a3"
down_revision = "c9a13826478a"
branch_labels = None
depends_on = None

#: The flag triggers' functions as 20261030 left them, which this release extends.
_EARLIER = run_path(
    str(Path(__file__).with_name("20261030_stored_flag_follows_mark.py"))
)
#: Every table holding a stored leaderboard page, whose flags the triggers keep.
_STORED_PAGES = (
    "analyze_group_stats",
    "analyze_model_stats",
    "analyze_dataset_model_stats",
)
#: Each new table and its owner column, table and key.
_TABLES = {
    "analyze_model_stats": ("benchmark_id", "custom_benchmarks", "benchmark_id"),
    "analyze_dataset_model_stats": (
        "dataset_id",
        "canonical_dataset_publications",
        "dataset_id",
    ),
}


def _flag_functions(tables: tuple[str, ...]) -> tuple[str, str]:
    """The queue and mark flag trigger functions, updating each of *tables*."""
    queued, marked, stale = _EARLIER["QUEUED"], _EARLIER["MARKED"], _EARLIER["STALE"]
    updating = f"{queued} OR {marked}"
    queue = "\n".join(
        f""" UPDATE {table} g SET scores_updating = {updating}, scores_stale = {stale}
 WHERE g.task_ids && ARRAY(SELECT task_id FROM tasks WHERE tasks.org = v_org
   AND tasks.name = v_name)
  AND (g.scores_updating, g.scores_stale) IS DISTINCT FROM ({updating}, {stale});"""
        for table in tables
    )
    mark = "\n".join(
        f""" UPDATE {table} g SET scores_updating = {updating}
 WHERE g.board_id = v_board AND g.scores_updating IS DISTINCT FROM ({updating});"""
        for table in tables
    )
    return (
        f"""CREATE OR REPLACE FUNCTION refresh_stored_page_flags() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE v_org text; v_name text;
BEGIN
 IF TG_OP = 'DELETE' THEN v_org := OLD.task_org; v_name := OLD.task_name;
 ELSE v_org := NEW.task_org; v_name := NEW.task_name; END IF;
{queue}
 RETURN NULL;
END $$;""",
        f"""CREATE OR REPLACE FUNCTION refresh_stored_page_mark_flag() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE v_board uuid;
BEGIN
 IF TG_OP = 'DELETE' THEN v_board := OLD.board_id;
 ELSE v_board := NEW.board_id; END IF;
{mark}
 RETURN NULL;
END $$;""",
    )


def upgrade() -> None:
    """Create both tables with the parts-drop trigger, extend the flag triggers to
    them, then drop the setup's page."""
    for table, (column, owner, key) in _TABLES.items():
        op.create_table(
            table,
            sa.Column("settings_id", sa.Uuid(), nullable=False),
            sa.Column(column, sa.Uuid(), nullable=False),
            sa.Column(
                "board_id",
                sa.Uuid(),
                server_default=sa.text("gen_random_uuid()"),
                nullable=False,
            ),
            sa.Column("trial_ids", ARRAY(sa.Uuid()), nullable=False),
            sa.Column("run_group_ids", ARRAY(sa.Uuid()), nullable=False),
            sa.Column(
                "computed_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.Column("page", JSONB(), nullable=True),
            sa.Column("task_ids", ARRAY(sa.Uuid()), nullable=True),
            sa.Column("named_run_group_ids", ARRAY(sa.Uuid()), nullable=True),
            sa.Column("page_trial_ids", ARRAY(sa.Uuid()), nullable=True),
            sa.Column("page_id", sa.Uuid(), nullable=True),
            sa.Column("page_orders", JSONB(), nullable=True),
            sa.Column(
                "scores_updating",
                sa.Boolean(),
                server_default=sa.false(),
                nullable=False,
            ),
            sa.Column(
                "scores_stale", sa.Boolean(), server_default=sa.false(), nullable=False
            ),
            sa.PrimaryKeyConstraint("settings_id", name=f"pk_{table}"),
            sa.ForeignKeyConstraint(
                ["settings_id"],
                ["leaderboard_model_settings.id"],
                ondelete="CASCADE",
                name=f"fk_{table}_settings_id",
            ),
            sa.ForeignKeyConstraint(
                [column],
                [f"{owner}.{key}"],
                ondelete="CASCADE",
                name=f"fk_{table}_{column}",
            ),
            sa.UniqueConstraint("board_id", name=f"uq_{table}_board_id"),
        )
        op.create_index(f"ix_{table}_{column}", table, [column])
        op.create_index(f"ix_{table}_page_id", table, ["page_id"])
        op.execute(
            f"CREATE TRIGGER analyze_board_parts_drop AFTER DELETE ON {table} "
            "REFERENCING OLD TABLE AS gone FOR EACH STATEMENT "
            "EXECUTE FUNCTION analyze_board_parts_drop()"
        )
    for function in _flag_functions(_STORED_PAGES):
        op.execute(function)
    # Review finding (old pods read these until the deploy swap) stands as the owner's
    # call: a change ships its column drops in its own PR, and the page they held is
    # derived, so a model-group read in that window fails until the new release serves.
    op.drop_column("leaderboard_model_settings", "aggregate_page")
    op.drop_column("leaderboard_model_settings", "aggregate_fingerprint")
    # No setup has a stored row yet, so none is built; the worker's backfill marks it.
    op.execute("UPDATE leaderboard_model_settings SET computed_at = NULL")


def downgrade() -> None:
    """Restore the setup's page columns empty and the flag triggers' earlier functions,
    and drop both tables and their parts."""
    op.execute(_EARLIER["QUEUE_FLAGS"])
    op.execute(_EARLIER["MARK_FLAGS"])
    op.add_column(
        "leaderboard_model_settings",
        sa.Column("aggregate_fingerprint", sa.Text(), nullable=True),
    )
    op.add_column(
        "leaderboard_model_settings",
        sa.Column("aggregate_page", JSONB(), nullable=True),
    )
    # An empty page with its setup marked, so the older release prepares it again.
    op.execute("UPDATE leaderboard_model_settings SET dirty = kind != 'custom'")
    for table in _TABLES:
        # The delete fires the trigger, which removes the rows' parts; a drop does not.
        op.execute(f"DELETE FROM {table}")
        op.drop_table(table)
