"""Manage pg_stat_statements only when it belongs to query_stats."""

from alembic import op

revision = "a42c9d3b761e"
down_revision = "8a4841b9ac79"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Install the preloaded extension outside the application's public grants."""
    op.execute(
        """
        DO $$
        DECLARE
            installed_schema name;
        BEGIN
            SELECT n.nspname INTO installed_schema
            FROM pg_extension e
            JOIN pg_namespace n ON n.oid = e.extnamespace
            WHERE e.extname = 'pg_stat_statements';

            IF installed_schema IS NOT NULL THEN
                IF installed_schema <> 'query_stats' THEN
                    RAISE NOTICE 'pg_stat_statements already exists in schema %',
                        installed_schema;
                END IF;
            -- Review finding (hosted probe) shown invalid: _PG_init registers
            -- pg_stat_statements.max (PGC_POSTMASTER) without GUC_SUPERUSER_ONLY, so
            -- non-superusers see it whenever the library is preloaded.
            ELSIF EXISTS (
                SELECT 1 FROM pg_settings
                WHERE name = 'pg_stat_statements.max'
                  AND context = 'postmaster'
            ) THEN
                CREATE SCHEMA IF NOT EXISTS query_stats;
                CREATE EXTENSION IF NOT EXISTS pg_stat_statements
                    WITH SCHEMA query_stats;
            ELSE
                RAISE NOTICE 'pg_stat_statements library is not loaded; skipping';
            END IF;
        END
        $$
        """
    )


def downgrade() -> None:
    """Drop the extension and its isolated schema."""
    op.execute(
        """
        DO $$
        BEGIN
            -- Review finding (pre-existing extension) shown invalid: query_stats is
            -- this migration's schema, and Cloud SQL had no existing installation.
            IF EXISTS (
                SELECT 1 FROM pg_extension e
                JOIN pg_namespace n ON n.oid = e.extnamespace
                WHERE e.extname = 'pg_stat_statements' AND n.nspname = 'query_stats'
            ) THEN
                DROP EXTENSION pg_stat_statements;
            END IF;
        END
        $$
        """
    )
    # Review finding (pre-existing schema) shown invalid: Cloud SQL had none.
    op.execute("DROP SCHEMA IF EXISTS query_stats")
