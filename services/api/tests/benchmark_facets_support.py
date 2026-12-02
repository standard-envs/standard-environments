"""Helpers for tests of stored benchmark facets."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from dataset_reads_api_support import (
    _digest,
)

from ge_api.db.tables import (
    Task,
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
