"""Fast ordering checks for dataset pipeline list queries."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.dialects import postgresql

from ge_api.services.dataset_pipelines import list_definitions, list_runs


@pytest.fixture
def _fresh_log_admission() -> None:
    """These service-only checks do not read job logs."""


async def test_list_definitions_uses_definition_id_as_final_tie_break() -> None:
    """Keep definition page boundaries stable for duplicate logical sort keys."""
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=0),
        scalars=AsyncMock(return_value=SimpleNamespace(all=lambda: [])),
    )

    await list_definitions(session, limit=10, offset=0)

    statement = session.scalars.await_args.args[0]
    sql = str(statement.compile(dialect=postgresql.dialect()))
    order_by = sql.partition(" ORDER BY ")[2].split(" LIMIT ", 1)[0].strip()
    assert order_by == (
        "dataset_pipeline_definitions.catalog_dataset_id, "
        "dataset_pipeline_definitions.manifest_path, "
        "dataset_pipeline_definitions.definition_id ASC"
    )


async def test_list_runs_keeps_created_at_and_run_id_order() -> None:
    """Keep run pages newest-first with a unique ascending tie-break."""
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=0),
        scalars=AsyncMock(return_value=SimpleNamespace(all=lambda: [])),
    )

    await list_runs(session, limit=10, offset=0)

    statement = session.scalars.await_args.args[0]
    sql = str(statement.compile(dialect=postgresql.dialect()))
    order_by = sql.partition(" ORDER BY ")[2].split(" LIMIT ", 1)[0].strip()
    assert order_by == (
        "dataset_pipeline_runs.created_at DESC, dataset_pipeline_runs.run_id"
    )
