"""The recording switch and its ask, run against a real migrated database."""

import pytest
import sqlalchemy as sa
from alembic import command
from test_migrations import _alembic_config

from ge_api.testing import temporary_migrated_database

BEFORE = "7e2c9b41d5a3"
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


BEFORE_TRACE_FIELDS = "1c7f0a59e8b4"
TRACE_FIELD_COLUMNS = {
    "se_key_prefix",
    "trace_id",
    "traceparent",
    "error_code",
    "first_token_at",
    "ended_at",
    "cache_read_tokens",
    "cache_write_tokens",
}


def test_the_trace_fields_migration_round_trips_and_indexes_se_key_calls(database_url):
    """The trace-field columns and partial SE-key index upgrade cleanly, survive
    nullable rows, and drop cleanly on downgrade without losing existing records."""
    with temporary_migrated_database(database_url, purpose="call-record-fields") as url:
        config = _alembic_config(url)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            with engine.begin() as conn:
                columns = {
                    c["name"]
                    for c in sa.inspect(conn).get_columns("gateway_call_records")
                }
                indexes = {
                    idx["name"]: idx
                    for idx in sa.inspect(conn).get_indexes("gateway_call_records")
                }
                conn.execute(
                    sa.text(
                        "INSERT INTO gateway_call_records "
                        "(object_name, call_id, user_id, key_kind, status, "
                        "se_key_prefix, trace_id, cache_read_tokens) VALUES "
                        "('users/u/se.json.gz', 'c1', 'u', 'se', 'success', "
                        "'fdf8c44318fa', 't-1', 12), "
                        "('users/u/job.json.gz', 'c2', 'u', 'job', 'success', "
                        "NULL, NULL, NULL)"
                    )
                )
            assert columns >= TRACE_FIELD_COLUMNS
            se_idx = indexes["ix_gateway_call_records_user_se_key_started"]
            assert se_idx["column_names"] == ["user_id", "se_key_prefix", "started_at"]
            assert "se_key_prefix IS NOT NULL" in (
                (se_idx.get("dialect_options") or {}).get("postgresql_where") or ""
            )

            command.downgrade(config, BEFORE_TRACE_FIELDS)
            with engine.connect() as conn:
                down_cols = {
                    c["name"]
                    for c in sa.inspect(conn).get_columns("gateway_call_records")
                }
                down_indexes = {
                    idx["name"]
                    for idx in sa.inspect(conn).get_indexes("gateway_call_records")
                }
                kept = conn.scalar(sa.text("SELECT count(*) FROM gateway_call_records"))
            assert TRACE_FIELD_COLUMNS.isdisjoint(down_cols)
            assert "ix_gateway_call_records_user_se_key_started" not in down_indexes
            assert kept == 2

            command.upgrade(config, "head")
            with engine.connect() as conn:
                up_cols = {
                    c["name"]
                    for c in sa.inspect(conn).get_columns("gateway_call_records")
                }
            assert up_cols >= TRACE_FIELD_COLUMNS
        finally:
            engine.dispose()


def test_the_trace_fields_migration_recovers_an_invalid_concurrent_index(
    database_url: str,
) -> None:
    """An interrupted concurrent build leaving an invalid same-named index (after the
    nullable columns already committed) is dropped and rebuilt valid on retry."""
    with temporary_migrated_database(database_url, purpose="call-record-retry") as url:
        config = _alembic_config(url)
        command.downgrade(config, BEFORE_TRACE_FIELDS)
        engine = sa.create_engine(
            url.replace("+asyncpg", "+psycopg"), isolation_level="AUTOCOMMIT"
        )
        try:
            with engine.connect() as conn:
                conn.execute(
                    sa.text(
                        "ALTER TABLE gateway_call_records ADD COLUMN se_key_prefix TEXT"
                    )
                )
                conn.execute(
                    sa.text(
                        "INSERT INTO gateway_call_records "
                        "(object_name, call_id, user_id, key_kind, status, "
                        "se_key_prefix) VALUES "
                        "('users/u/1.json.gz', 'c1', 'u', 'se', 'success', "
                        "'fdf8c44318fa'), "
                        "('users/u/2.json.gz', 'c2', 'u', 'se', 'success', "
                        "'fdf8c44318fa')"
                    )
                )
                with pytest.raises(sa.exc.IntegrityError):
                    conn.execute(
                        sa.text(
                            "CREATE UNIQUE INDEX CONCURRENTLY "
                            "ix_gateway_call_records_user_se_key_started "
                            "ON gateway_call_records (user_id)"
                        )
                    )
                assert (
                    conn.scalar(
                        sa.text(
                            "SELECT indisvalid FROM pg_index WHERE indexrelid = "
                            "'ix_gateway_call_records_user_se_key_started'::regclass"
                        )
                    )
                    is False
                )

            command.upgrade(config, "head")
            with engine.connect() as conn:
                valid, definition = conn.execute(
                    sa.text(
                        "SELECT indisvalid, pg_get_indexdef(indexrelid) FROM pg_index "
                        "WHERE indexrelid = "
                        "'ix_gateway_call_records_user_se_key_started'::regclass"
                    )
                ).one()
            assert valid is True
            assert "user_id, se_key_prefix, started_at" in definition
            assert "se_key_prefix IS NOT NULL" in definition
        finally:
            engine.dispose()
