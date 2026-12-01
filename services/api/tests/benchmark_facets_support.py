"""Helpers for tests of stored benchmark facets."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import sqlalchemy as sa
from dataset_reads_api_support import (
    _digest,
)
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    CanonicalDatasetTask,
    Task,
)


async def _without_apps(session: AsyncSession, *dataset_ids: UUID) -> None:
    """Members of *dataset_ids* that use no app, so the deferred check that each app
    binds a component passes without one."""
    await session.flush()
    await session.execute(
        sa.update(CanonicalDatasetTask)
        .where(CanonicalDatasetTask.dataset_id.in_(dataset_ids))
        .values(app_identities=[])
    )


def _membership(dataset_id: UUID, ordinal: int, task: Task) -> dict[str, Any]:
    """The columns of a membership pinning *task* at *ordinal*, as publish writes them
    for a task with no apps."""
    return {
        "dataset_id": dataset_id,
        "ordinal": ordinal,
        "source_task_id": f"upstream-{task.name}",
        "harbor_name": f"harbor/{task.name}",
        "bundle_path": f"tasks/{task.name}",
        "task_id": task.task_id,
        "task_digest": task.digest,
        "bundle_manifest_digest": _digest(f"{task.name}-manifest"),
        "step_count": 3,
        "verifier_environment_mode": "separate",
        "environment_type": "docker",
        "criterion_count": 2,
        "dimensions": ["correctness"],
        "app_identities": [],
    }
