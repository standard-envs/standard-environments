"""Skill2Env rows as its removed service wrote them, for the guards on generated
tasks that stay until the tables are dropped."""

from __future__ import annotations

from uuid import UUID, uuid4

import sqlalchemy as sa

from ge_api.db.tables import JobSubmission, Task
from ge_api.db.tables.skill2env import (
    Skill2EnvGeneration,
    Skill2EnvSource,
)
from ge_core.ports.runner import RunStatus

GENERATION_KIND = "skill2env_generate"
OWNER = "dev-contributor"
#: `SkillSource.model_dump(mode="json")` of an uploaded one-file skill.
SNAPSHOT = {
    "source_kind": "upload",
    "source_url": None,
    "original_source_url": None,
    "source_revision": None,
    "skill_path": "demo",
    "name": "demo",
    "description": "",
    "license": "unknown",
    "manifest_digest": "sha256:" + "f" * 64,
    "bundle_digest": "a" * 64,
    "file_count": 1,
    "size_bytes": 10,
}
#: `GenerationOptions().model_dump(mode="json")`, the defaults a conversion stored.
OPTIONS = {
    "model": "gpt-5.6-sol",
    "reasoning_effort": "xhigh",
    "max_tasks_per_skill": None,
    "project": None,
    "assignment": None,
}
#: The summary a passing runtime validation receipt carried.
PASSING_VALIDATION_SUMMARY = {
    "oracle_reward": 1,
    "nop_reward": 0,
    "oracle_exceptions": 0,
    "nop_exceptions": 0,
    "schema_valid": True,
    "quality_check_passed": False,
}


def request(job_id: UUID, owner: str) -> dict:
    """`GenerationInput.model_dump(mode="json")`: the config a conversion job froze."""
    return {
        "job_id": str(job_id),
        "owner_id": owner,
        "source": dict(SNAPSHOT),
        "options": dict(OPTIONS),
        "revalidate_task_id": None,
        "revalidate_task_digest": None,
        "revalidate_archive_digest": None,
    }


def conversion_job(owner: str) -> JobSubmission:
    """A finished conversion job, configured as the removed service froze it."""
    job = JobSubmission(
        job_id=uuid4(),
        submitted_by=owner,
        kind=GENERATION_KIND,
        status=RunStatus.SUCCEEDED,
        environment="docker",
        max_attempts=1,
    )
    job.harbor_job_config = {"skill2env": request(job.job_id, owner)}
    return job


def candidate(task: Task, evidence_digest: str) -> dict:
    """The retained candidate a completed conversion stored for *task*."""
    return {
        "variant": 0,
        "task_name": task.qualified_name,
        "status": "retained",
        "reason_code": None,
        "reason": None,
        "task_id": str(task.task_id),
        "task_digest": task.digest,
        "archive_digest": task.archive_digest,
        "evidence_digest": evidence_digest,
    }


def receipt(task: Task, job: JobSubmission, **sections) -> dict:
    """A passing validation receipt bound to *task*'s bytes and to *job*."""
    return {
        "task_digest": task.digest,
        "archive_digest": task.archive_digest,
        "job_id": str(job.job_id),
        "variant": 0,
        **PASSING_VALIDATION_SUMMARY,
        **sections,
    }


async def add_generation(
    session,
    owner: str,
    job: JobSubmission | None = None,
    source_id: UUID | None = None,
    **fields,
) -> Skill2EnvGeneration:
    """Store *job*'s generation (a new conversion by default), with a new source
    unless *source_id* names the one a revalidation reused."""
    job = conversion_job(owner) if job is None else job
    session.add(job)
    if source_id is None:
        source = Skill2EnvSource(
            owner_id=owner,
            manifest_digest=SNAPSHOT["manifest_digest"],
            snapshot=SNAPSHOT,
        )
        session.add(source)
        await session.flush()
        source_id = source.source_id
    await session.flush()
    generation = Skill2EnvGeneration(
        job_id=job.job_id,
        owner_id=owner,
        source_id=source_id,
        idempotency_key=str(uuid4()),
        options=dict(OPTIONS),
        **fields,
    )
    session.add(generation)
    await session.flush()
    return generation


async def stamp_historical_unapproved_tasks(session, *tasks: Task) -> None:
    """Reproduce the backfill for historical rows already public or accepted."""
    async with session.begin_nested():
        await session.execute(
            sa.text("ALTER TABLE tasks DISABLE TRIGGER trg_skill2env_task")
        )
        await session.execute(
            sa.update(Task)
            .where(Task.task_id.in_([task.task_id for task in tasks]))
            .values(generated_origin="unapproved")
        )
        await session.execute(
            sa.text("ALTER TABLE tasks ENABLE TRIGGER trg_skill2env_task")
        )
