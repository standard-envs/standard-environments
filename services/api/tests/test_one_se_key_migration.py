"""The one-time rename of saved keys, run against a real migrated database."""

from uuid import uuid4

import sqlalchemy as sa
from alembic import command
from test_migrations import _alembic_config

from ge_api.testing import temporary_migrated_database

BEFORE = "7c1e4a9d2b60"
HEAD = "c4f19a7e2d60"


def _add_user(conn: sa.Connection, user_id: str) -> None:
    """One account row, the only parent a saved key needs."""
    conn.execute(
        sa.text("INSERT INTO users (user_id, role) VALUES (:id, 'contributor')"),
        {"id": user_id},
    )


def _add_key(
    conn: sa.Connection, user_id: str, label: str, *, minute: int, revoked: bool = False
) -> str:
    """One saved key in the shape `register_credential` writes; returns its id."""
    credential_id = str(uuid4())
    conn.execute(
        sa.text(
            "INSERT INTO user_credentials (credential_id, user_id, provider, kind, "
            "label, secret_ref, fingerprint, hint, created_at, revoked_at) VALUES "
            "(:id, :user, 'anthropic', 'api_key', :label, :ref, :print, '…abcd', "
            "make_timestamptz(2026, 11, 5, 10, :minute, 0), "
            "CASE WHEN :revoked THEN now() END)"
        ),
        {
            "id": credential_id,
            "user": user_id,
            "label": label,
            "ref": f"local:{credential_id}",
            "print": credential_id,
            "minute": minute,
            "revoked": revoked,
        },
    )
    return credential_id


def test_live_names_become_valid_and_unique_per_person(database_url):
    """Duplicates get numbers; valid names, revoked rows and other people stay out."""
    with temporary_migrated_database(database_url, purpose="one-se-key") as url:
        config = _alembic_config(url)
        command.downgrade(config, BEFORE)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            with engine.begin() as conn:
                for user in ("alice", "bob"):
                    _add_user(conn, user)
                ids = {
                    "first": _add_key(conn, "alice", "Anthropic 4", minute=1),
                    "second": _add_key(conn, "alice", "Anthropic 4", minute=2),
                    "valid": _add_key(conn, "alice", "anthropic_4_2", minute=0),
                    "symbols": _add_key(conn, "alice", "---", minute=3),
                    "other_person": _add_key(conn, "bob", "Anthropic 4", minute=4),
                    "revoked": _add_key(
                        conn, "alice", "Old Key", minute=5, revoked=True
                    ),
                }

            command.upgrade(config, HEAD)

            with engine.connect() as conn:
                names = {
                    key: conn.scalar(
                        sa.text(
                            "SELECT label FROM user_credentials "
                            "WHERE credential_id = :id"
                        ),
                        {"id": value},
                    )
                    for key, value in ids.items()
                }
        finally:
            engine.dispose()
    assert names == {
        "first": "anthropic_4",
        "second": "anthropic_4_3",
        "valid": "anthropic_4_2",
        "symbols": "key",
        "other_person": "anthropic_4",
        "revoked": "Old Key",
    }


def test_the_downgrade_restores_the_old_table(database_url):
    """A rollback stays possible: the old table returns, and no ask trigger is left
    to write into a table that is gone."""
    with temporary_migrated_database(database_url, purpose="one-se-key-down") as url:
        config = _alembic_config(url)
        command.downgrade(config, BEFORE)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            with engine.connect() as conn:
                tables = set(sa.inspect(conn).get_table_names())
                functions = set(
                    conn.scalars(
                        sa.text(
                            "SELECT proname FROM pg_proc "
                            "WHERE proname LIKE '%gateway_sync%'"
                        )
                    )
                )
        finally:
            engine.dispose()
    assert "gateway_keys" in tables
    assert "se_key_access" not in tables
    assert "gateway_sync_asks" not in tables
    assert functions == set()
