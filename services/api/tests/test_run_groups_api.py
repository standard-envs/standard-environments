"""Public run-group submission and read contracts (Ticket 154)."""

from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime
from uuid import UUID

import httpx
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    Dataset,
    JobSubmission,
    RunGroup,
    RunGroupTarget,
    RunGroupTask,
    Task,
    User,
)
from ge_api.deps import get_session
from ge_api.testing import as_user
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.ports.identity import Role
from ge_core.ports.runner import RunStatus

USER = "dev-contributor"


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


async def test_subset_submission_creates_one_group_with_planned_trials(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session)

    response = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks[:3], key="three-by-four"),
        headers=as_user(USER),
    )

    assert response.status_code == 202, response.text
    group = response.json()
    assert group["dataset_id"] == str(dataset_id)
    assert group["selected_task_count"] == 3
    assert group["target_count"] == 1
    assert group["n_attempts"] == 4
    assert group["planned_trial_count"] == 12
    assert [child["task_id"] for child in group["children"]] == [
        str(task.task_id) for task in tasks[:3]
    ]
    assert len({child["job_id"] for child in group["children"]}) == 3

    stored = await session.get(RunGroup, UUID(group["group_id"]))
    assert stored is not None
    assert stored.dataset_manifest_digest == _digest("manifest")
    assert stored.environment == "docker"
    persisted_tasks = tuple(
        await session.scalars(
            sa.select(RunGroupTask)
            .where(RunGroupTask.group_id == stored.group_id)
            .order_by(RunGroupTask.ordinal)
        )
    )
    assert [row.task_id for row in persisted_tasks] == [
        task.task_id for task in tasks[:3]
    ]
    assert [row.task_digest for row in persisted_tasks] == [
        task.digest for task in tasks[:3]
    ]
    persisted_targets = tuple(
        await session.scalars(
            sa.select(RunGroupTarget).where(RunGroupTarget.group_id == stored.group_id)
        )
    )
    assert [(row.harness, row.model_name) for row in persisted_targets] == [
        ("nop", None)
    ]

    read = await client.get(f"/run-groups/{group['group_id']}", headers=as_user(USER))
    assert read.status_code == 200
    assert read.json() == group


async def test_grouped_child_agent_retry_is_refused_without_a_replacement(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="grouped-agent-retry"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    source_id = UUID(created.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    assert source is not None
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.finished_at = datetime.now(UTC)
    await session.flush()

    response = await client.post(
        f"/jobs/{source_id}/retry-agent", headers=as_user(USER)
    )

    assert response.status_code == 409
    assert response.json()["detail"] == (
        "run-group child retries are not supported; submit a new run group instead"
    )
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.retry_of_job_id == source_id)
        )
        == 0
    )


async def test_dataset_run_groups_are_owner_scoped_newest_first_and_paginated(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=2)
    first = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="first-group"),
        headers=as_user(USER),
    )
    second = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks[:1], key="second-group"),
        headers=as_user(USER),
    )
    assert first.status_code == 202, first.text
    assert second.status_code == 202, second.text
    first_row = await session.get(RunGroup, UUID(first.json()["group_id"]))
    second_row = await session.get(RunGroup, UUID(second.json()["group_id"]))
    assert first_row is not None
    assert second_row is not None
    first_row.created_at = datetime(2026, 1, 1, tzinfo=UTC)
    second_row.created_at = datetime(2026, 1, 2, tzinfo=UTC)
    await session.commit()

    first_page = await client.get(
        "/run-groups",
        params={"dataset_id": str(dataset_id), "limit": 1},
        headers=as_user(USER),
    )
    next_page = await client.get(
        "/run-groups",
        params={"dataset_id": str(dataset_id), "limit": 1, "offset": 1},
        headers=as_user(USER),
    )
    hidden = await client.get(
        "/run-groups",
        params={"dataset_id": str(dataset_id)},
        headers=as_user("dev-reviewer"),
    )

    assert first_page.status_code == 200, first_page.text
    assert first_page.json()["total"] == 2
    assert first_page.json()["limit"] == 1
    assert first_page.json()["offset"] == 0
    assert first_page.json()["items"][0]["group_id"] == second.json()["group_id"]
    assert first_page.json()["items"][0]["selected_task_count"] == 1
    assert next_page.status_code == 200, next_page.text
    assert next_page.json()["total"] == 2
    assert next_page.json()["limit"] == 1
    assert next_page.json()["offset"] == 1
    assert next_page.json()["items"][0]["group_id"] == first.json()["group_id"]
    assert next_page.json()["items"][0]["selected_task_count"] == 2
    assert hidden.status_code == 200, hidden.text
    assert hidden.json()["items"] == []
    assert hidden.json()["total"] == 0


