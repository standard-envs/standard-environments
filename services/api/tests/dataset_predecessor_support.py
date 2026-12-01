"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from harbor_dataset_test_support import canonical_app_fixture as canonical_app_fixture
from harbor_dataset_test_support import canonical_app_import as canonical_app_import
from harbor_dataset_test_support import canonical_fixture as canonical_fixture
from harbor_dataset_test_support import canonical_import as canonical_import
from harbor_dataset_test_support import (
    canonical_two_task_fixture as canonical_two_task_fixture,
)
from harbor_dataset_test_support import (
    canonical_two_task_import as canonical_two_task_import,
)
from harbor_dataset_test_support import publisher_factory as publisher_factory
from harbor_dataset_test_support import (
    reviewed_canonical_component as reviewed_canonical_component,
)
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    DatasetPipelineDefinition,
    DatasetPipelineRun,
)

TARGET = "sha256:" + "a" * 64


async def _new_run(
    session: AsyncSession, requested_by: str, digest: str, **values: object
) -> DatasetPipelineRun:
    """Create a publishing run with a creation cutoff after the test's base."""
    definition = DatasetPipelineDefinition(
        catalog_dataset_id=f"example/dataset-{uuid4()}",
        dataset_root="example",
        tasks_path="example/tasks",
        manifest_path="example/tasks/dataset.toml",
        task_index_path="example/task-index.json",
        source_id="example/source",
        source_revision="test",
        family="test",
        readiness="runnable",
        task_count=1,
        adapter_name="test",
        adapter_version="1",
        mapping_digest=TARGET,
        catalog_digest=TARGET,
        blocked_reasons=[],
    )
    session.add(definition)
    await session.flush()
    run = DatasetPipelineRun(
        definition_id=definition.definition_id,
        requested_by=requested_by,
        conversion_identity=TARGET,
        manifest_digest=digest,
        status="running",
        stage="publish",
        created_at=datetime.now(UTC) + timedelta(seconds=1),
        **values,
    )
    session.add(run)
    await session.flush()
    return run
