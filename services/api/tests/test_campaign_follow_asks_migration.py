"""The campaign follow ask queue and its wake survive a migration round trip."""

import sqlalchemy as sa
from alembic import command
from test_migrations import _alembic_config

from ge_api.testing import temporary_migrated_database

PARENT = "56b0c2d7e491"
REVISION = "c2f0a5b1d7e3"
TABLE = "campaign_follow_asks"
#: The wake function and the trigger that calls it on each insert.
WAKE = sa.text(
    "SELECT (SELECT count(*) FROM pg_proc WHERE proname = 'wake_campaign_follows'),"
    " (SELECT count(*) FROM pg_trigger WHERE tgname = 'campaign_follow_asks_wake')"
)


def test_campaign_follow_asks_migration_round_trip(database_url: str) -> None:
    """Downgrade drops the queue, its trigger and its function and nothing else, and
    upgrade restores them with the shape the consumer reads."""
    with temporary_migrated_database(database_url, purpose="follow-asks") as url:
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
                assert tuple(connection.execute(WAKE).one()) == (0, 0)
            command.upgrade(config, REVISION)
            with engine.begin() as connection:
                inspector = sa.inspect(connection)
                assert set(inspector.get_table_names()) - {TABLE} == before
                columns = {column["name"] for column in inspector.get_columns(TABLE)}
                assert columns == {"ask_id", "job_ids", "campaign_ids"}
                assert inspector.get_pk_constraint(TABLE)["constrained_columns"] == [
                    "ask_id"
                ]
                assert not inspector.get_foreign_keys(TABLE)
                assert tuple(connection.execute(WAKE).one()) == (1, 1)
        finally:
            engine.dispose()


#: The revision that names each ask's task families.
FAMILIES = "c3a9e4f1b726"


def test_an_ask_written_before_the_families_reads_with_none(database_url: str) -> None:
    """An ask stored before the family arrays existed reads them empty after upgrade,
    and downgrade drops only those two columns."""
    with temporary_migrated_database(database_url, purpose="follow-ask-fams") as url:
        config = _alembic_config(url)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            command.downgrade(config, REVISION)
            with engine.begin() as connection:
                connection.execute(
                    sa.text(
                        f"INSERT INTO {TABLE} (job_ids, campaign_ids)"
                        " VALUES ('{}', '{}')"
                    )
                )
            command.upgrade(config, FAMILIES)
            with engine.connect() as connection:
                row = connection.execute(
                    sa.text(f"SELECT family_orgs, family_names FROM {TABLE}")
                ).one()
                assert tuple(row) == ([], [])
            command.downgrade(config, REVISION)
            with engine.connect() as connection:
                columns = {
                    column["name"]
                    for column in sa.inspect(connection).get_columns(TABLE)
                }
                assert columns == {"ask_id", "job_ids", "campaign_ids"}
        finally:
            engine.dispose()