async def test_run_group_reports_exact_child_and_job_progress(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=3)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="mixed-progress"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    child_ids = [UUID(child["job_id"]) for child in created.json()["children"]]
    for job_id, status_ in zip(
        child_ids,
        (RunStatus.PENDING, RunStatus.RUNNING, RunStatus.SUCCEEDED),
        strict=True,
    ):
        job = await session.get(JobSubmission, job_id)
        assert job is not None
        job.status = status_
    await session.commit()

    response = await client.get(
        f"/run-groups/{created.json()['group_id']}", headers=as_user(USER)
    )

    assert response.status_code == 200, response.text
    assert response.json()["targets"] == [{"harness": "nop", "model_name": None}]
    assert response.json()["environment"] == "docker"
    assert [child["status"] for child in response.json()["children"]] == [
        "pending",
        "running",
        "succeeded",
    ]
    assert response.json()["progress"] == {
        "queued_count": 1,
        "running_count": 1,
        "terminal_count": 1,
        "succeeded_count": 1,
        "failed_count": 0,
        "cancelled_count": 0,
    }


async def test_runs_can_separate_grouped_children_from_legacy_runs(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=2)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="grouped-filter"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text

    grouped = await client.get(
        "/runs",
        params={"dataset": str(dataset_id), "grouped": "true"},
        headers=as_user(USER),
    )
    ungrouped = await client.get(
        "/runs",
        params={"dataset": str(dataset_id), "grouped": "false"},
        headers=as_user(USER),
    )
    active_grouped = await client.get(
        "/runs/active",
        params={"dataset": str(dataset_id), "grouped": "true"},
        headers=as_user(USER),
    )
    active_ungrouped = await client.get(
        "/runs/active",
        params={"dataset": str(dataset_id), "grouped": "false"},
        headers=as_user(USER),
    )

    assert grouped.status_code == 200, grouped.text
    assert grouped.json()["total"] == 2
    assert {item["job_id"] for item in grouped.json()["items"]} == {
        child["job_id"] for child in created.json()["children"]
    }
    assert ungrouped.status_code == 200, ungrouped.text
    assert ungrouped.json()["items"] == []
    assert ungrouped.json()["total"] == 0
    assert active_grouped.status_code == 200, active_grouped.text
    assert active_grouped.json()["total"] == 2
    assert active_ungrouped.status_code == 200, active_ungrouped.text
    assert active_ungrouped.json()["items"] == []
    assert active_ungrouped.json()["total"] == 0


async def test_idempotency_replays_exact_group_and_refuses_changed_intent(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session)
    request = _request(dataset_id, tasks[:3], key="stable-key")

    first = await client.post("/run-groups", json=request, headers=as_user(USER))
    replay = await client.post("/run-groups", json=request, headers=as_user(USER))
    changed = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks[:2], key="stable-key"),
        headers=as_user(USER),
    )

    assert first.status_code == 202, first.text
    assert replay.status_code == 202, replay.text
    assert replay.json() == first.json()
    assert changed.status_code == 409
    assert changed.json()["detail"] == "idempotency key belongs to another run intent"

    intentional = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks[:3], key="another-key"),
        headers=as_user(USER),
    )
    assert intentional.status_code == 202, intentional.text
    assert intentional.json()["group_id"] != first.json()["group_id"]


