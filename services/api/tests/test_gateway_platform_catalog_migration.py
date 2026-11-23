"""Gateway catalog isolation upgrades without interrupting the old public writer."""

import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic import command
from alembic.script import ScriptDirectory
from test_migrations import _alembic_config

from ge_api.testing import temporary_migrated_database


def test_gateway_catalog_migration_preserves_old_rows_and_writer(database_url) -> None:
    """Upgrade and downgrade retain old rows; separate gateways can both write."""
    path = (
        Path(__file__).resolve().parents[3]
        / "services/api/migrations/versions/20261121_gateway_platform_catalogs.py"
    )
    spec = importlib.util.spec_from_file_location("gateway_platform_migration", path)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    with temporary_migrated_database(
        database_url, purpose="gateway-catalog-scope"
    ) as url:
        config = _alembic_config(url)
        script = ScriptDirectory.from_config(config)
        assert len(script.get_heads()) == 1
        assert migration.revision in {rev.revision for rev in script.walk_revisions()}
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            command.downgrade(config, migration.down_revision)
            with engine.begin() as conn:
                conn.execute(
                    sa.text("""
                    INSERT INTO platform_catalogs
                        (provider_id, endpoint, models, observed_at)
                    VALUES ('openrouter', 'public', '[]'::jsonb, now()),
                           ('deepseek', 'platform-gateway', '[]'::jsonb, now())
                """)
                )
            command.upgrade(config, migration.revision)
            with engine.begin() as conn:
                conn.execute(
                    sa.text("""
                    INSERT INTO platform_catalogs
                        (provider_id, endpoint, models, observed_at)
                    VALUES ('deepseek', 'old-writer', '[]'::jsonb, now())
                    ON CONFLICT (provider_id) DO UPDATE SET endpoint = EXCLUDED.endpoint
                """)
                )
                conn.execute(
                    sa.text("""
                    INSERT INTO gateway_platform_catalogs
                        (gateway_id, provider_id, models, observed_at)
                    VALUES ('gateway-a', 'deepseek', '[]'::jsonb, now()),
                           ('gateway-b', 'deepseek', '[]'::jsonb, now())
                """)
                )
                assert (
                    conn.scalar(
                        sa.text("SELECT count(*) FROM gateway_platform_catalogs")
                    )
                    == 2
                )
            command.downgrade(config, migration.down_revision)
            with engine.connect() as conn:
                assert (
                    conn.scalar(
                        sa.text("SELECT to_regclass('gateway_platform_catalogs')")
                    )
                    is None
                )
                assert dict(
                    conn.execute(
                        sa.text(
                            "SELECT provider_id, endpoint FROM platform_catalogs "
                            "ORDER BY provider_id"
                        )
                    ).all()
                ) == {"deepseek": "old-writer", "openrouter": "public"}
            command.upgrade(config, migration.revision)
        finally:
            engine.dispose()
