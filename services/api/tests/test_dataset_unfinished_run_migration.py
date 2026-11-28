"""One unfinished dataset run per definition: the repair, the refusal and the index."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from migration_seed import insert_migration_row
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from test_migrations import _alembic_config

from ge_api.testing import temporary_migrated_database
from ge_core.ports.identity import Role

PARENT = "75f64c52890d"
REVISION = "9c13d708c5b3"
DIGEST = "sha256:" + "f" * 64
CREATED = datetime(2026, 9, 3, 20, 30, 46, tzinfo=UTC)
INDEX = "uq_dataset_pipeline_runs_unfinished_definition"


def _definition(session: Session) -> UUID:
    """Seed one definition at the parent revision and return its id."""
    row = insert_migration_row(
        session,
        "dataset_pipeline_definitions",
        definition_id=uuid4(),
        catalog_dataset_id=f"dataset-{uuid4()}",
        dataset_root="dataset",
        tasks_path="dataset/tasks",
        manifest_path=f"dataset/{uuid4()}/dataset.toml",
        task_index_path="dataset/index.json",
        source_id="dataset",
        source_revision="revision",
        family="fixture",
        readiness="runnable",
        task_count=1,
        adapter_name="fixture",
        adapter_version="1",
        mapping_digest=DIGEST,
        catalog_digest=DIGEST,
        blocked_reasons=[],
    )
    return row["definition_id"]


def _run(session: Session, definition_id: UUID, **values: object) -> UUID:
    """Seed one run of the definition, shaped as the given status writes it."""
    run_id = uuid4()
    insert_migration_row(
        session,
        "dataset_pipeline_runs",
        run_id=run_id,
        definition_id=definition_id,
        requested_by="migration-admin",
        conversion_identity=DIGEST,
        **values,
    )
    return run_id


def _seeded(url: str) -> sa.Engine:
    """Downgrade to the parent and add the admin the runs name."""
    command.downgrade(_alembic_config(url), PARENT)
    engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
    with Session(engine) as session, session.begin():
        insert_migration_row(
            session, "users", user_id="migration-admin", role=Role.ADMIN
        )
    return engine


def test_terminal_runs_get_their_finish_time_and_live_runs_are_untouched(
    database_url: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Each terminal status with no finish time gets its creation time; running and
    cancel-requested runs keep none; the count is printed."""
    with temporary_migrated_database(database_url, purpose="unfinished-run") as url:
        engine = _seeded(url)
        try:
            with Session(engine) as session, session.begin():
                definition_id = _definition(session)
                stale = [
                    _run(
                        session,
                        definition_id,
                        status="failed",
                        stage="queued",
                        error_code="workflow_dispatch_failed",
                        created_at=CREATED,
                    ),
                    _run(
                        session,
                        definition_id,
                        status="succeeded",
                        stage="complete",
                        created_at=CREATED,
                    ),
                    _run(
                        session,
                        definition_id,
                        status="cancelled",
                        stage="complete",
                        created_at=CREATED,
                    ),
                ]
                live = _run(
                    session,
                    _definition(session),
                    status="running",
                    stage="curate",
                    started_at=CREATED,
                )
                cancelling = _run(
                    session,
                    _definition(session),
                    status="cancel_requested",
                    stage="prepare",
                    started_at=CREATED,
                )
            capsys.readouterr()

            command.upgrade(_alembic_config(url), REVISION)

            assert "set finished_at on 3 terminal run(s)" in capsys.readouterr().out
            with engine.connect() as connection:
                rows: dict[UUID, datetime | None] = {
                    row.run_id: row.finished_at
                    for row in connection.execute(
                        sa.text("SELECT run_id, finished_at FROM dataset_pipeline_runs")
                    )
                }
                states = connection.execute(
                    sa.text(
                        "SELECT status, stage, error_code, started_at"
                        " FROM dataset_pipeline_runs WHERE run_id = :run"
                    ),
                    {"run": live},
                ).one()
            assert [rows[run] for run in stale] == [CREATED, CREATED, CREATED]
            assert (rows[live], rows[cancelling]) == (None, None)
            assert tuple(states) == ("running", "curate", None, CREATED)
        finally:
            engine.dispose()


def test_a_remaining_duplicate_refuses_and_lists_the_runs(database_url: str) -> None:
    """Two runs of one definition still unfinished after the repair stop the
    migration, which names the definition and both runs and builds no index."""
    with temporary_migrated_database(database_url, purpose="unfinished-dup") as url:
        engine = _seeded(url)
        try:
            with Session(engine) as session, session.begin():
                definition_id = _definition(session)
                first = _run(session, definition_id, created_at=CREATED)
                second = _run(session, definition_id)

            with pytest.raises(RuntimeError) as refused:
                command.upgrade(_alembic_config(url), REVISION)

            message = str(refused.value)
            assert str(definition_id) in message
            assert f"{first},{second}" in message
            with engine.connect() as connection:
                names = {
                    index["name"]
                    for index in sa.inspect(connection).get_indexes(
                        "dataset_pipeline_runs"
                    )
                }
            assert INDEX not in names
        finally:
            engine.dispose()


def test_the_index_refuses_a_second_unfinished_run_and_downgrade_drops_it(
    database_url: str,
) -> None:
    """After upgrade a definition holds one unfinished run, any number of finished
    ones, and downgrade drops only the index."""
    with temporary_migrated_database(database_url, purpose="unfinished-idx") as url:
        engine = _seeded(url)
        try:
            command.upgrade(_alembic_config(url), REVISION)
            with Session(engine) as session, session.begin():
                definition_id = _definition(session)
                _run(session, definition_id, status="failed", finished_at=CREATED)
                _run(session, definition_id, status="failed", finished_at=CREATED)
                _run(session, definition_id)
            with (
                pytest.raises(IntegrityError),
                Session(engine) as session,
                session.begin(),
            ):
                _run(session, definition_id)

            command.downgrade(_alembic_config(url), PARENT)

            with Session(engine) as session, session.begin():
                _run(session, definition_id)
        finally:
            engine.dispose()