async def test_run_group_reads_have_a_principal_private_cache_boundary(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="private-read"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    path = f"/run-groups/{created.json()['group_id']}"

    owner = await client.get(path, headers=as_user(USER))
    hidden = await client.get(path, headers=as_user("dev-reviewer"))

    assert owner.status_code == 200, owner.text
    assert hidden.status_code == 404, hidden.text
    for response in (owner, hidden):
        assert response.headers["Cache-Control"] == "private, no-store"
        assert "X-Dev-User" in response.headers["Vary"].split(", ")


async def test_replay_reads_frozen_group_after_selected_task_becomes_private(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="frozen-replay")
    first = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert first.status_code == 202, first.text

    tasks[0].visibility = TaskVisibility.PRIVATE
    tasks[0].title = "Mutable catalog title"
    publication = await session.get(CanonicalDatasetPublication, dataset_id)
    assert publication is not None
    publication.manifest_digest = _digest("changed manifest")
    await session.commit()
    replay = await client.post("/run-groups", json=request, headers=as_user(USER))

    assert replay.status_code == 202, replay.text
    assert replay.json() == first.json()


async def test_concurrent_replay_converges_to_one_group(
    api_app, isolated_engine
) -> None:
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add_all(
            [
                User(user_id=USER, role=Role.CONTRIBUTOR),
                User(user_id="dev-admin", role=Role.ADMIN),
            ]
        )
        await seed.commit()
        dataset_id, tasks = await _benchmark(seed)
    request = _request(dataset_id, tasks[:3], key="concurrent-key")

    async def independent_session():
        async with factory() as db:
            try:
                yield db
                await db.commit()
            except Exception:
                await db.rollback()
                raise

    previous = api_app.dependency_overrides[get_session]
    api_app.dependency_overrides[get_session] = independent_session
    transport = httpx.ASGITransport(app=api_app)
    try:
        async with (
            httpx.AsyncClient(transport=transport, base_url="http://testserver") as one,
            httpx.AsyncClient(transport=transport, base_url="http://testserver") as two,
        ):
            first, second = await asyncio.gather(
                one.post("/run-groups", json=request, headers=as_user(USER)),
                two.post("/run-groups", json=request, headers=as_user(USER)),
            )
    finally:
        api_app.dependency_overrides[get_session] = previous

    assert first.status_code == 202, first.text
    assert second.status_code == 202, second.text
    assert first.json() == second.json()
    assert len(first.json()["children"]) == 3


async def test_all_selection_is_atomic_when_one_task_is_not_visible(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=3)
    tasks[-1].visibility = TaskVisibility.PRIVATE
    await session.commit()
    request = {
        "dataset_id": str(dataset_id),
        "selection": {"mode": "all"},
        "idempotency_key": "all-tasks",
        "run": {"agents": ["nop"]},
    }

    refused = await client.post("/run-groups", json=request, headers=as_user(USER))
    tasks[-1].visibility = TaskVisibility.BENCHMARK
    await session.commit()
    accepted = await client.post("/run-groups", json=request, headers=as_user(USER))

    assert refused.status_code == 409
    assert accepted.status_code == 202, accepted.text
    assert accepted.json()["selected_task_count"] == 3


async def test_group_freezes_resolved_credential_target_and_sandbox(
    client, session, users, monkeypatch
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    credential = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": "group auto selection",
            "secret": "sk-proj-" + "A7zQp9m" * 7,
        },
        headers=as_user(USER),
    )
    assert credential.status_code == 201, credential.text

    async def resolved_sandbox(*_args, **_kwargs):
        return "gcpbatch", {
            "project_id": "resolved-project",
            "region": "us-east1",
            "machine_type": "n2-standard-8",
            "provisioning_model": "STANDARD",
        }

    monkeypatch.setattr("ge_api.routers.run_groups.resolve_sandbox", resolved_sandbox)
    response = await client.post(
        "/run-groups",
        json={
            "dataset_id": str(dataset_id),
            "selection": {
                "mode": "subset",
                "task_ids": [str(tasks[0].task_id)],
            },
            "idempotency_key": "resolved-plan",
            "run": {
                "agents": ["codex"],
                "models": ["openai/gpt-5.4-mini"],
                "sandbox": {
                    "provider": "gcpbatch",
                    "project_id": "requested-project",
                    "region": "us-central1",
                },
            },
        },
        headers=as_user(USER),
    )
    assert response.status_code == 202, response.text

    stored = await session.get(RunGroup, UUID(response.json()["group_id"]))
    assert stored is not None
    assert str(stored.agent_credential_id) == credential.json()["credential_id"]
    assert stored.environment == "gcpbatch"
    assert stored.sandbox_project_id == "resolved-project"
    assert stored.sandbox_region == "us-east1"
    assert stored.sandbox_machine_type == "n2-standard-8"
    assert stored.sandbox_provisioning_model == "STANDARD"
    target = await session.scalar(
        sa.select(RunGroupTarget).where(RunGroupTarget.group_id == stored.group_id)
    )
    assert target is not None
    assert (target.harness, target.model_name) == (
        "codex",
        "openai/gpt-5.4-mini",
    )


async def test_model_driven_group_without_model_is_rejected_and_rolled_back(
    api_app, isolated_engine
) -> None:
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add_all(
            [
                User(user_id=USER, role=Role.CONTRIBUTOR),
                User(user_id="dev-admin", role=Role.ADMIN),
            ]
        )
        await seed.commit()
        dataset_id, tasks = await _benchmark(seed, count=1)

    async def independent_session():
        async with factory() as db:
            try:
                yield db
                await db.commit()
            except Exception:
                await db.rollback()
                raise

    previous = api_app.dependency_overrides[get_session]
    api_app.dependency_overrides[get_session] = independent_session
    transport = httpx.ASGITransport(app=api_app)
    try:
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as independent_client:
            credential = await independent_client.post(
                "/settings/credentials",
                json={
                    "provider": "openai",
                    "kind": "api_key",
                    "label": "missing group model",
                    "secret": "sk-proj-" + "M8vQ2rL" * 7,
                },
                headers=as_user(USER),
            )
            assert credential.status_code == 201, credential.text
            response = await independent_client.post(
                "/run-groups",
                json={
                    "dataset_id": str(dataset_id),
                    "selection": {
                        "mode": "subset",
                        "task_ids": [str(tasks[0].task_id)],
                    },
                    "idempotency_key": "missing-model",
                    "run": {"agents": ["codex"]},
                },
                headers=as_user(USER),
            )
    finally:
        api_app.dependency_overrides[get_session] = previous

    assert response.status_code == 409
    assert response.json()["detail"] == (
        "model-driven harness codex resolved without a model"
    )
    async with factory() as verify:
        assert (
            await verify.scalar(
                sa.select(sa.func.count())
                .select_from(RunGroup)
                .where(RunGroup.idempotency_key == "missing-model")
            )
            == 0
        )
        assert (
            await verify.scalar(
                sa.select(sa.func.count())
                .select_from(JobSubmission)
                .where(JobSubmission.submitted_by == USER)
            )
            == 0
        )


