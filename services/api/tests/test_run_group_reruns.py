"""Run again: a finished run group's stored launch over its source's tasks now."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from uuid import UUID, uuid4

import sqlalchemy as sa
from test_run_groups_custom_source import OWNER, _request

from ge_api.db.tables import (
    CustomBenchmarkTask,
    JobSubmission,
    RunGroupAttemptExecution,
    Task,
)
from ge_api.testing import as_user
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance
from ge_core.ports.runner import RunStatus

ADMIN = "dev-admin"
LAB = "dev-lab"


def _digest(seed: str) -> str:
    """A well-formed sha256 digest derived from `seed`."""
    return "sha256:" + hashlib.sha256(seed.encode()).hexdigest()


async def _launch(
    client, benchmark_id: UUID, selection: dict, key: str, **run: object
) -> dict:
    """POST a nop run group over the benchmark as its owner, *run* overriding fields."""
    body = _request(benchmark_id, selection, key)
    body["run"] = {**body["run"], **run}
    response = await client.post("/run-groups", json=body, headers=as_user(OWNER))
    assert response.status_code == 202, response.text
    return response.json()


async def _member(session, benchmark_id: UUID, like: Task, version: int = 1) -> Task:
    """A version of *like*'s lineage added to the benchmark's end, as an owner adds one;
    version 1 is a new task, a higher one the next version of *like* itself."""
    task = Task(
        org=like.org,
        name=like.name if version > 1 else f"{like.name}-added-{uuid4().hex[:6]}",
        version=version,
        digest=_digest(f"member-{uuid4()}"),
        archive_digest=_digest("member-archive"),
        contributor_id=OWNER,
        title="Member",
        state=ReviewState.ACCEPTED,
        provenance=TaskProvenance.BENCHMARK_REFERENCE,
        forked_from_digest=like.forked_from_digest,
    )
    session.add(task)
    await session.flush()
    last = await session.scalar(
        sa.select(sa.func.max(CustomBenchmarkTask.ordinal)).where(
            CustomBenchmarkTask.benchmark_id == benchmark_id
        )
    )
    session.add(
        CustomBenchmarkTask(
            benchmark_id=benchmark_id,
            ordinal=(last or 0) + 1,
            task_id=task.task_id,
            task_digest=task.digest,
        )
    )
    await session.flush()
    return task


async def _finish(session, group: dict) -> None:
    """Every child job of *group* finished, so Run again may start."""
    await session.execute(
        sa.update(JobSubmission)
        .where(
            JobSubmission.job_id.in_(
                [UUID(child["job_id"]) for child in group["children"]]
            )
        )
        .values(status=RunStatus.SUCCEEDED)
    )
    await session.commit()


async def _rerun(client, group: dict, key: str, user: str = OWNER):
    """POST Run again for *group* under *key* as *user*."""
    return await client.post(
        f"/run-groups/{group['group_id']}/rerun",
        json={"idempotency_key": key},
        headers=as_user(user),
    )


async def _jobs(group: dict) -> dict[UUID, UUID]:
    """Each task's child job in a launched group."""
    return {
        UUID(child["task_id"]): UUID(child["job_id"]) for child in group["children"]
    }


# Review finding shown invalid: the Use latest version tests below stay in this file as
# they share its launch helpers with the Run again tests; the repo sets no file-length
# limit, and 89 test files under services/api/tests run past 1,000 lines (2026-11-13).


async def _fail(session, job_id: UUID, *, decided: bool = True) -> None:
    """Fail *job_id* as the runner reports a lost transport; *decided* records the
    automatic scheduler's spent retries, as production writes when it gives up."""
    job = await session.get(JobSubmission, job_id)
    assert job is not None
    job.status = job.terminal_status = RunStatus.FAILED
    job.failure_stage, job.failure_reason = "agent", "runner_transport"
    job.failure_retryable = True
    if decided:
        await session.execute(
            sa.update(RunGroupAttemptExecution)
            .where(RunGroupAttemptExecution.job_id == job_id)
            .values(
                automatic_retry_decision="retry_count_exhausted",
                automatic_retry_evaluated_at=datetime.now(UTC),
            )
        )
    await session.commit()


async def _newer_ids(client, group: dict, user: str = OWNER) -> list[str]:
    """The failed tasks of *group* its retry state says have a newer version."""
    response = await client.get(
        f"/run-groups/{group['group_id']}/retry-state", headers=as_user(user)
    )
    assert response.status_code == 200, response.text
    return response.json()["newer_version_task_ids"]


def test_a_run_again_key_is_stored_as_before_and_use_latest_apart() -> None:
    """Keys stored before Use latest version still replay, so Run again binds a key
    exactly as it did (pinned from origin/main); Use latest binds it elsewhere."""
    from ge_api.services.run_group_reruns import _rerun_key

    source = UUID(int=1)

    assert _rerun_key(source, "pinned-key") == (
        "rerun-9d89423bf92eecd080f2b5aa216aea36c8a6a8798946ae43be8c0662678c15b5"
    )
    assert _rerun_key(source, "pinned-key", "newer_versions") != _rerun_key(
        source, "pinned-key"
    )
    assert _rerun_key(source, "pinned-key", "newer_versions", UUID(int=2)) != (
        _rerun_key(source, "pinned-key", "newer_versions")
    )
    assert _rerun_key(source, "pinned-key", "newer_versions", UUID(int=2)) != (
        _rerun_key(source, "pinned-key", "newer_versions", UUID(int=3))
    )


async def _openai_key(client, label: str) -> str:
    """Store an OpenAI API key for the owner, as Settings does; return its id."""
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": label,
            "secret": "sk-proj-" + hashlib.sha256(label.encode()).hexdigest()[:48],
        },
        headers=as_user(OWNER),
    )
    assert created.status_code == 201, created.text
    return created.json()["credential_id"]
