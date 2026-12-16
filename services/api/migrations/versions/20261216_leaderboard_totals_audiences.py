"""Store each custom benchmark's reader answer manifest, and count its owner's totals
writes in a trigger so a manifest knows the owner rows it stands on (STA-878b)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision: str = "2af575335cb5"
down_revision: str | Sequence[str] | None = "868a9c4e2d1f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Frozen here, not imported, so later edits elsewhere cannot change what this installs.
# A trigger counts, not the writer, so an older pod's or rollback's owner write counts.
COUNT_OWNER_WRITES_SQL = """
CREATE OR REPLACE FUNCTION raise_benchmark_owner_generation()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF TG_OP IN ('INSERT', 'UPDATE') THEN
        INSERT INTO leaderboard_totals_audiences AS a
            (benchmark_id, audience, generation)
        SELECT DISTINCT owner_id, '', 1
        FROM new_rows
        WHERE owner_kind = 'benchmark' AND creator = ''
        ORDER BY owner_id
        ON CONFLICT (benchmark_id, audience)
        DO UPDATE SET generation = a.generation + 1, updated_at = now();
    END IF;
    IF TG_OP IN ('DELETE', 'UPDATE') THEN
        INSERT INTO leaderboard_totals_audiences AS a
            (benchmark_id, audience, generation)
        SELECT DISTINCT owner_id, '', 1
        FROM old_rows
        WHERE owner_kind = 'benchmark' AND creator = ''
        ORDER BY owner_id
        ON CONFLICT (benchmark_id, audience)
        DO UPDATE SET generation = a.generation + 1, updated_at = now();
    END IF;
    RETURN NULL;
END;
$$;

CREATE OR REPLACE TRIGGER trg_leaderboard_task_totals_owner_insert
AFTER INSERT ON leaderboard_task_totals
REFERENCING NEW TABLE AS new_rows
FOR EACH STATEMENT
EXECUTE FUNCTION raise_benchmark_owner_generation();

CREATE OR REPLACE TRIGGER trg_leaderboard_task_totals_owner_delete
AFTER DELETE ON leaderboard_task_totals
REFERENCING OLD TABLE AS old_rows
FOR EACH STATEMENT
EXECUTE FUNCTION raise_benchmark_owner_generation();

CREATE OR REPLACE TRIGGER trg_leaderboard_task_totals_owner_update
AFTER UPDATE ON leaderboard_task_totals
REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows
FOR EACH STATEMENT
EXECUTE FUNCTION raise_benchmark_owner_generation();
"""

# A truncate names no rows, so every manifest goes and the start pass stores them again.
DROP_ON_TRUNCATE_SQL = """
CREATE OR REPLACE FUNCTION drop_truncated_totals_audiences()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    DELETE FROM leaderboard_totals_audiences;
    RETURN NULL;
END;
$$;

CREATE OR REPLACE TRIGGER trg_leaderboard_task_totals_owner_truncate
AFTER TRUNCATE ON leaderboard_task_totals
FOR EACH STATEMENT
EXECUTE FUNCTION drop_truncated_totals_audiences();
"""


def upgrade() -> None:
    """Create the audience table, with no FK as the totals keep none, and the triggers
    that raise a benchmark owner's generation on each write path to its totals rows."""
    op.create_table(
        "leaderboard_totals_audiences",
        sa.Column("benchmark_id", sa.Uuid(), nullable=False),
        sa.Column("audience", sa.Text(), nullable=False),
        sa.Column("generation", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column(
            "base_generation", sa.BigInteger(), nullable=False, server_default="0"
        ),
        sa.Column("families", ARRAY(sa.Text()), nullable=False, server_default="{}"),
        sa.Column(
            "replaced_keys", ARRAY(sa.Text()), nullable=False, server_default="{}"
        ),
        sa.Column(
            "replaced_rows", ARRAY(sa.Integer()), nullable=False, server_default="{}"
        ),
        sa.Column(
            "writer_version", sa.SmallInteger(), nullable=False, server_default="0"
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint(
            "benchmark_id", "audience", name=op.f("pk_leaderboard_totals_audiences")
        ),
    )
    op.execute(COUNT_OWNER_WRITES_SQL)
    op.execute(DROP_ON_TRUNCATE_SQL)


def downgrade() -> None:
    """Drop the triggers, their functions and the audience table."""
    for event in ("insert", "delete", "update", "truncate"):
        op.execute(
            f"DROP TRIGGER IF EXISTS trg_leaderboard_task_totals_owner_{event} "
            "ON leaderboard_task_totals"
        )
    op.execute("DROP FUNCTION IF EXISTS raise_benchmark_owner_generation()")
    op.execute("DROP FUNCTION IF EXISTS drop_truncated_totals_audiences()")
    op.drop_table("leaderboard_totals_audiences")
