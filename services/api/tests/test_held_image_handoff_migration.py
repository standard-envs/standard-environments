"""The held-image handoff queue survives a migration round trip."""

import sqlalchemy as sa
from alembic import command
from test_migrations import _alembic_config

from ge_api.testing import temporary_migrated_database

PARENT = "acc7f3817f7a"
REVISION = "56b0c2d7e491"
TABLE = "held_image_handoff_asks"


def test_held_image_handoff_migration_round_trip(database_url: str) -> None:
    """Upgrade, downgrade and re-upgrade the queue without changing other tables."""
    with temporary_migrated_database(database_url, purpose="held-handoff") as url:
        config = _alembic_config(url)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            # Pinned at its own revision first, so a later migration's tables stay out.
            command.downgrade(config, REVISION)
            with engine.connect() as connection:
                assert sa.inspect(connection).has_table(TABLE)
                before = set(sa.inspect(connection).get_table_names()) - {TABLE}
            command.downgrade(config, PARENT)
            with engine.connect() as connection:
                inspector = sa.inspect(connection)
                assert not inspector.has_table(TABLE)
                assert set(inspector.get_table_names()) == before
            command.upgrade(config, REVISION)
            with engine.begin() as connection:
                inspector = sa.inspect(connection)
                assert set(inspector.get_table_names()) - {TABLE} == before
                columns = {column["name"] for column in inspector.get_columns(TABLE)}
                assert columns == {"ask_id", "deployment", "group_key"}
                assert inspector.get_pk_constraint(TABLE)["constrained_columns"] == [
                    "ask_id"
                ]
                assert not inspector.get_foreign_keys(TABLE)
                indexes = inspector.get_indexes(TABLE)
                assert any(
                    index["column_names"] == ["deployment", "group_key"]
                    and not index["unique"]
                    for index in indexes
                )
                rows = (
                    connection.execute(
                        sa.text(
                            "INSERT INTO held_image_handoff_asks "
                            "(deployment, group_key) "
                            "VALUES ('migration', 'group'), ('migration', 'group') "
                            "RETURNING ask_id"
                        )
                    )
                    .scalars()
                    .all()
                )
                assert len(set(rows)) == 2
        finally:
            engine.dispose()
