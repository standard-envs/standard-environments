"""Predecessor references survive upgrades and cannot silently disappear."""

from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from test_migrations import _alembic_config

from ge_api.testing import temporary_migrated_database


@pytest.mark.parametrize("internal_chain", [False, True])
def test_predecessor_fk_upgrade_and_downgrade(database_url, internal_chain):
    """Preserve provenance unless the complete chain disappears atomically."""
    with temporary_migrated_database(
        database_url, purpose="analysis-predecessor"
    ) as url:
        config = _alembic_config(url)
        command.downgrade(config, "a62d8e90f713")
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        source, followup = uuid4(), uuid4()
        predecessor = sa.text(
            "SELECT previous_analysis_id FROM analyses WHERE analysis_id=:id"
        )
        delete = sa.text("DELETE FROM analyses WHERE analysis_id=:id")
        try:
            with engine.begin() as conn:
                conn.execute(
                    sa.text(
                        "INSERT INTO analyses "
                        "(analysis_id, target_kind, producer, status) "
                        "VALUES (:id, 'jobs', 'run-analysis', 'queued')"
                    ),
                    {"id": source},
                )
                conn.execute(
                    sa.text(
                        "INSERT INTO analyses (analysis_id, target_kind, "
                        "producer, status, previous_analysis_id) VALUES "
                        "(:id, 'jobs', 'run-analysis', 'queued', :previous)"
                    ),
                    {"id": followup, "previous": source},
                )
            command.upgrade(config, "head")
            with engine.connect() as conn:
                assert conn.scalar(predecessor, {"id": followup}) == source
                constraint = conn.execute(
                    sa.text(
                        "SELECT confdeltype, condeferrable, condeferred "
                        "FROM pg_constraint "
                        "WHERE conname='fk_analyses_previous_analysis_id'"
                    )
                ).one()
                assert tuple(constraint) == ("a", True, True)
            if internal_chain:
                with engine.begin() as conn:
                    conn.execute(delete, {"id": source})
                    conn.execute(delete, {"id": followup})
                with engine.connect() as conn:
                    assert conn.scalar(sa.text("SELECT count(*) FROM analyses")) == 0
            else:
                with pytest.raises(sa.exc.IntegrityError), engine.begin() as conn:
                    conn.execute(delete, {"id": source})
                with engine.connect() as conn:
                    assert conn.scalar(predecessor, {"id": followup}) == source
            command.downgrade(config, "a62d8e90f713")
            if not internal_chain:
                with engine.begin() as conn:
                    conn.execute(delete, {"id": source})
                    assert conn.scalar(predecessor, {"id": followup}) is None
            command.upgrade(config, "head")
        finally:
            engine.dispose()
