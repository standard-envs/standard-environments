"""Shared helpers for the test_run_groups_api_* suites (Ticket 154)."""

from __future__ import annotations

import hashlib
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    Dataset,
    JobSubmission,
    Task,
    UserCredential,
)
from ge_api.services import run_group_lanes as _run_group_lanes
from ge_api.services import run_group_retries as _run_group_retries
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility

USER = "dev-contributor"


#: The real probe, captured before conftest's autouse fixture stubs it.
_REAL_REQUIRE_LOCAL_DOCKER = _run_group_lanes.require_local_docker


class _RetryGatewayLifecycle:
    gateway_id = "https://gateway.example"

    def secret_ref(self, job_id: UUID) -> str:
        return f"secret://gateway/{job_id}"


async def create_run_group_attempt_replacement(session: AsyncSession, *args, **kwargs):
    """The service on what the test has written so far: production calls it on a
    fresh session, after the source's failure was committed by another one."""
    await session.flush()
    return await _run_group_retries.create_run_group_attempt_replacement(
        session, *args, **kwargs
    )


async def schedule_automatic_run_group_retries(session: AsyncSession, *args, **kwargs):
    """The scheduler on what the test has written so far: the worker commits a
    job's failure before it schedules, and sweeps on a fresh session."""
    await session.flush()
    return await _run_group_retries.schedule_automatic_run_group_retries(
        session, *args, **kwargs
    )


def _request_with_retry(
    dataset_id: UUID,
    tasks: list[Task],
    *,
    key: str,
    max_retries: int,
    spend_ceiling: str,
) -> dict[str, object]:
    request = _request(dataset_id, tasks, key=key)
    run = request["run"]
    assert isinstance(run, dict)
    run["automatic_retry"] = {
        "max_retries": max_retries,
        "spend_ceiling_usd": spend_ceiling,
    }
    return request


def _digest(seed: str) -> str:
    return "sha256:" + hashlib.sha256(seed.encode()).hexdigest()


async def _benchmark(
    session: AsyncSession, *, count: int = 5
) -> tuple[UUID, list[Task]]:
    dataset = Dataset(
        name="ticket-154/benchmark",
        org="ticket-154",
        version="1.0.0",
        description="Run-group fixture",
        content_hash=_digest("dataset"),
        task_count=count,
    )
    session.add(dataset)
    await session.flush()
    session.add(
        CanonicalDatasetPublication(
            dataset_id=dataset.dataset_id,
            name=dataset.name,
            version=dataset.version,
            source_revision_kind="git_commit",
            source_revision_value=hashlib.sha256(b"source").hexdigest()[:40],
            manifest_digest=_digest("manifest"),
            manifest_format="ge.harbor-dataset-manifest/v1",
            converter_name="ticket-test",
            converter_version="1.0.0",
            converter_source_commit=None,
            converter_mapping_digest=_digest("mapping"),
            harbor_version="0.21.0",
            harbor_source_commit=None,
            source_upstream="https://example.invalid/ticket-154",
            source_digest=_digest("source"),
            license_expression="Apache-2.0",
            license_source="https://example.invalid/LICENSE",
            notices=[],
            created_by="dev-admin",
        )
    )
    tasks: list[Task] = []
    for ordinal in range(count):
        task = Task(
            org="ticket-154",
            name=f"task-{ordinal}",
            version=1,
            digest=_digest(f"task-{ordinal}"),
            archive_digest=_digest(f"archive-{ordinal}"),
            contributor_id="dev-admin",
            title=f"Task {ordinal}",
            domain="testing",
            state=ReviewState.ACCEPTED,
            provenance=TaskProvenance.BENCHMARK_REFERENCE,
            visibility=TaskVisibility.BENCHMARK,
        )
        session.add(task)
        await session.flush()
        session.add(
            CanonicalDatasetTask(
                dataset_id=dataset.dataset_id,
                ordinal=ordinal,
                source_task_id=f"source-{ordinal}",
                harbor_name=f"ticket-154/task-{ordinal}",
                bundle_path=f"tasks/task-{ordinal}",
                task_id=task.task_id,
                task_digest=task.digest,
                bundle_manifest_digest=_digest(f"bundle-{ordinal}"),
                step_count=1,
                verifier_environment_mode="separate",
                environment_type="docker",
                criterion_count=1,
                dimensions=["reward"],
                app_identities=[],
            )
        )
        tasks.append(task)
    await session.commit()
    return dataset.dataset_id, tasks


def _request(dataset_id: UUID, tasks: list[Task], *, key: str) -> dict[str, object]:
    return {
        "dataset_id": str(dataset_id),
        "selection": {
            "mode": "subset",
            "task_ids": [str(task.task_id) for task in tasks],
        },
        "idempotency_key": key,
        "run": {"agents": ["nop"], "n_attempts": 4, "sandbox": {"provider": "docker"}},
    }


async def _listed_codex(
    session, credential_id: str, *, version: str = "0.156.1", slugs: list
) -> None:
    """The codex models the main VM listed for this sign-in at `version`."""
    from ge_api.testing import seed_cli_listing

    credential = await session.get(UserCredential, UUID(credential_id))
    await seed_cli_listing(
        session, credential, harness="codex", version=version, slugs=slugs
    )


async def _children(session, response) -> list[JobSubmission]:
    children = []
    for child in response.json()["children"]:
        job = await session.get(JobSubmission, UUID(child["job_id"]))
        assert job is not None
        children.append(job)
    return children


def _comparison(request, key: str, *runs: dict) -> dict:
    """A comparison body built from the single-group fixture's shared fields."""
    first = request(key)
    return {
        "dataset_id": first["dataset_id"],
        "selection": first["selection"],
        "idempotency_key": key,
        "runs": [request(key, run=run)["run"] for run in runs],
    }
