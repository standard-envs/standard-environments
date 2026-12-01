"""The unvouched mark: set on legacy generic rows only, cleared on rollback."""

import sqlalchemy as sa
from alembic import command
from confirmed_server_kind_migration_support import CONFIRMED, _store
from length_checks_migration_support import _engine
from test_migrations import _alembic_config

from ge_api.testing import temporary_migrated_database

UNVOUCHED = "c4a7e2d9b136"


def _confirmed(engine: sa.engine.Engine) -> dict[str, str | None]:
    """Each endpoint's confirmed kind by label."""
    with engine.begin() as connection:
        return dict(
            connection.execute(
                sa.text("SELECT label, confirmed_server_kind FROM model_endpoints")
            ).all()
        )


def test_only_a_legacy_generic_row_is_marked_and_a_rollback_clears_it(
    database_url: str,
) -> None:
    """A row stored as generic before kinds were confirmed is marked; identified and
    never-probed rows keep their value, and the downgrade clears the mark."""
    with temporary_migrated_database(database_url, purpose="unvouched-kind") as url:
        config = _alembic_config(url)
        engine = _engine(url)
        try:
            command.downgrade(config, CONFIRMED)
            _store(
                engine,
                {"llama": "llamacpp", "generic": "openai_compatible", "new": None},
            )
            with engine.begin() as connection:
                connection.execute(
                    sa.text(
                        "UPDATE model_endpoints SET confirmed_server_kind = "
                        "server_kind WHERE label = 'llama'"
                    )
                )

            command.upgrade(config, UNVOUCHED)

            assert _confirmed(engine) == {
                "llama": "llamacpp",
                "generic": "openai_compatible",
                "new": None,
            }
            command.downgrade(config, CONFIRMED)
            assert _confirmed(engine) == {
                "llama": "llamacpp",
                "generic": None,
                "new": None,
            }
        finally:
            engine.dispose()
