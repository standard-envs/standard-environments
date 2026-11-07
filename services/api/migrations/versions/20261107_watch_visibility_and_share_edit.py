"""Authorization hints also fire when a benchmark is published or unpublished and when
a task share's edit right changes: both change who may keep reading an open stream."""

from alembic import op

revision = "7b2e9c41a5d8"
down_revision = "5cf673671c48"
branch_labels = None
depends_on = None

#: (table, columns before, columns after) of a `task_qa_auth_update` trigger row in
#: migration 51d4f9a07c32's AUTH_TABLES; the trigger function is unchanged.
WATCHED = (
    (
        "custom_benchmarks",
        ("owner_id", "archived_at", "deletion_started_at"),
        ("owner_id", "archived_at", "deletion_started_at", "visibility"),
    ),
    (
        "task_shares",
        ("task_id", "user_id"),
        ("task_id", "user_id", "can_edit"),
    ),
)


def _different(columns: tuple[str, ...]) -> str:
    """Compare only fields whose changes affect commands or authorization."""
    old = ", ".join(f"OLD.{name}" for name in columns)
    new = ", ".join(f"NEW.{name}" for name in columns)
    return f"ROW({old}) IS DISTINCT FROM ROW({new})"


def _watch(table: str, columns: tuple[str, ...]) -> None:
    """Recreate the table's update trigger over *columns*."""
    op.execute(f"DROP TRIGGER task_qa_auth_update ON {table}")
    op.execute(f"""
CREATE TRIGGER task_qa_auth_update AFTER UPDATE ON {table}
FOR EACH ROW WHEN ({_different(columns)}) EXECUTE FUNCTION task_qa_auth_{table}();
""")


def upgrade() -> None:
    """Watch the added columns."""
    for table, _before, after in WATCHED:
        _watch(table, after)


def downgrade() -> None:
    """Watch the columns it watched before."""
    for table, before, _after in WATCHED:
        _watch(table, before)
