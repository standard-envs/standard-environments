"""Record the organization each new task and benchmark was made in."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c7e1a94f20d8"
down_revision: str | Sequence[str] | None = "c4e7a2b91f53"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("tasks", "custom_benchmarks")

# A task's versions share one organization. IF NOT FOUND, not COALESCE: an older task
# has none, and its next version must not bring it into one.
FILL_TASK_ORGANIZATION_SQL = """
CREATE FUNCTION fill_task_organization() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    SELECT t.organization_id INTO NEW.organization_id
    FROM tasks t
    WHERE t.org = NEW.org AND t.name = NEW.name
    ORDER BY t.version DESC
    LIMIT 1;
    IF NOT FOUND THEN
        NEW.organization_id := launch_organization(NEW.contributor_id);
    END IF;
    RETURN NEW;
END;
$$
""".strip()

FILL_BENCHMARK_ORGANIZATION_SQL = """
CREATE FUNCTION fill_benchmark_organization() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    NEW.organization_id := launch_organization(NEW.owner_id);
    RETURN NEW;
END;
$$
""".strip()

# A catalog task gets no organization; a fork of one gets its maker's.
TASK_TRIGGER_SQL = """
CREATE TRIGGER trg_tasks_fill_organization
BEFORE INSERT ON tasks FOR EACH ROW
WHEN (NEW.organization_id IS NULL
    AND (NEW.provenance <> 'benchmark_reference'
        OR NEW.forked_from_digest IS NOT NULL))
EXECUTE FUNCTION fill_task_organization()
""".strip()

BENCHMARK_TRIGGER_SQL = """
CREATE TRIGGER trg_custom_benchmarks_fill_organization
BEFORE INSERT ON custom_benchmarks FOR EACH ROW
WHEN (NEW.organization_id IS NULL)
EXECUTE FUNCTION fill_benchmark_organization()
""".strip()


def upgrade() -> None:
    """Add the empty columns, and fill them on every insert from now on."""
    for table in TABLES:
        op.add_column(
            table,
            sa.Column(
                "organization_id",
                sa.Uuid(),
                sa.ForeignKey(
                    "organizations.organization_id",
                    name=op.f(f"fk_{table}_organization_id"),
                    ondelete="RESTRICT",
                ),
                nullable=True,
            ),
        )
    op.execute(FILL_TASK_ORGANIZATION_SQL)
    op.execute(FILL_BENCHMARK_ORGANIZATION_SQL)
    op.execute(TASK_TRIGGER_SQL)
    op.execute(BENCHMARK_TRIGGER_SQL)


def downgrade() -> None:
    """Drop the triggers, their functions and the columns."""
    op.execute(
        "DROP TRIGGER trg_custom_benchmarks_fill_organization ON custom_benchmarks"
    )
    op.execute("DROP TRIGGER trg_tasks_fill_organization ON tasks")
    op.execute("DROP FUNCTION fill_benchmark_organization()")
    op.execute("DROP FUNCTION fill_task_organization()")
    for table in reversed(TABLES):
        op.drop_column(table, "organization_id")
