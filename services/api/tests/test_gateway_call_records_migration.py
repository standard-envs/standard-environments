"""The recording switch and its ask, run against a real migrated database."""

import sqlalchemy as sa
from alembic import command
from test_migrations import _alembic_config

from ge_api.testing import temporary_migrated_database

BEFORE = "3b8e5d1f9a27"
ADD_ANA = "INSERT INTO users (user_id, role) VALUES ('ana', 'contributor')"


def _asks(conn: sa.Connection) -> list[tuple[str, str]]:
    """Every ask waiting for the worker, oldest first."""
    return [
        (row.kind, row.subject)
        for row in conn.execute(
            sa.text("SELECT kind, subject FROM gateway_sync_asks ORDER BY ask_id")
        )
    ]


def test_only_a_change_of_the_switch_asks_the_worker(database_url):
    """Turning it off or on asks once; saving it unchanged, or another column, never."""
    with temporary_migrated_database(database_url, purpose="call-records") as url:
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            with engine.begin() as conn:
                conn.execute(sa.text(ADD_ANA))
                default = conn.scalar(
                    sa.text(
                        "SELECT record_gateway_calls FROM users WHERE user_id = 'ana'"
                    )
                )
                for statement in (
                    "UPDATE users SET record_gateway_calls = true",
                    "UPDATE users SET display_name = 'Ana'",
                    "UPDATE users SET record_gateway_calls = false",
                    "UPDATE users SET record_gateway_calls = false",
                    "UPDATE users SET record_gateway_calls = true",
                ):
                    conn.execute(sa.text(statement))
                asks = _asks(conn)
        finally:
            engine.dispose()

    assert default is True
    assert asks == [("record_switch", "ana"), ("record_switch", "ana")]


def test_the_downgrade_drops_the_switch_and_its_waiting_asks(database_url):
    """A waiting switch ask would break the old kind check, so it goes too."""
    with temporary_migrated_database(database_url, purpose="call-records-down") as url:
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            with engine.begin() as conn:
                conn.execute(sa.text(ADD_ANA))
                conn.execute(sa.text("UPDATE users SET record_gateway_calls = false"))
            command.downgrade(_alembic_config(url), BEFORE)
            with engine.connect() as conn:
                columns = {c["name"] for c in sa.inspect(conn).get_columns("users")}
                tables = set(sa.inspect(conn).get_table_names())
                asks = _asks(conn)
                trigger = conn.scalar(
                    sa.text(
                        "SELECT count(*) FROM pg_proc "
                        "WHERE proname = 'gateway_sync_record_switch'"
                    )
                )
        finally:
            engine.dispose()

    assert "record_gateway_calls" not in columns
    assert "gateway_call_records" not in tables
    assert asks == []
    assert trigger == 0
