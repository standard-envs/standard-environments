"""The predecessor fields round-trip over a populated registered run."""

from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from migration_seed import insert_migration_row
from sqlalchemy.orm import Session
from test_migrations import _alembic_config

from ge_api.testing import temporary_migrated_database
from ge_core.ports.identity import Role

BASE = "a42c9d3b761e"
PIN = "e63b5d8c41a9"
DIGEST = "sha256:" + "f" * 64


def test_existing_run_migrates_undecided_and_survives_downgrade(
    database_url: str,
) -> None:
    """Only complete pin pairs are allowed and rollback drops just those fields."""
    with temporary_migrated_database(
        database_url, purpose="dataset-predecessor"
    ) as url:
        config = _alembic_config(url)
        command.downgrade(config, BASE)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            with Session(engine) as session, session.begin():
                insert_migration_row(
                    session, "users", user_id="migration-admin", role=Role.ADMIN
                )
                definition = insert_migration_row(
                    session,
                    "dataset_pipeline_definitions",
                    definition_id=uuid4(),
                    catalog_dataset_id="dataset",
                    dataset_root="dataset",
                    tasks_path="dataset/tasks",
                    manifest_path="dataset/tasks/dataset.toml",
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
                run_id = uuid4()
                insert_migration_row(
                    session,
                    "dataset_pipeline_runs",
                    run_id=run_id,
                    definition_id=definition["definition_id"],
                    requested_by="migration-admin",
                    conversion_identity=DIGEST,
                    manifest_digest=DIGEST,
                )

            command.upgrade(config, PIN)
            with engine.begin() as connection:
                run = sa.Table(
                    "dataset_pipeline_runs", sa.MetaData(), autoload_with=connection
                )
                row = connection.execute(
                    sa.select(
                        run.c.reuse_base_decided,
                        run.c.reuse_base_dataset_id,
                        run.c.reuse_base_manifest_digest,
                    ).where(run.c.run_id == run_id)
                ).one()
                assert row == (False, None, None)
                for values in (
                    {
                        "reuse_base_decided": True,
                        "reuse_base_manifest_digest": DIGEST,
                    },
                    {
                        "reuse_base_decided": False,
                        "reuse_base_dataset_id": uuid4(),
                        "reuse_base_manifest_digest": DIGEST,
                    },
                ):
                    with (
                        pytest.raises(
                            sa.exc.IntegrityError, match="reuse_base_complete"
                        ),
                        connection.begin_nested(),
                    ):
                        connection.execute(
                            run.update().where(run.c.run_id == run_id).values(**values)
                        )

            command.downgrade(config, BASE)
            with engine.connect() as connection:
                run = sa.Table(
                    "dataset_pipeline_runs", sa.MetaData(), autoload_with=connection
                )
                assert all(not name.name.startswith("reuse_base_") for name in run.c)
                assert (
                    connection.scalar(
                        sa.select(run.c.manifest_digest).where(run.c.run_id == run_id)
                    )
                    == DIGEST
                )
        finally:
            engine.dispose()
