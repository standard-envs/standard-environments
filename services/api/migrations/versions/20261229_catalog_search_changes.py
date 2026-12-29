"""Keep each catalog change until an index build holds it (STA-1573)."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.types import UserDefinedType

revision = "c4e81f6a27d9"
down_revision = "a9e4c2d17b03"
branch_labels = None
depends_on = None

#: Live and published, as `20261129_catalog_search_community` has it.
_LIVE = "visibility = 'public' AND archived_at IS NULL AND deletion_started_at IS NULL"
#: One row per transaction, so two catalog writers never wait on each other.
_MARK = """INSERT INTO catalog_search_changes (txid)
        VALUES (pg_current_xact_id()) ON CONFLICT DO NOTHING;
        """
_NOTICE = "PERFORM pg_notify('catalog_search_changed', '');"

_ANY_CHANGE = """
CREATE OR REPLACE FUNCTION notify_catalog_search_changed() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    {announce}
    RETURN NULL;
END;
$$;
"""
_ROW_NAMING_A_TASK = f"""
CREATE OR REPLACE FUNCTION notify_catalog_search_row_changed() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM tasks
        WHERE task_id IN (OLD.task_id, NEW.task_id) AND visibility = 'benchmark'
    )
    OR EXISTS (
        SELECT 1 FROM custom_benchmark_tasks member
        JOIN custom_benchmarks benchmark USING (benchmark_id)
        WHERE member.task_id IN (OLD.task_id, NEW.task_id) AND benchmark.{_LIVE}
    ) THEN
        {{announce}}
    END IF;
    RETURN NULL;
END;
$$;
"""
_COMMUNITY_MEMBER = f"""
CREATE OR REPLACE FUNCTION notify_catalog_search_member_changed() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM custom_benchmarks
        WHERE benchmark_id IN (OLD.benchmark_id, NEW.benchmark_id) AND {_LIVE}
    ) THEN
        {{announce}}
    END IF;
    RETURN NULL;
END;
$$;
"""
_FUNCTIONS = (_ANY_CHANGE, _ROW_NAMING_A_TASK, _COMMUNITY_MEMBER)


class _Xid8(UserDefinedType[int]):
    """PostgreSQL 64-bit transaction id (`xid8`), matching `pg_current_xact_id()`."""

    cache_ok = True

    def get_col_spec(self, **_: object) -> str:
        """Render the native PostgreSQL `xid8` type name."""
        return "xid8"


def upgrade() -> None:
    """Add the marks and the builder, then mark wherever a notice is sent."""
    op.create_table(
        "catalog_search_changes",
        sa.Column(
            "txid",
            _Xid8(),
            primary_key=True,
            server_default=sa.text("pg_current_xact_id()"),
        ),
    )
    op.add_column("catalog_search_indexes", sa.Column("builder", sa.Text()))
    for function in _FUNCTIONS:
        op.execute(function.format(announce=_MARK + _NOTICE))


def downgrade() -> None:
    """Send the notice alone again, then drop the builder and the marks."""
    for function in _FUNCTIONS:
        op.execute(function.format(announce=_NOTICE))
    op.drop_column("catalog_search_indexes", "builder")
    op.drop_table("catalog_search_changes")
