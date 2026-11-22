"""Run admission for tasks Skill2Env generated, which still exist after its removal."""

from __future__ import annotations

import json
from collections.abc import Sequence
from types import MappingProxyType
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Task
from ge_api.db.tables.skill2env import Skill2EnvGeneration, Skill2EnvTaskOrigin
from ge_api.services.task_storage import task_storage_reachable
from ge_core.layer_manifest import LayerEntry
from ge_core.ports.storage import ObjectStorage
from ge_core.storage_stream import read_entry

#: The summary a creation receipt carries before any runtime validation.
CREATION_SUMMARY = MappingProxyType(
    {
        "schema_valid": True,
        "creation_checks_passed": True,
        "runtime_validated": False,
        "quality_check_passed": False,
    }
)


def is_creation_evidence(evidence: dict) -> bool:
    """Recognize structural creation evidence without claiming trial rewards."""
    return all(
        evidence.get(key) == value for key, value in CREATION_SUMMARY.items()
    ) and not any(key in evidence for key in ("harbor", "oracle_reward", "nop_reward"))


async def _read_evidence(storage: ObjectStorage, digest: str) -> dict:
    """Read a bounded trusted validation receipt from CAS."""
    size = await storage.stat(digest)
    if size > 1024 * 1024:
        raise ValueError("validation evidence exceeds one MiB")
    entry = LayerEntry(path="validation-evidence.json", digest=digest, size=size)
    return json.loads(await read_entry(storage, entry, cap=1024 * 1024))


async def runtime_validated_tasks(
    session: AsyncSession, tasks: Sequence[tuple[UUID, str | None]]
) -> dict[tuple[UUID, str | None], bool]:
    """Read generated origins once and apply exact receipts to every subject."""
    if not tasks:
        return {}
    origins = {
        origin.task_id: origin
        for origin in await session.scalars(
            sa.select(Skill2EnvTaskOrigin).where(
                Skill2EnvTaskOrigin.task_id.in_({task_id for task_id, _ in tasks})
            )
        )
    }
    return {
        (task_id, digest): (
            origin.digest == digest
            and origin.validated_at is not None
            and origin.evidence_digest is not None
        )
        for task_id, digest in tasks
        if (origin := origins.get(task_id)) is not None
    }


async def runnable_generated_tasks(
    session: AsyncSession,
    storage: ObjectStorage | None,
    tasks: Sequence[tuple[UUID, str | None]],
) -> dict[tuple[UUID, str | None], bool]:
    """Admit unchanged creations for first trials without claiming validation."""
    admitted = await runtime_validated_tasks(session, tasks)
    pending = {key for key, ready in admitted.items() if not ready}
    if storage is None or not pending:
        return admitted
    rows = await session.execute(
        sa.select(Skill2EnvTaskOrigin, Task.archive_digest, Skill2EnvGeneration.job_id)
        .join(Task, Task.task_id == Skill2EnvTaskOrigin.task_id)
        .join(
            Skill2EnvGeneration,
            Skill2EnvGeneration.generation_id == Skill2EnvTaskOrigin.generation_id,
        )
        .where(Skill2EnvTaskOrigin.task_id.in_({task_id for task_id, _ in pending}))
    )
    origins = {
        origin.task_id: (origin, archive, job_id) for origin, archive, job_id in rows
    }
    for task_id, digest in pending:
        if task_id not in origins:
            continue
        origin, archive, job_id = origins[task_id]
        ready = False
        if (
            origin.digest == digest
            and origin.evidence_digest is not None
            and origin.validated_at is None
        ):
            try:
                with task_storage_reachable(storage):
                    evidence = await _read_evidence(storage, origin.evidence_digest)
                ready = (
                    isinstance(evidence, dict)
                    and is_creation_evidence(evidence)
                    and evidence.get("job_id") == str(job_id)
                    and evidence.get("task_digest") == digest
                    and evidence.get("archive_digest") == archive
                )
            except (ValueError, FileNotFoundError):
                ready = False
        admitted[task_id, digest] = ready
    return admitted
