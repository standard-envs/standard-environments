"""Store whether a dataset creator's private-family totals are synced so folds read
one row instead of scanning trials (STA-326). Revision ID: a4d9e2f7c1b8."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a4d9e2f7c1b8"
down_revision: str | Sequence[str] | None = "e3b7a9d41c20"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DROP_STATE_ON_GROUP_DELETE_SQL = """
CREATE OR REPLACE FUNCTION drop_gone_creator_totals_state()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM leaderboard_groups
        WHERE dataset_id = OLD.dataset_id
          AND kind = 'custom'
          AND created_by = OLD.created_by
    ) AND NOT EXISTS (
        SELECT 1 FROM leaderboard_model_settings
        WHERE dataset_id = OLD.dataset_id
          AND kind = 'custom'
          AND created_by = OLD.created_by
    ) THEN
        DELETE FROM leaderboard_totals_creators
        WHERE dataset_id = OLD.dataset_id
          AND creator = OLD.created_by;
    END IF;
    RETURN NULL;
END;
$$;

CREATE TRIGGER trg_leaderboard_groups_drop_creator_state
AFTER DELETE ON leaderboard_groups
FOR EACH ROW
WHEN (OLD.dataset_id IS NOT NULL AND OLD.kind = 'custom' AND OLD.created_by IS NOT NULL)
EXECUTE FUNCTION drop_gone_creator_totals_state();

CREATE TRIGGER trg_leaderboard_model_settings_drop_creator_state
AFTER DELETE ON leaderboard_model_settings
FOR EACH ROW
WHEN (OLD.dataset_id IS NOT NULL AND OLD.kind = 'custom' AND OLD.created_by IS NOT NULL)
EXECUTE FUNCTION drop_gone_creator_totals_state();
"""

DROP_STATE_ON_TOTALS_DELETE_SQL = """
CREATE OR REPLACE FUNCTION drop_deleted_creator_totals_state()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    DELETE FROM leaderboard_totals_creators AS c
    USING (
        SELECT DISTINCT owner_id, creator
        FROM deleted
        WHERE owner_kind = 'dataset' AND creator <> ''
    ) AS gone
    WHERE c.dataset_id = gone.owner_id
      AND c.creator = gone.creator;
    RETURN NULL;
END;
$$;

CREATE TRIGGER trg_leaderboard_task_totals_drop_creator_state
AFTER DELETE ON leaderboard_task_totals
REFERENCING OLD TABLE AS deleted
FOR EACH STATEMENT
EXECUTE FUNCTION drop_deleted_creator_totals_state();
"""


def upgrade() -> None:
    """Create the creator state table and DB triggers so older pods during rollout
    cannot leave surviving state rows after deleting groups or totals."""
    op.create_table(
        "leaderboard_totals_creators",
        sa.Column("dataset_id", sa.Uuid(), nullable=False),
        sa.Column("creator", sa.Text(), nullable=False),
        sa.Column(
            "writer_version", sa.SmallInteger(), nullable=False, server_default="1"
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint(
            "dataset_id",
            "creator",
            name=op.f("pk_leaderboard_totals_creators"),
        ),
    )
    op.execute(DROP_STATE_ON_GROUP_DELETE_SQL)
    op.execute(DROP_STATE_ON_TOTALS_DELETE_SQL)


def downgrade() -> None:
    """Drop the invalidation triggers, functions, and creator state table."""
    op.execute(
        "DROP TRIGGER IF EXISTS trg_leaderboard_task_totals_drop_creator_state "
        "ON leaderboard_task_totals"
    )
    op.execute("DROP FUNCTION IF EXISTS drop_deleted_creator_totals_state()")
    op.execute(
        "DROP TRIGGER IF EXISTS trg_leaderboard_model_settings_drop_creator_state "
        "ON leaderboard_model_settings"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_leaderboard_groups_drop_creator_state "
        "ON leaderboard_groups"
    )
    op.execute("DROP FUNCTION IF EXISTS drop_gone_creator_totals_state()")
    op.drop_table("leaderboard_totals_creators")
