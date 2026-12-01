"""The confirmed server kind: backfilled from identified kinds, gone on rollback."""

import sqlalchemy as sa
from alembic import command
from length_checks_migration_support import _engine
from test_migrations import _alembic_config

from ge_api.testing import temporary_migrated_database

BEFORE = "f4b8d2e6a371"
CONFIRMED = "e1b6d3a9c704"


def _store(engine: sa.engine.Engine, kinds: dict[str, str | None]) -> None:
    """Store one owner and a public endpoint per label holding that server kind."""
    with engine.begin() as connection:
        connection.execute(
            sa.text(
                "INSERT INTO users (user_id, role, display_name) "
                "VALUES ('confirmed-owner', 'contributor', 'owner')"
            )
        )
        for label, kind in kinds.items():
            connection.execute(
                sa.text(
                    "INSERT INTO model_endpoints (endpoint_id, user_id, label, access, "
                    "public_url, status, server_kind) VALUES (gen_random_uuid(), "
                    "'confirmed-owner', :label, 'public_url', 'https://s.test', "
                    "'connected', CAST(:kind AS server_kind))"
                ),
                {"label": label, "kind": kind},
            )


def test_only_a_positively_identified_kind_is_backfilled_and_a_rollback_drops_it(
    database_url: str,
) -> None:
    """A stored llama.cpp or Studio endpoint is confirmed as such; a generic or
    never-probed one is not, and the downgrade removes the column."""
    with temporary_migrated_database(database_url, purpose="confirmed-kind") as url:
        config = _alembic_config(url)
        engine = _engine(url)
        try:
            command.downgrade(config, BEFORE)
            _store(
                engine,
                {
                    "llama": "llamacpp",
                    "studio": "unsloth_studio",
                    "generic": "openai_compatible",
                    "new": None,
                },
            )

            command.upgrade(config, CONFIRMED)

            with engine.begin() as connection:
                rows = dict(
                    connection.execute(
                        sa.text(
                            "SELECT label, confirmed_server_kind FROM model_endpoints"
                        )
                    ).all()
                )
            assert rows == {
                "llama": "llamacpp",
                "studio": "unsloth_studio",
                "generic": None,
                "new": None,
            }
            command.downgrade(config, BEFORE)
            with engine.begin() as connection:
                names = connection.scalars(
                    sa.text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name = 'model_endpoints'"
                    )
                ).all()
            assert "confirmed_server_kind" not in names
        finally:
            engine.dispose()
