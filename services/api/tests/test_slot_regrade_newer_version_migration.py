"""The migration that ties a run-group execution to its job alone reruns cleanly."""

import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic import command
from test_migrations import _alembic_config

PATH = (
    Path(__file__).resolve().parents[3]
    / "services/api/migrations/versions/20261127_slot_regrade_newer_version.py"
)


def _migration():
    """Load the revision by path, as the other migration tests do."""
    spec = importlib.util.spec_from_file_location("slot_regrade_newer_version", PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_upgrade_reruns_after_its_validate_stopped_before_the_stamp(
    migrated_database: str,
) -> None:
    """An upgrade that died in its autocommitted VALIDATE, after the key swap committed,
    runs again and validates the key it finds instead of failing on it."""
    migration = _migration()
    config = _alembic_config(migrated_database)
    engine = sa.create_engine(migrated_database.replace("+asyncpg", "+psycopg"))
    keys = sa.text(
        "SELECT conname, convalidated FROM pg_constraint "
        f"WHERE conrelid = '{migration._TABLE}'::regclass AND contype = 'f' "
        "AND conname = ANY(:names)"
    )
    names = [migration._JOB, migration._PINNED]
    try:
        command.downgrade(config, migration.down_revision)
        # What the first run committed before its VALIDATE died: the swap, unvalidated.
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    f"ALTER TABLE {migration._TABLE} ADD CONSTRAINT {migration._JOB} "
                    "FOREIGN KEY (job_id) REFERENCES job_submissions (job_id) "
                    "ON DELETE RESTRICT NOT VALID"
                )
            )
            drop = f"DROP CONSTRAINT {migration._PINNED}"
            connection.execute(sa.text(f"ALTER TABLE {migration._TABLE} {drop}"))
        command.upgrade(config, migration.revision)
        with engine.connect() as connection:
            rows = connection.execute(keys, {"names": names}).tuples()
            found = {name: valid for name, valid in rows}
        assert found == {migration._JOB: True}
    finally:
        command.upgrade(config, "head")
        engine.dispose()
