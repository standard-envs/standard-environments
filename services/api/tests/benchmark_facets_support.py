"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import sqlalchemy as sa
from dataset_reads_api_support import (
    CURATOR,
    READER,
    STRANGER,
    _digest,
)
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    CanonicalDatasetTask,
    Task,
)
from ge_api.services.dataset_filters import (
    PublicationFilters,
)
from ge_core.ports.identity import Principal, Role

PRINCIPALS = {
    "signed-out": None,
    "stranger": Principal(user_id=STRANGER, role=Role.CONTRIBUTOR),
    "author": Principal(user_id=READER, role=Role.CONTRIBUTOR),
    "admin": Principal(user_id=CURATOR, role=Role.ADMIN),
}
FILTERS = (
    PublicationFilters(),
    PublicationFilters(domains=("finance_accounting",)),
    PublicationFilters(domains=("Finance & Accounting",)),
    PublicationFilters(domains=("office",)),
    PublicationFilters(capabilities=("research_information_retrieval",)),
    PublicationFilters(capabilities=("coding_software_maintenance",)),
    PublicationFilters(
        domains=("health_medicine",), capabilities=("research_information_retrieval",)
    ),
    PublicationFilters(domains=("mathematics",)),
    PublicationFilters(q="alpha"),
    PublicationFilters(q="beta corpus", domains=("health_medicine",)),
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


#: The taxonomy version a newer release's process builds the pairs for.
NEWER = "v-newer"
