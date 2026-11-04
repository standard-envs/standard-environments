"""Store each Analyze board's configurations, counted trials and per-task cells."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision = "738f52e4241a"
down_revision = "2ff04b34923b"
branch_labels = None
depends_on = None

#: The rows a board row owns, dropped with it by the trigger that drops its parts.
OWNED = ("analyze_board_configs", "analyze_board_trials", "analyze_board_cells")

DROP_ALL = """
CREATE OR REPLACE FUNCTION analyze_board_parts_drop() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  DELETE FROM analyze_board_parts p USING gone WHERE p.board_id = gone.board_id;
  DELETE FROM analyze_board_cells c USING gone WHERE c.board_id = gone.board_id;
  DELETE FROM analyze_board_trials t USING gone WHERE t.board_id = gone.board_id;
  DELETE FROM analyze_board_configs k USING gone WHERE k.board_id = gone.board_id;
  RETURN NULL;
END $$
"""

DROP_PARTS = """
CREATE OR REPLACE FUNCTION analyze_board_parts_drop() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  DELETE FROM analyze_board_parts p USING gone WHERE p.board_id = gone.board_id;
  RETURN NULL;
END $$
"""


def upgrade() -> None:
    """Create the three tables and make a board row's delete drop their rows too."""
    op.create_table(
        "analyze_board_configs",
        sa.Column("board_id", sa.Uuid(), nullable=False),
        sa.Column("config_key", sa.Text(), nullable=False),
        sa.Column("digests", ARRAY(sa.Text()), nullable=False),
        sa.Column("complete", sa.Boolean(), nullable=False),
        sa.Column("compared", sa.Boolean(), nullable=False),
        sa.Column("covered_tasks", sa.Integer(), nullable=False),
        sa.Column("task_count", sa.Integer(), nullable=False),
        sa.Column(
            "computed_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint(
            "board_id", "config_key", name="pk_analyze_board_configs"
        ),
    )
    op.create_table(
        "analyze_board_trials",
        sa.Column("board_id", sa.Uuid(), nullable=False),
        sa.Column("config_key", sa.Text(), nullable=False),
        sa.Column("trial_id", sa.Uuid(), nullable=False),
        sa.Column("task_org", sa.Text(), nullable=False),
        sa.Column("task_name", sa.Text(), nullable=False),
        sa.Column("run_group_id", sa.Uuid(), nullable=True),
        sa.Column("job_id", sa.Uuid(), nullable=True),
        sa.Column("attempt", sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(
            ["trial_id"],
            ["trials.trial_id"],
            name="fk_analyze_board_trials_trial_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "board_id", "config_key", "trial_id", name="pk_analyze_board_trials"
        ),
    )
    op.create_index(
        "ix_analyze_board_trials_task",
        "analyze_board_trials",
        ["board_id", "task_org", "task_name"],
    )
    op.create_index(
        "ix_analyze_board_trials_trial", "analyze_board_trials", ["trial_id"]
    )
    op.create_table(
        "analyze_board_cells",
        sa.Column("board_id", sa.Uuid(), nullable=False),
        sa.Column("config_key", sa.Text(), nullable=False),
        sa.Column("task", sa.Text(), nullable=False),
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("n", sa.Integer(), nullable=False),
        sa.Column("mean", sa.Float(), nullable=True),
        sa.Column("sd", sa.Float(), nullable=True),
        sa.Column("lo", sa.Float(), nullable=True),
        sa.Column("hi", sa.Float(), nullable=True),
        sa.PrimaryKeyConstraint(
            "board_id", "config_key", "task", "key", name="pk_analyze_board_cells"
        ),
    )
    op.execute(DROP_ALL)


def downgrade() -> None:
    """Drop the three tables and the trigger's reach into them."""
    op.execute(DROP_PARTS)
    for table in reversed(OWNED):
        op.drop_table(table)
