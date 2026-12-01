"""The unrecognized-build marker and its digest: empty when stored, gone on rollback."""

import sqlalchemy as sa
from alembic import command
from length_checks_migration_support import REVISION, _endpoint, _engine, _model
from test_migrations import _alembic_config

from ge_api.testing import temporary_migrated_database

MARKED = "a7e2c5d9b814"


def _columns(engine: sa.engine.Engine) -> dict[str, tuple[str, str | None]]:
    """`endpoint_models` columns as name -> (is_nullable, column_default)."""
    with engine.begin() as connection:
        rows = connection.execute(
            sa.text(
                "SELECT column_name, is_nullable, column_default "
                "FROM information_schema.columns WHERE table_name = 'endpoint_models'"
            )
        )
        return {name: (nullable, default) for name, nullable, default in rows}


def test_a_stored_model_reads_as_recognized_and_a_rollback_drops_the_marker(
    database_url: str,
) -> None:
    """The column is NOT NULL false, a row stored before it reads false, and the
    downgrade removes it."""
    with temporary_migrated_database(database_url, purpose="unrecognized-build") as url:
        config = _alembic_config(url)
        engine = _engine(url)
        try:
            command.downgrade(config, REVISION)
            assert "quantization_unrecognized" not in _columns(engine)
            assert "rejected_quantization_digest" not in _columns(engine)
            endpoint_id = _endpoint(engine)
            with engine.begin() as connection:
                connection.execute(_model(endpoint_id, "old"))

            command.upgrade(config, MARKED)

            assert _columns(engine)["quantization_unrecognized"] == ("NO", "false")
            assert _columns(engine)["rejected_quantization_digest"] == ("YES", None)
            with engine.begin() as connection:
                stored = connection.scalar(
                    sa.text(
                        "SELECT quantization_unrecognized FROM endpoint_models "
                        "WHERE model_id = 'old'"
                    )
                )
            assert stored is False
            command.downgrade(config, REVISION)
            assert "quantization_unrecognized" not in _columns(engine)
            assert "rejected_quantization_digest" not in _columns(engine)
        finally:
            engine.dispose()
