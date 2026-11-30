"""Store each stored leaderboard page's keys, matched against a viewer's stored list.

Revision ID: f4b8d2e6a371.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f4b8d2e6a371"
down_revision: str | Sequence[str] | None = "e3a9c7d1f254"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: The rows a board row owns, each dropped with it by the one delete trigger.
OWNED = (
    "analyze_board_parts",
    "analyze_board_cells",
    "analyze_board_trials",
    "analyze_board_configs",
    "analyze_board_keys",
)


# A frozen copy of `services/page_keys.py`, which
# `test_the_database_holds_the_drop_this_module_states` holds equal.
NARROW = """CREATE FUNCTION analyze_page_keys_narrow() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM analyze_page_keys_old_rows) THEN
        RETURN NULL;
    END IF;
    WITH lost AS (
        SELECT DISTINCT t.task_id FROM analyze_page_keys_old_rows o
        JOIN tasks t ON t.task_id = o.task_id),
    want AS MATERIALIZED (
        SELECT w.task_id, w.key
        FROM task_key_rows(ARRAY(SELECT l.task_id FROM lost l)) w),
    page AS (
        SELECT board_id, page_id, task_ids FROM analyze_group_stats
        UNION ALL SELECT board_id, page_id, task_ids FROM analyze_model_stats
        UNION ALL SELECT board_id, page_id, task_ids FROM analyze_dataset_stats
        UNION ALL SELECT board_id, page_id, task_ids FROM analyze_dataset_model_stats),
    asked AS (
        INSERT INTO analyze_page_key_asks (task_id)
        SELECT l.task_id FROM lost l),
    stale AS (
        SELECT k.board_id, k.page_id, k.key FROM analyze_page_keys k
        JOIN page p ON p.board_id = k.board_id AND p.page_id = k.page_id
        WHERE EXISTS (SELECT 1 FROM lost l
            WHERE l.task_id = ANY(p.task_ids) AND NOT EXISTS (
                SELECT 1 FROM want w WHERE w.task_id = l.task_id
                    AND w.key IN ('audience:signed_in', k.key)))
        FOR UPDATE OF k SKIP LOCKED)
    DELETE FROM analyze_page_keys d USING stale s
        WHERE d.board_id = s.board_id AND d.page_id = s.page_id AND d.key = s.key;
    RETURN NULL;
END;
$$"""
NARROW_TRIGGER = """CREATE TRIGGER analyze_page_keys_narrow AFTER DELETE ON task_keys
    REFERENCING OLD TABLE AS analyze_page_keys_old_rows
    FOR EACH STATEMENT EXECUTE FUNCTION analyze_page_keys_narrow()"""
#: The wake an ask's insert sends the worker, on the channel every live change uses.
WAKE = """CREATE FUNCTION wake_analyze_page_key_asks() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_notify('ge_live_changes', 'queue:analyze-page-keys');
    RETURN NULL;
END;
$$"""
WAKE_TRIGGER = """CREATE TRIGGER analyze_page_key_asks_wake
    AFTER INSERT ON analyze_page_key_asks
    FOR EACH ROW EXECUTE FUNCTION wake_analyze_page_key_asks()"""
#: An account's own page and board keys rest on its stored list, so each change to that
#: list asks for the account; a revoked share is such a change and moves no task key.
ACCOUNT = """CREATE FUNCTION ask_analyze_page_keys_account() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO analyze_page_key_asks (user_id) VALUES (NEW.user_id);
    RETURN NULL;
END;
$$"""
ACCOUNT_TRIGGER = """CREATE TRIGGER analyze_page_keys_account
    AFTER UPDATE OF permissions ON users FOR EACH ROW
    WHEN (OLD.permissions IS DISTINCT FROM NEW.permissions)
    EXECUTE FUNCTION ask_analyze_page_keys_account()"""


def _drop(tables: Sequence[str]) -> str:
    """The delete trigger's function: a deleted board row's rows of *tables* go too."""
    deletes = "\n".join(
        f"  DELETE FROM {table} o USING gone WHERE o.board_id = gone.board_id;"
        for table in tables
    )
    return (
        "CREATE OR REPLACE FUNCTION analyze_board_parts_drop() RETURNS trigger\n"
        f"LANGUAGE plpgsql AS $$\nBEGIN\n{deletes}\n  RETURN NULL;\nEND $$"
    )


def upgrade() -> None:
    """Create `analyze_page_keys`, empty (worker start writes every page's keys), its
    ask queue, and the drops a board row's delete and a task's lost key make."""
    op.create_table(
        "analyze_page_keys",
        sa.Column("board_id", sa.Uuid(), primary_key=True),
        sa.Column("page_id", sa.Uuid(), primary_key=True),
        sa.Column("key", sa.Text(), primary_key=True),
    )
    op.create_table(
        "analyze_page_key_asks",
        sa.Column(
            "ask_id", sa.BigInteger(), sa.Identity(always=True), primary_key=True
        ),
        sa.Column("board_id", sa.Uuid()),
        sa.Column("benchmark_id", sa.Uuid()),
        sa.Column("task_id", sa.Uuid()),
        sa.Column("user_id", sa.Text()),
        sa.CheckConstraint(
            "num_nonnulls(board_id, benchmark_id, task_id, user_id) = 1",
            name="one_scope",
        ),
    )
    op.execute(WAKE)
    op.execute(WAKE_TRIGGER)
    op.execute(ACCOUNT)
    op.execute(ACCOUNT_TRIGGER)
    op.execute(_drop((*OWNED, "analyze_page_keys")))
    op.execute(NARROW)
    op.execute(NARROW_TRIGGER)


def downgrade() -> None:
    """Drop `analyze_page_keys`, its asks, its delete trigger line and the task drop."""
    op.execute("DROP TRIGGER analyze_page_keys_narrow ON task_keys")
    op.execute("DROP FUNCTION analyze_page_keys_narrow()")
    op.execute(_drop(OWNED))
    op.execute("DROP TRIGGER analyze_page_keys_account ON users")
    op.execute("DROP FUNCTION ask_analyze_page_keys_account()")
    op.drop_table("analyze_page_key_asks")
    op.execute("DROP FUNCTION wake_analyze_page_key_asks()")
    op.drop_table("analyze_page_keys")
