"""Install statement statistics where PostgreSQL preloads the module."""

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
        BEGIN
            IF EXISTS (
                SELECT 1
                FROM pg_settings s,
                     unnest(string_to_array(s.setting, ',')) AS libraries(name)
                WHERE s.name = 'shared_preload_libraries'
                  AND btrim(libraries.name, ' "') = 'pg_stat_statements'
            ) THEN
                CREATE SCHEMA IF NOT EXISTS query_stats;
                CREATE EXTENSION IF NOT EXISTS pg_stat_statements
                    WITH SCHEMA query_stats;
            END IF;
        END
        $$
        """
    )


def downgrade() -> None:
    """Drop the extension and its isolated schema."""
    op.execute("DROP EXTENSION IF EXISTS pg_stat_statements")
    op.execute("DROP SCHEMA IF EXISTS query_stats")