async def test_credentialless_group_targets_allow_missing_models(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    response = await client.post(
        "/run-groups",
        json={
            "dataset_id": str(dataset_id),
            "selection": {
                "mode": "subset",
                "task_ids": [str(tasks[0].task_id)],
            },
            "idempotency_key": "credentialless-targets",
            "run": {"agents": ["nop", "oracle"]},
        },
        headers=as_user(USER),
    )

    assert response.status_code == 202, response.text
    assert response.json()["target_count"] == 2


async def test_group_refuses_children_with_different_resolved_plans(
    api_app, isolated_engine, monkeypatch
) -> None:
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add_all(
            [
                User(user_id=USER, role=Role.CONTRIBUTOR),
                User(user_id="dev-admin", role=Role.ADMIN),
            ]
        )
        await seed.commit()
        dataset_id, tasks = await _benchmark(seed, count=2)
    calls = 0

    async def divergent_sandbox(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        return "gcpbatch", {
            "project_id": "project-a" if calls == 1 else "project-b",
            "region": "us-east1",
        }

    monkeypatch.setattr("ge_api.routers.run_groups.resolve_sandbox", divergent_sandbox)

    async def independent_session():
        async with factory() as db:
            try:
                yield db
                await db.commit()
            except Exception:
                await db.rollback()
                raise

    previous = api_app.dependency_overrides[get_session]
    api_app.dependency_overrides[get_session] = independent_session
    transport = httpx.ASGITransport(app=api_app)
    try:
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as independent_client:
            response = await independent_client.post(
                "/run-groups",
                json=_request(dataset_id, tasks, key="divergent-plan"),
                headers=as_user(USER),
            )
    finally:
        api_app.dependency_overrides[get_session] = previous

    assert response.status_code == 409
    assert response.json()["detail"] == (
        "child jobs resolved to different execution plans"
    )
    async with factory() as verify:
        assert (
            await verify.scalar(
                sa.select(sa.func.count())
                .select_from(RunGroup)
                .where(RunGroup.idempotency_key == "divergent-plan")
            )
            == 0
        )
        assert (
            await verify.scalar(
                sa.select(sa.func.count())
                .select_from(JobSubmission)
                .where(JobSubmission.submitted_by == USER)
            )
            == 0
        )


async def test_grouped_children_do_not_enter_the_ordinary_active_scope(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    first_group = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="parallel-group-one"),
        headers=as_user(USER),
    )
    second_group = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="parallel-group-two"),
        headers=as_user(USER),
    )
    assert first_group.status_code == 202, first_group.text
    assert second_group.status_code == 202, second_group.text
    first_child = first_group.json()["children"][0]["job_id"]
    second_child = second_group.json()["children"][0]["job_id"]
    assert first_child != second_child

    active = await client.get(
        "/jobs/active",
        params={"task_id": str(tasks[0].task_id)},
        headers=as_user(USER),
    )
    assert active.status_code == 404, active.text

    ordinary = await client.post(
        "/jobs",
        json={
            "task_id": str(tasks[0].task_id),
            "agents": ["nop"],
            "n_attempts": 4,
            "sandbox": {"provider": "docker"},
        },
        headers=as_user(USER),
    )
    assert ordinary.status_code == 202, ordinary.text
    ordinary_id = ordinary.json()["job_id"]
    assert ordinary_id not in {first_child, second_child}

    resolved = await client.get(
        "/jobs/active",
        params={"task_id": str(tasks[0].task_id)},
        headers=as_user(USER),
    )
    first_read = await client.get(
        f"/run-groups/{first_group.json()['group_id']}", headers=as_user(USER)
    )
    second_read = await client.get(
        f"/run-groups/{second_group.json()['group_id']}", headers=as_user(USER)
    )

    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["job_id"] == ordinary_id
    assert first_read.json()["children"][0]["job_id"] == first_child
    assert second_read.json()["children"][0]["job_id"] == second_child
