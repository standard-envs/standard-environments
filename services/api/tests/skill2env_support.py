"""Skill2Env rows as its removed service wrote them, for the guards on generated
tasks that stay until the tables are dropped."""

from __future__ import annotations

from uuid import UUID

from ge_api.db.tables import JobSubmission, Task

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
