"""A benchmark Harbor-checks sweep: one enqueue per ended job, and who may press."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from run_groups_api_support import _benchmark, _digest
from sqlalchemy.exc import IntegrityError
from test_harbor_checks_api import _claude

from ge_api.db.tables import (
    CustomBenchmark,
    CustomBenchmarkTask,
    HarborCheckRun,
    HarborCheckSweep,
    JobGatewayRoute,
    JobSubmission,
    PluginSettings,
    Task,
    User,
    UserCredential,
)
from ge_api.services.gate import GATE_KIND
from ge_api.services.harbor_check_sweeps import (
    SweepRuntime,
    advance_harbor_check_sweep,
    reconcile_harbor_check_sweeps,
)
from ge_api.services.harbor_checks import record_harbor_checks
from ge_api.testing import allow_only_lanes, as_user
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.ports.identity import Role
from ge_core.ports.meter import CeilingDecision, SpendRefused
from ge_core.ports.runner import RunStatus


def _patch_lane(monkeypatch) -> None:
    """Admit every sweep task on a fixed lane, as the single-task press tests do."""

    async def admit(selection, *, task, gateway=None, **_kwargs):
        """Return the lane the press asked for, with the estate a Batch job stores."""
        return selection.provider, {"project_id": "p", "region": "r"}

    monkeypatch.setattr("ge_api.services.harbor_check_sweeps.resolve_sandbox", admit)


async def _admin_pick(session, user_id: str) -> None:
    """The admin-saved Harbor checks pick, not the presser's own row."""
    credential = await _claude(session, user_id, pick=False)
    session.add(
        PluginSettings(
            plugin="harbor-checks",
            launch="admins",
            agent="claude-code",
            model="anthropic/claude-sonnet-5-5",
            picked_model="claude-sonnet-5-5",
            credential_id=credential.credential_id,
            agent_options={},
        )
    )
    await session.flush()


async def _jobs(session) -> list[JobSubmission]:
    """Every gate job this test has queued."""
    return list(
        await session.scalars(
            sa.select(JobSubmission).where(JobSubmission.kind == GATE_KIND)
        )
    )


async def test_a_non_admin_cannot_press_harbor_checks_on_a_library_benchmark(
    client, session, users
) -> None:
    """A library benchmark press is admin-only; a contributor queues nothing."""
    response = await client.post(
        f"/datasets/{uuid4()}/harbor-checks",
        headers=as_user(users["contributor"]),
        json={"selection": {"mode": "all"}},
    )

    assert response.status_code == 403, response.text
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(HarborCheckSweep))
        == 0
    )


async def test_one_ended_job_enqueues_the_next_task_once(
    client, session, users, api_app, monkeypatch
) -> None:
    """The job-ended write and the reconcile each try once; only one queues the next."""
    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    dataset_id, tasks = await _benchmark(session, count=2)
    await _admin_pick(session, users["admin"])

    response = await client.post(
        f"/datasets/{dataset_id}/harbor-checks",
        headers=as_user(users["admin"]),
        json={"selection": {"mode": "all"}},
    )

    assert response.status_code == 202, response.text
    body = response.json()
    assert body["status"] == "running"
    assert [task["task_id"] for task in body["tasks"]] == [
        str(task.task_id) for task in tasks
    ]
    first = await _jobs(session)
    assert len(first) == 1
    await record_harbor_checks(
        session, first[0].job_id, run_status=RunStatus.FAILED, output_dir=None
    )
    services = api_app.state.services
    assert await advance_harbor_check_sweep(session, services, first[0].job_id) == 1
    assert await advance_harbor_check_sweep(session, services, first[0].job_id) == 0
    assert await reconcile_harbor_check_sweeps(session, services) == 0
    assert len(await _jobs(session)) == 2
    recorded = await session.get(HarborCheckRun, first[0].job_id)
    assert recorded.passed is False


async def test_a_spend_ceiling_refusal_stops_the_sweep(
    client, session, users, api_app, monkeypatch
) -> None:
    """A ceiling refusal stops the sweep and says why; later tasks are not queued."""
    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    dataset_id, _tasks = await _benchmark(session, count=3)
    await _admin_pick(session, users["admin"])
    calls = {"n": 0}

    async def ceiling(meter, *, user_id, estimated_usd):
        """Allow the first task and refuse every later one."""
        calls["n"] += 1
        if calls["n"] == 1:
            return None
        raise SpendRefused(
            CeilingDecision(
                allowed=False,
                estimated_usd=estimated_usd,
                reason="over the Harbor checks ceiling",
            )
        )

    monkeypatch.setattr("ge_api.services.harbor_checks.enforce_ceiling", ceiling)
    response = await client.post(
        f"/datasets/{dataset_id}/harbor-checks",
        headers=as_user(users["admin"]),
        json={"selection": {"mode": "all"}},
    )
    assert response.status_code == 202, response.text
    first = await _jobs(session)
    await record_harbor_checks(
        session, first[0].job_id, run_status=RunStatus.SUCCEEDED, output_dir=None
    )

    assert (
        await advance_harbor_check_sweep(
            session, api_app.state.services, first[0].job_id
        )
        == 0
    )
    sweep = await session.get(HarborCheckSweep, response.json()["sweep_id"])
    assert sweep.status == "stopped"
    assert sweep.stop_reason == "over the Harbor checks ceiling"


async def test_an_admin_runs_another_users_private_benchmark(
    client, session, users, api_app, monkeypatch
) -> None:
    """An admin press keeps the admin bit, so another user's task is queued."""
    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    task = Task(
        org="ticket-154",
        name=f"private-{uuid4().hex[:8]}",
        version=1,
        digest=_digest(f"private-{uuid4()}"),
        archive_digest=_digest(f"archive-{uuid4()}"),
        contributor_id=users["contributor"],
        title="Private task",
        domain="testing",
        provenance=TaskProvenance.CONTRIBUTED,
    )
    benchmark = CustomBenchmark(
        owner_id=users["contributor"],
        name="Private benchmark",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add_all([task, benchmark])
    await session.flush()
    session.add(
        CustomBenchmarkTask(
            benchmark_id=benchmark.benchmark_id,
            ordinal=0,
            task_id=task.task_id,
            task_digest=task.digest,
        )
    )
    await _claude(session, users["admin"])
    await session.commit()

    response = await client.post(
        f"/custom-benchmarks/{benchmark.benchmark_id}/harbor-checks",
        headers=as_user(users["admin"]),
        json={"selection": {"mode": "all"}},
    )

    assert response.status_code == 202, response.text
    assert response.json()["tasks"][0]["state"] == "running"
    assert len(await _jobs(session)) == 1


async def test_one_benchmark_cannot_have_two_running_sweeps(
    client, session, users, api_app, monkeypatch
) -> None:
    """A second running row for the same benchmark is refused."""
    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    dataset_id, _tasks = await _benchmark(session, count=1)
    await _admin_pick(session, users["admin"])
    response = await client.post(
        f"/datasets/{dataset_id}/harbor-checks",
        headers=as_user(users["admin"]),
        json={"selection": {"mode": "all"}},
    )
    assert response.status_code == 202, response.text
    sweep = await session.get(HarborCheckSweep, response.json()["sweep_id"])
    session.add(
        HarborCheckSweep(
            source_kind=sweep.source_kind,
            source_id=sweep.source_id,
            pressed_by=sweep.pressed_by,
            submitted_by=sweep.submitted_by,
            agent=sweep.agent,
            model=sweep.model,
            picked_model=sweep.picked_model,
            agent_options=dict(sweep.agent_options or {}),
            credential_id=sweep.credential_id,
            environment=sweep.environment,
            estimated_usd=sweep.estimated_usd,
            publish_images=sweep.publish_images,
            task_ids=list(sweep.task_ids),
        )
    )

    with pytest.raises(IntegrityError):
        await session.flush()


async def test_a_non_owner_cannot_check_someone_elses_published_task(
    client, session, users
) -> None:
    """A published benchmark still refuses a task the presser may not run."""
    task = Task(
        org="ticket-154",
        name=f"public-{uuid4().hex[:8]}",
        version=1,
        digest=_digest(f"public-{uuid4()}"),
        archive_digest=_digest(f"archive-{uuid4()}"),
        contributor_id=users["admin"],
        title="Published task",
        domain="testing",
        provenance=TaskProvenance.CONTRIBUTED,
    )
    benchmark = CustomBenchmark(
        owner_id=users["admin"],
        name="Published benchmark",
        visibility="public",
        published_at=datetime.now(UTC),
        published_by=users["admin"],
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add_all([task, benchmark])
    await session.flush()
    session.add(
        CustomBenchmarkTask(
            benchmark_id=benchmark.benchmark_id,
            ordinal=0,
            task_id=task.task_id,
            task_digest=task.digest,
        )
    )
    await session.commit()

    response = await client.post(
        f"/custom-benchmarks/{benchmark.benchmark_id}/harbor-checks",
        headers=as_user(users["contributor"]),
        json={"selection": {"mode": "all"}},
    )

    assert response.status_code == 409, response.text
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(HarborCheckSweep))
        == 0
    )


async def test_a_task_that_already_passed_keeps_its_card(
    client, session, users, api_app, monkeypatch
) -> None:
    """A second press lists the passing card instead of skipping the task."""
    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    dataset_id, _tasks = await _benchmark(session, count=1)
    await _admin_pick(session, users["admin"])
    first = await client.post(
        f"/datasets/{dataset_id}/harbor-checks",
        headers=as_user(users["admin"]),
        json={"selection": {"mode": "all"}},
    )
    assert first.status_code == 202, first.text
    job = (await _jobs(session))[0]
    job.status = RunStatus.SUCCEEDED
    run = await session.get(HarborCheckRun, job.job_id)
    assert run is not None
    run.passed = True
    run.recorded_at = datetime.now(UTC)
    await session.commit()
    assert (
        await advance_harbor_check_sweep(session, api_app.state.services, job.job_id)
        == 0
    )
    await session.commit()

    again = await client.post(
        f"/datasets/{dataset_id}/harbor-checks",
        headers=as_user(users["admin"]),
        json={"selection": {"mode": "all"}},
    )

    assert again.status_code == 202, again.text
    assert again.json()["tasks"][0]["state"] == "passed"
    assert len(await _jobs(session)) == 1


async def test_a_different_selection_does_not_join_the_running_sweep(
    client, session, users, api_app, monkeypatch
) -> None:
    """A second press joins the sweep only when it is the same tasks and presser."""
    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    dataset_id, tasks = await _benchmark(session, count=2)
    await _admin_pick(session, users["admin"])
    headers = as_user(users["admin"])
    first = await client.post(
        f"/datasets/{dataset_id}/harbor-checks",
        headers=headers,
        json={"selection": {"mode": "all"}},
    )
    assert first.status_code == 202, first.text

    other = await client.post(
        f"/datasets/{dataset_id}/harbor-checks",
        headers=headers,
        json={"selection": {"mode": "subset", "task_ids": [str(tasks[0].task_id)]}},
    )
    retry = await client.post(
        f"/datasets/{dataset_id}/harbor-checks",
        headers=headers,
        json={"selection": {"mode": "all"}},
    )

    assert other.status_code == 409, other.text
    assert "already running" in other.json()["detail"]
    assert retry.status_code == 202, retry.text
    assert retry.json()["sweep_id"] == first.json()["sweep_id"]
    assert len(retry.json()["tasks"]) == 2


async def test_a_stopped_sweep_does_not_leave_later_tasks_waiting(
    client, session, users, api_app, monkeypatch
) -> None:
    """A ceiling stop marks the refused task and every later one, not waiting."""
    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    dataset_id, _tasks = await _benchmark(session, count=3)
    await _admin_pick(session, users["admin"])
    headers = as_user(users["admin"])

    async def ceiling(meter, *, user_id, estimated_usd):
        """Allow the first task and refuse every later one."""
        if ceiling.calls == 0:
            ceiling.calls += 1
            return None
        raise SpendRefused(
            CeilingDecision(
                allowed=False,
                estimated_usd=estimated_usd,
                reason="over the Harbor checks ceiling",
            )
        )

    ceiling.calls = 0
    monkeypatch.setattr("ge_api.services.harbor_checks.enforce_ceiling", ceiling)
    started = await client.post(
        f"/datasets/{dataset_id}/harbor-checks",
        headers=headers,
        json={"selection": {"mode": "all"}},
    )
    assert started.status_code == 202, started.text
    first = await _jobs(session)
    await record_harbor_checks(
        session, first[0].job_id, run_status=RunStatus.SUCCEEDED, output_dir=None
    )
    assert (
        await advance_harbor_check_sweep(
            session, api_app.state.services, first[0].job_id
        )
        == 0
    )
    await session.commit()
    stopped = await client.get(f"/datasets/{dataset_id}/harbor-checks", headers=headers)
    assert [task["state"] for task in stopped.json()["tasks"]] == [
        "failed",
        "stopped",
        "stopped",
    ]


async def test_a_cancelled_sweep_does_not_leave_later_tasks_waiting(
    client, session, users, api_app, monkeypatch
) -> None:
    """Cancel marks the tasks it will not queue, and the in-flight one stays running."""
    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    dataset_id, _tasks = await _benchmark(session, count=3)
    await _admin_pick(session, users["admin"])
    headers = as_user(users["admin"])
    running = await client.post(
        f"/datasets/{dataset_id}/harbor-checks",
        headers=headers,
        json={"selection": {"mode": "all"}},
    )
    assert running.status_code == 202, running.text

    cancelled = await client.post(
        f"/datasets/{dataset_id}/harbor-checks/cancel", headers=headers
    )

    assert cancelled.status_code == 202, cancelled.text
    assert [task["state"] for task in cancelled.json()["tasks"]] == [
        "running",
        "cancelled",
        "cancelled",
    ]


async def test_a_gateway_pick_queues_sweep_tasks_through_the_gateway(
    client, session, users, api_app, tmp_path, monkeypatch
) -> None:
    """Gateway picks pass the harness registry on initial press and continuation."""
    from test_harbor_checks_api import _save_pick
    from test_jobs_api import _with_deepseek_byok

    from ge_api.deps import get_harness_registry
    from ge_worker.service import JobService

    allow_only_lanes(api_app, "docker")
    _patch_lane(monkeypatch)
    key = await _with_deepseek_byok(api_app, session, tmp_path)
    await _save_pick(
        session,
        key.user_id,
        key.credential_id,
        agent="goose",
        model="deepseek/deepseek-flash",
        picked_model="deepseek/deepseek-flash",
    )
    tasks = []
    for index, name in enumerate(("gw-one", "gw-two")):
        task = Task(
            task_id=uuid4(),
            org="gw",
            name=name,
            version=1,
            digest=_digest(f"gw-task-{index}"),
            archive_digest=_digest(f"gw-bundle-{index}"),
            contributor_id=key.user_id,
            title=f"Gateway {name}",
            domain="testing",
            visibility="private",
            provenance=TaskProvenance.CONTRIBUTED,
            difficulty="medium",
            category="coding",
        )
        session.add(task)
        tasks.append(task)
    benchmark = CustomBenchmark(
        benchmark_id=uuid4(),
        owner_id=key.user_id,
        name="Gateway Sweep",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add(benchmark)
    await session.flush()
    for ordinal, task in enumerate(tasks):
        session.add(
            CustomBenchmarkTask(
                benchmark_id=benchmark.benchmark_id,
                ordinal=ordinal,
                task_id=task.task_id,
                task_digest=task.digest,
            )
        )
    await session.commit()

    started = await client.post(
        f"/custom-benchmarks/{benchmark.benchmark_id}/harbor-checks",
        headers=as_user(key.user_id),
        json={"selection": {"mode": "all"}},
    )
    assert started.status_code == 202, started.text
    first = started.json()
    assert first["status"] == "running"
    assert [task["state"] for task in first["tasks"]] == ["running", "waiting"]

    first_job_id = first["tasks"][0]["job_id"]
    assert first_job_id is not None
    route_one = await session.get(JobGatewayRoute, first_job_id)
    assert route_one is not None and route_one.credential_id == key.credential_id

    registry = await api_app.dependency_overrides[get_harness_registry]()
    await record_harbor_checks(
        session, first_job_id, run_status=RunStatus.SUCCEEDED, output_dir=None
    )
    worker = object.__new__(JobService)
    worker._services = api_app.state.services
    worker._model_catalogs = api_app.state.model_catalogs
    worker._sessionmaker = api_app.state.sessionmaker
    monkeypatch.setattr(
        worker, "_harness_registry", lambda: _return_async(registry), raising=False
    )
    await worker._advance_harbor_check_sweep(session, first_job_id)
    await session.commit()

    second = await client.get(
        f"/custom-benchmarks/{benchmark.benchmark_id}/harbor-checks",
        headers=as_user(key.user_id),
    )
    assert second.status_code == 200, second.text
    assert [task["state"] for task in second.json()["tasks"]] == ["failed", "running"]
    second_job_id = second.json()["tasks"][1]["job_id"]
    route_two = await session.get(JobGatewayRoute, second_job_id)
    assert route_two is not None and route_two.credential_id == key.credential_id


async def _return_async(value):
    """Return *value* from an async stub."""
    return value


async def _custom_benchmark(
    session, owner_id: str, name: str, *, count: int = 2
) -> tuple[UUID, list[Task]]:
    """A custom benchmark owned by *owner_id* holding *count* tasks."""
    tasks = []
    for index in range(count):
        task = Task(
            task_id=uuid4(),
            org=f"bench-{name}",
            name=f"task-{index}",
            version=1,
            digest=_digest(f"{name}-task-{index}"),
            archive_digest=_digest(f"{name}-bundle-{index}"),
            contributor_id=owner_id,
            title=f"{name} {index}",
            domain="testing",
            visibility="private",
            provenance=TaskProvenance.CONTRIBUTED,
            difficulty="medium",
            category="coding",
        )
        session.add(task)
        tasks.append(task)
    benchmark = CustomBenchmark(
        benchmark_id=uuid4(),
        owner_id=owner_id,
        name=name,
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add(benchmark)
    await session.flush()
    for ordinal, task in enumerate(tasks):
        session.add(
            CustomBenchmarkTask(
                benchmark_id=benchmark.benchmark_id,
                ordinal=ordinal,
                task_id=task.task_id,
                task_digest=task.digest,
            )
        )
    return benchmark.benchmark_id, tasks


async def test_reconcile_ignores_sweeps_waiting_on_another_deployment(
    client, session, users, api_app, monkeypatch
) -> None:
    """Reconciliation skips sweeps whose current job belongs to another deployment."""
    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    await _claude(session, users["admin"])
    headers = as_user(users["admin"])
    local_bm, _ = await _custom_benchmark(session, users["admin"], "dep-local")
    other_bm, _ = await _custom_benchmark(session, users["admin"], "dep-other")

    first = await client.post(
        f"/custom-benchmarks/{local_bm}/harbor-checks",
        headers=headers,
        json={"selection": {"mode": "all"}},
    )
    second = await client.post(
        f"/custom-benchmarks/{other_bm}/harbor-checks",
        headers=headers,
        json={"selection": {"mode": "all"}},
    )
    assert first.status_code == 202 and second.status_code == 202

    job_local = await session.get(JobSubmission, first.json()["tasks"][0]["job_id"])
    job_other = await session.get(JobSubmission, second.json()["tasks"][0]["job_id"])
    assert job_local is not None and job_other is not None
    job_local.deployment = "local"
    job_other.deployment = "other"
    job_local.status = RunStatus.FAILED
    job_other.status = RunStatus.FAILED
    await session.flush()

    moved = await reconcile_harbor_check_sweeps(
        session, api_app.state.services, runtime=SweepRuntime(deployment="local")
    )
    assert moved == 1
    sweep_local = await session.get(HarborCheckSweep, first.json()["sweep_id"])
    sweep_other = await session.get(HarborCheckSweep, second.json()["sweep_id"])
    assert sweep_local is not None and sweep_local.next_index == 1
    assert sweep_other is not None and sweep_other.next_index == 0


async def test_reconcile_commits_each_sweep_independently(
    client, session, users, api_app, monkeypatch
) -> None:
    """An unexpected failure advancing one sweep does not roll back an earlier sweep."""
    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    await _claude(session, users["admin"])
    headers = as_user(users["admin"])
    bm_one, _ = await _custom_benchmark(session, users["admin"], "iso-one")
    bm_two, _ = await _custom_benchmark(session, users["admin"], "iso-two")

    first = await client.post(
        f"/custom-benchmarks/{bm_one}/harbor-checks",
        headers=headers,
        json={"selection": {"mode": "all"}},
    )
    second = await client.post(
        f"/custom-benchmarks/{bm_two}/harbor-checks",
        headers=headers,
        json={"selection": {"mode": "all"}},
    )
    assert first.status_code == 202 and second.status_code == 202

    job_one = await session.get(JobSubmission, first.json()["tasks"][0]["job_id"])
    job_two = await session.get(JobSubmission, second.json()["tasks"][0]["job_id"])
    assert job_one is not None and job_two is not None
    job_one.status = RunStatus.FAILED
    job_two.status = RunStatus.FAILED
    await session.commit()

    failing_sweep_id = UUID(second.json()["sweep_id"])
    real_advance = advance_harbor_check_sweep

    async def flaky_advance(
        s, services, ended_job_id, *, sweep_id=None, runtime=None
    ) -> int:
        """Advance the first sweep and raise on the second."""
        if sweep_id == failing_sweep_id:
            raise RuntimeError("transient second-sweep error")
        return await real_advance(
            s, services, ended_job_id, sweep_id=sweep_id, runtime=runtime
        )

    monkeypatch.setattr(
        "ge_api.services.harbor_check_sweeps.advance_harbor_check_sweep",
        flaky_advance,
    )
    from ge_worker.service import JobService

    worker = object.__new__(JobService)
    worker._services = api_app.state.services
    worker._model_catalogs = api_app.state.model_catalogs
    worker._sessionmaker = api_app.state.sessionmaker

    async def fake_registry():
        """Skip DB snapshot lookups inside the isolation unit test."""
        return None

    monkeypatch.setattr(worker, "_harness_registry", fake_registry)

    moved = await worker.continue_harbor_check_sweeps()
    assert moved == 1

    async with api_app.state.sessionmaker() as verify_session:
        s1 = await verify_session.get(HarborCheckSweep, first.json()["sweep_id"])
        s2 = await verify_session.get(HarborCheckSweep, second.json()["sweep_id"])
        assert s1 is not None and s1.next_index == 1
        assert s2 is not None and s2.next_index == 0


async def test_revoked_credential_stops_sweep_after_recording_completed_check(
    client, session, users, api_app, monkeypatch
) -> None:
    """Mid-sweep credential revocation stops the sweep instead of rolling back."""
    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    dataset_id, _tasks = await _benchmark(session, count=2)
    await _admin_pick(session, users["admin"])
    started = await client.post(
        f"/datasets/{dataset_id}/harbor-checks",
        headers=as_user(users["admin"]),
        json={"selection": {"mode": "all"}},
    )
    assert started.status_code == 202, started.text
    first_job_id = UUID(started.json()["tasks"][0]["job_id"])

    await session.execute(
        sa.update(UserCredential)
        .where(UserCredential.user_id == users["admin"])
        .values(revoked_at=datetime.now(UTC))
    )
    await record_harbor_checks(
        session, first_job_id, run_status=RunStatus.SUCCEEDED, output_dir=None
    )
    moved = await advance_harbor_check_sweep(
        session, api_app.state.services, first_job_id
    )
    assert moved == 0
    run = await session.get(HarborCheckRun, first_job_id)
    assert run is not None and run.recorded_at is not None
    sweep = await session.get(HarborCheckSweep, started.json()["sweep_id"])
    assert sweep is not None and sweep.status == "stopped"
    assert sweep.stop_reason is not None


async def test_demoted_presser_stops_sweep_without_admin_privileges(
    client, session, users, api_app, monkeypatch
) -> None:
    """Demoting the presser after task 1 stops remaining sweep tasks."""
    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    bm_id, _ = await _custom_benchmark(
        session, users["contributor"], "demoted-presser", count=2
    )
    await _claude(session, users["admin"])
    started = await client.post(
        f"/custom-benchmarks/{bm_id}/harbor-checks",
        headers=as_user(users["admin"]),
        json={"selection": {"mode": "all"}},
    )
    assert started.status_code == 202, started.text
    first_job_id = UUID(started.json()["tasks"][0]["job_id"])

    await session.execute(
        sa.update(User)
        .where(User.user_id == users["admin"])
        .values(role=Role.CONTRIBUTOR)
    )
    await record_harbor_checks(
        session, first_job_id, run_status=RunStatus.SUCCEEDED, output_dir=None
    )
    moved = await advance_harbor_check_sweep(
        session, api_app.state.services, first_job_id
    )
    assert moved == 0
    sweep = await session.get(HarborCheckSweep, started.json()["sweep_id"])
    assert sweep is not None and sweep.status == "stopped"
    assert len(await _jobs(session)) == 1


async def test_unprivileged_reader_does_not_see_payer_balance_in_stop_reason(
    client, session, users, api_app, monkeypatch
) -> None:
    """Dollar balance details in SpendRefused stop_reason are hidden from non-owners."""
    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    dataset_id, _tasks = await _benchmark(session, count=2)
    await _admin_pick(session, users["admin"])
    calls = {"n": 0}

    async def ceiling(meter, *, user_id, estimated_usd):
        """Allow task 1 then report remaining balance on task 2."""
        calls["n"] += 1
        if calls["n"] == 1:
            return None
        raise SpendRefused(
            CeilingDecision(
                allowed=False,
                estimated_usd=estimated_usd,
                reason="estimated $2.00 exceeds the remaining balance of $0.50",
            )
        )

    monkeypatch.setattr("ge_api.services.harbor_checks.enforce_ceiling", ceiling)
    started = await client.post(
        f"/datasets/{dataset_id}/harbor-checks",
        headers=as_user(users["admin"]),
        json={"selection": {"mode": "all"}},
    )
    assert started.status_code == 202, started.text
    first_job_id = UUID(started.json()["tasks"][0]["job_id"])
    await record_harbor_checks(
        session, first_job_id, run_status=RunStatus.SUCCEEDED, output_dir=None
    )
    await advance_harbor_check_sweep(session, api_app.state.services, first_job_id)
    await session.flush()

    public_view = await client.get(
        f"/datasets/{dataset_id}/harbor-checks",
        headers=as_user(users["contributor"]),
    )
    admin_view = await client.get(
        f"/datasets/{dataset_id}/harbor-checks",
        headers=as_user(users["admin"]),
    )
    assert public_view.status_code == 200 and admin_view.status_code == 200
    assert "$0.50" not in (public_view.json()["stop_reason"] or "")
    assert "$2.00" not in (public_view.json()["stop_reason"] or "")
    assert "$0.50" in (admin_view.json()["stop_reason"] or "")


async def test_concurrent_sweeps_over_shared_task_enqueue_one_active_check(
    isolated_engine, api_app, monkeypatch
) -> None:
    """Two concurrent sweeps sharing an idle task enqueue one job and adopt it."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import User
    from ge_api.services.harbor_check_sweeps import start_harbor_check_sweep
    from ge_core.ports.identity import Principal

    allow_only_lanes(api_app, "gcpbatch")
    services = api_app.state.services
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    owner = f"race-owner-{uuid4().hex[:8]}"
    async with factory() as seed, seed.begin():
        seed.add(User(user_id=owner, role=Role.CONTRIBUTOR, display_name="Race"))
        await seed.flush()
        cred = await _claude(seed, owner)
        task = Task(
            task_id=uuid4(),
            org="race-org",
            name=f"shared-{uuid4().hex[:8]}",
            version=1,
            digest=_digest(f"race-task-{uuid4()}"),
            archive_digest=_digest(f"race-bundle-{uuid4()}"),
            contributor_id=owner,
            title="Shared race task",
            domain="testing",
            provenance=TaskProvenance.CONTRIBUTED,
            difficulty="medium",
            category="coding",
        )
        bm1 = CustomBenchmark(
            benchmark_id=uuid4(),
            owner_id=owner,
            name="Race BM 1",
            domain_keys=["software_computing"],
            capability_keys=["coding_software_maintenance"],
            taxonomy_version="v1",
        )
        bm2 = CustomBenchmark(
            benchmark_id=uuid4(),
            owner_id=owner,
            name="Race BM 2",
            domain_keys=["software_computing"],
            capability_keys=["coding_software_maintenance"],
            taxonomy_version="v1",
        )
        seed.add_all([task, bm1, bm2])
        await seed.flush()
        assert cred.credential_id is not None

    barrier = asyncio.Barrier(2)

    async def synchronized_admit(selection, *, task, gateway=None, **_kwargs):
        """Hold both concurrent enqueues past `_latest` so both attempt insert."""
        await asyncio.wait_for(barrier.wait(), timeout=15.0)
        return selection.provider, {"project_id": "p", "region": "r"}

    monkeypatch.setattr(
        "ge_api.services.harbor_check_sweeps.resolve_sandbox", synchronized_admit
    )
    principal = Principal(user_id=owner, role=Role.CONTRIBUTOR)

    async def press(source_id: UUID) -> UUID | None:
        """Start one sweep on its own independent session."""
        async with factory() as s:
            sweep = await start_harbor_check_sweep(
                s,
                services,
                principal,
                source_kind="custom",
                source_id=source_id,
                tasks=[task],
                estimated_usd=0.10,
            )
            await s.commit()
            return sweep.current_job_id

    first_job, second_job = await asyncio.gather(
        press(bm1.benchmark_id), press(bm2.benchmark_id)
    )
    assert first_job != second_job
    assert sum(1 for j in (first_job, second_job) if j is not None) == 1
    async with factory() as verify:
        jobs = list(
            await verify.scalars(
                sa.select(JobSubmission).where(JobSubmission.kind == GATE_KIND)
            )
        )
        assert len(jobs) == 1


async def test_cancelling_sweep_does_not_cancel_another_users_adopted_job(
    client, session, users, api_app, bundle_storage, tmp_path, monkeypatch
) -> None:
    """Foreign active checks show 'running elsewhere', aren't adopted, stay active."""
    from test_harbor_checks_api import _admit_on, _task

    from ge_api.services.harbor_check_sweeps import _can_cancel_job
    from ge_core.ports.identity import Principal

    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    _admit_on(monkeypatch, [], {"project_id": "p", "region": "r"})
    first = await _task(session, bundle_storage, tmp_path, users)
    second = Task(
        task_id=uuid4(),
        org="adopt-org",
        name=f"second-{uuid4().hex[:6]}",
        version=1,
        digest=_digest(f"adopt-second-{uuid4()}"),
        archive_digest=_digest(f"adopt-second-bundle-{uuid4()}"),
        contributor_id=users["contributor"],
        title="Second adopt task",
        domain="testing",
        visibility="private",
        provenance=TaskProvenance.CONTRIBUTED,
        difficulty="medium",
        category="coding",
    )
    session.add(second)
    benchmark = CustomBenchmark(
        benchmark_id=uuid4(),
        owner_id=users["contributor"],
        name="adopt-bm",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add(benchmark)
    await session.flush()
    for ordinal, task in enumerate((first, second)):
        session.add(
            CustomBenchmarkTask(
                benchmark_id=benchmark.benchmark_id,
                ordinal=ordinal,
                task_id=task.task_id,
                task_digest=task.digest,
            )
        )
    bm_id = benchmark.benchmark_id
    await _claude(session, users["admin"])
    await _claude(session, users["contributor"])

    direct = await client.post(
        f"/tasks/{first.task_id}/harbor-checks",
        headers=as_user(users["admin"]),
    )
    assert direct.status_code == 202, direct.text
    admin_job_id = UUID(direct.json()["run"]["job_id"])

    started = await client.post(
        f"/custom-benchmarks/{bm_id}/harbor-checks",
        headers=as_user(users["contributor"]),
        json={"selection": {"mode": "all"}},
    )
    assert started.status_code == 202, started.text
    assert started.json()["status"] == "running"
    assert started.json()["tasks"][0]["state"] == "running elsewhere"
    assert started.json()["tasks"][0]["job_id"] is None
    assert started.json()["tasks"][1]["state"] == "running"
    own_job_id = started.json()["tasks"][1]["job_id"]
    assert own_job_id is not None and own_job_id != str(admin_job_id)

    admin_job = await session.get(JobSubmission, admin_job_id)
    assert admin_job is not None
    assert not _can_cancel_job(
        admin_job, Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    )
    assert _can_cancel_job(
        admin_job, Principal(user_id=users["admin"], role=Role.ADMIN)
    )

    cancelled = await client.post(
        f"/custom-benchmarks/{bm_id}/harbor-checks/cancel",
        headers=as_user(users["contributor"]),
    )
    assert cancelled.status_code == 202, cancelled.text
    assert cancelled.json()["status"] == "cancelled"
    job = await session.get(JobSubmission, admin_job_id)
    assert job is not None and job.cancel_requested_at is None


async def test_custom_sweep_read_remains_accessible_after_benchmark_is_archived(
    client, session, users, api_app, monkeypatch
) -> None:
    """Archiving a custom benchmark still lets its viewer read the sweep status."""
    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    bm_id, _ = await _custom_benchmark(session, users["admin"], "arch-bm", count=1)
    await _claude(session, users["admin"])
    started = await client.post(
        f"/custom-benchmarks/{bm_id}/harbor-checks",
        headers=as_user(users["admin"]),
        json={"selection": {"mode": "all"}},
    )
    assert started.status_code == 202, started.text

    await session.execute(
        sa.update(CustomBenchmark)
        .where(CustomBenchmark.benchmark_id == bm_id)
        .values(archived_at=datetime.now(UTC))
    )
    read = await client.get(
        f"/custom-benchmarks/{bm_id}/harbor-checks",
        headers=as_user(users["admin"]),
    )
    assert read.status_code == 200, read.text
    assert read.json()["sweep_id"] == started.json()["sweep_id"]


async def test_cancel_private_custom_sweep_returns_404_not_403_to_outsider(
    client, session, users, api_app, monkeypatch
) -> None:
    """Non-owners get 404 on cancel regardless of whether an active sweep exists."""
    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    bm_id, _ = await _custom_benchmark(session, users["admin"], "priv-cancel", count=1)
    await _claude(session, users["admin"])
    started = await client.post(
        f"/custom-benchmarks/{bm_id}/harbor-checks",
        headers=as_user(users["admin"]),
        json={"selection": {"mode": "all"}},
    )
    assert started.status_code == 202, started.text

    outsider = await client.post(
        f"/custom-benchmarks/{bm_id}/harbor-checks/cancel",
        headers=as_user(users["contributor"]),
    )
    assert outsider.status_code == 404, outsider.text


async def test_failed_unstarted_launch_reports_failed_not_running_in_sweep_cards(
    client, session, users, api_app, monkeypatch
) -> None:
    """A job failed before recording a report card renders failed instead of running."""
    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    dataset_id, _ = await _benchmark(session, count=1)
    await _admin_pick(session, users["admin"])
    started = await client.post(
        f"/datasets/{dataset_id}/harbor-checks",
        headers=as_user(users["admin"]),
        json={"selection": {"mode": "all"}},
    )
    assert started.status_code == 202, started.text
    job_id = UUID(started.json()["tasks"][0]["job_id"])

    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == job_id)
        .values(status=RunStatus.FAILED)
    )
    await session.flush()

    card = await client.get(
        f"/datasets/{dataset_id}/harbor-checks",
        headers=as_user(users["admin"]),
    )
    assert card.status_code == 200, card.text
    assert card.json()["tasks"][0]["state"] == "failed"


async def test_library_sweep_works_when_admin_saved_pick_under_default_everyone(
    client, session, users, api_app, monkeypatch
) -> None:
    """Admin settings save under default Everyone mode enables library sweeps."""
    from test_harbor_checks_api import CLAUDE_PICK, _set_switch

    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    dataset_id, _ = await _benchmark(session, count=1)
    cred = await _claude(session, users["admin"], pick=False)
    await _set_switch(
        client,
        users,
        "everyone",
        **CLAUDE_PICK,
        credential_id=str(cred.credential_id),
    )

    started = await client.post(
        f"/datasets/{dataset_id}/harbor-checks",
        headers=as_user(users["admin"]),
        json={"selection": {"mode": "all"}},
    )
    assert started.status_code == 202, started.text
    assert started.json()["tasks"][0]["state"] == "running"


async def test_sweep_hides_private_tasks_no_longer_visible_to_viewer(
    client, session, users, api_app, monkeypatch
) -> None:
    """Removing a private task from a shared benchmark hides its historical card."""
    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    bm_id, _ = await _custom_benchmark(session, users["admin"], "shared-hide", count=1)
    private_task = Task(
        task_id=uuid4(),
        org="other-priv",
        name=f"secret-task-{uuid4().hex[:6]}",
        version=1,
        digest=_digest(f"priv-secret-{uuid4()}"),
        archive_digest=_digest(f"priv-secret-b-{uuid4()}"),
        contributor_id=users["contributor"],
        title="Secret task title",
        domain="testing",
        visibility=TaskVisibility.PRIVATE,
        provenance=TaskProvenance.CONTRIBUTED,
    )
    session.add(private_task)
    await session.flush()
    session.add(
        CustomBenchmarkTask(
            benchmark_id=bm_id,
            ordinal=1,
            task_id=private_task.task_id,
            task_digest=private_task.digest,
        )
    )
    await _claude(session, users["admin"])
    started = await client.post(
        f"/custom-benchmarks/{bm_id}/harbor-checks",
        headers=as_user(users["admin"]),
        json={"selection": {"mode": "all"}},
    )
    assert started.status_code == 202, started.text

    await session.execute(
        sa.delete(CustomBenchmarkTask).where(
            CustomBenchmarkTask.benchmark_id == bm_id,
            CustomBenchmarkTask.task_id == private_task.task_id,
        )
    )
    # A shared launch viewer still cannot read another author's removed private task.
    from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare

    session.add(
        CustomBenchmarkShare(
            benchmark_id=bm_id,
            user_id=users["reviewer"],
            can_edit=True,
            granted_by=users["admin"],
        )
    )
    await session.flush()
    view = await client.get(
        f"/custom-benchmarks/{bm_id}/harbor-checks",
        headers=as_user(users["reviewer"]),
    )
    assert view.status_code == 200, view.text
    names = [task["name"] for task in view.json()["tasks"]]
    assert private_task.name not in names
    task_ids = [task["task_id"] for task in view.json()["tasks"]]
    assert str(private_task.task_id) not in task_ids


async def test_reconcile_recovers_sweep_whose_job_ended_without_advance(
    client, session, users, api_app, monkeypatch
) -> None:
    """Positive reconcile recovery enqueues the next task after a terminal job."""
    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    dataset_id, _ = await _benchmark(session, count=2)
    await _admin_pick(session, users["admin"])
    started = await client.post(
        f"/datasets/{dataset_id}/harbor-checks",
        headers=as_user(users["admin"]),
        json={"selection": {"mode": "all"}},
    )
    assert started.status_code == 202, started.text
    first_job_id = UUID(started.json()["tasks"][0]["job_id"])

    await record_harbor_checks(
        session, first_job_id, run_status=RunStatus.SUCCEEDED, output_dir=None
    )
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == first_job_id)
        .values(status=RunStatus.SUCCEEDED)
    )
    await session.flush()

    assert await reconcile_harbor_check_sweeps(session, api_app.state.services) == 1
    assert len(await _jobs(session)) == 2


async def test_cancelled_sweep_ignores_terminal_advance_and_reconcile(
    client, session, users, api_app, monkeypatch
) -> None:
    """After cancelling a sweep, ending its in-flight job enqueues no later task."""
    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    dataset_id, _ = await _benchmark(session, count=2)
    await _admin_pick(session, users["admin"])
    headers = as_user(users["admin"])
    started = await client.post(
        f"/datasets/{dataset_id}/harbor-checks",
        headers=headers,
        json={"selection": {"mode": "all"}},
    )
    assert started.status_code == 202, started.text
    first_job_id = UUID(started.json()["tasks"][0]["job_id"])

    cancelled = await client.post(
        f"/datasets/{dataset_id}/harbor-checks/cancel", headers=headers
    )
    assert cancelled.status_code == 202, cancelled.text
    job = await session.get(JobSubmission, first_job_id)
    assert job is not None and job.cancel_requested_at is not None

    await record_harbor_checks(
        session, first_job_id, run_status=RunStatus.CANCELLED, output_dir=None
    )
    assert (
        await advance_harbor_check_sweep(session, api_app.state.services, first_job_id)
        == 0
    )
    assert await reconcile_harbor_check_sweeps(session, api_app.state.services) == 0
    assert len(await _jobs(session)) == 1


async def test_sweep_live_subject_follows_benchmark_read_access(
    client, session, users, api_app, monkeypatch
) -> None:
    """Sweeps notify `harbor_sweep:{source_id}` gated by benchmark read access."""
    from ge_api.services.identity import DatabasePrincipalRepository
    from ge_api.services.live_changes import readable_subjects

    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    dataset_id, _ = await _benchmark(session, count=1)
    bm_id, _ = await _custom_benchmark(session, users["admin"], "live-priv", count=1)

    triggers = set(
        await session.scalars(
            sa.text(
                "SELECT tgname FROM pg_trigger WHERE tgrelid = "
                "CAST('harbor_check_sweeps' AS regclass) "
                "AND tgname LIKE 'live_change_%'"
            )
        )
    )
    assert triggers == {"live_change_write", "live_change_update"}

    ds_subject = f"harbor_sweep:{dataset_id}"
    bm_subject = f"harbor_sweep:{bm_id}"
    for who, expected in (
        (users["admin"], {ds_subject, bm_subject}),
        (users["contributor"], {ds_subject}),
    ):
        viewer = await DatabasePrincipalRepository.read_principal(session, who)
        assert viewer is not None
        assert (
            await readable_subjects(session, viewer, [ds_subject, bm_subject])
            == expected
        )


async def test_presser_who_lost_custom_share_can_cancel_sweep_without_task_leak(
    client, session, users, api_app, monkeypatch
) -> None:
    """Revoking benchmark share still lets the original presser cancel cleanly."""
    from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare

    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    owner = users["admin"]
    presser = users["contributor"]
    outsider = users["reviewer"]
    await _claude(session, presser)

    tasks = []
    for suffix in ("share-one", "share-two"):
        task = Task(
            task_id=uuid4(),
            org="share-org",
            name=f"{suffix}-{uuid4().hex[:6]}",
            version=1,
            digest=_digest(suffix),
            archive_digest=_digest(f"bundle-{suffix}"),
            contributor_id=presser,
            title=suffix,
            domain="testing",
            visibility="private",
            provenance=TaskProvenance.CONTRIBUTED,
            difficulty="medium",
            category="coding",
        )
        session.add(task)
        tasks.append(task)
    bm = CustomBenchmark(
        benchmark_id=uuid4(),
        owner_id=owner,
        name="Private Shared Cancel",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add(bm)
    await session.flush()
    for ordinal, task in enumerate(tasks):
        session.add(
            CustomBenchmarkTask(
                benchmark_id=bm.benchmark_id,
                ordinal=ordinal,
                task_id=task.task_id,
                task_digest=task.digest,
            )
        )
    session.add(
        CustomBenchmarkShare(
            benchmark_id=bm.benchmark_id,
            user_id=presser,
            can_edit=True,
            granted_by=owner,
        )
    )
    await session.commit()

    started = await client.post(
        f"/custom-benchmarks/{bm.benchmark_id}/harbor-checks",
        headers=as_user(presser),
        json={"selection": {"mode": "all"}},
    )
    assert started.status_code == 202, started.text
    first_job_id = started.json()["tasks"][0]["job_id"]
    assert first_job_id is not None

    await session.execute(
        sa.delete(CustomBenchmarkShare).where(
            CustomBenchmarkShare.benchmark_id == bm.benchmark_id,
            CustomBenchmarkShare.user_id == presser,
        )
    )
    await session.commit()

    assert (
        await client.get(
            f"/custom-benchmarks/{bm.benchmark_id}/harbor-checks",
            headers=as_user(presser),
        )
    ).status_code == 404
    assert (
        await client.post(
            f"/custom-benchmarks/{bm.benchmark_id}/harbor-checks/cancel",
            headers=as_user(outsider),
        )
    ).status_code == 404

    cancelled = await client.post(
        f"/custom-benchmarks/{bm.benchmark_id}/harbor-checks/cancel",
        headers=as_user(presser),
    )
    assert cancelled.status_code == 202, cancelled.text
    body = cancelled.json()
    assert body["status"] == "cancelled"
    assert body["tasks"] == []
    job = await session.get(JobSubmission, first_job_id)
    assert job is not None and job.cancel_requested_at is not None


async def test_revoked_gateway_key_stops_sweep_with_credential_reason(
    client, session, users, api_app, tmp_path, monkeypatch
) -> None:
    """Revoking a gateway key mid-sweep stops the sweep rather than skipping."""
    assert users["contributor"] == "dev-contributor"
    from test_harbor_checks_api import _save_pick
    from test_jobs_api import _with_deepseek_byok

    from ge_api.deps import get_harness_registry
    from ge_api.services.harbor_checks import record_harbor_checks
    from ge_core.ports.runner import RunStatus
    from ge_worker.service import JobService

    allow_only_lanes(api_app, "docker")
    _patch_lane(monkeypatch)
    key = await _with_deepseek_byok(api_app, session, tmp_path)
    await _save_pick(
        session,
        key.user_id,
        key.credential_id,
        agent="goose",
        model="deepseek/deepseek-flash",
        picked_model="deepseek/deepseek-flash",
    )
    tasks = []
    for index, name in enumerate(("gw-rev-one", "gw-rev-two")):
        task = Task(
            task_id=uuid4(),
            org="gw-rev",
            name=name,
            version=1,
            digest=_digest(f"gw-rev-task-{index}"),
            archive_digest=_digest(f"gw-rev-bundle-{index}"),
            contributor_id=key.user_id,
            title=f"Gateway Rev {name}",
            domain="testing",
            visibility="private",
            provenance=TaskProvenance.CONTRIBUTED,
            difficulty="medium",
            category="coding",
        )
        session.add(task)
        tasks.append(task)
    bm = CustomBenchmark(
        benchmark_id=uuid4(),
        owner_id=key.user_id,
        name="Gateway Rev Sweep",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add(bm)
    await session.flush()
    for ordinal, task in enumerate(tasks):
        session.add(
            CustomBenchmarkTask(
                benchmark_id=bm.benchmark_id,
                ordinal=ordinal,
                task_id=task.task_id,
                task_digest=task.digest,
            )
        )
    await session.commit()

    started = await client.post(
        f"/custom-benchmarks/{bm.benchmark_id}/harbor-checks",
        headers=as_user(key.user_id),
        json={"selection": {"mode": "all"}},
    )
    assert started.status_code == 202, started.text
    first_job_id = started.json()["tasks"][0]["job_id"]
    assert first_job_id is not None

    registry = await api_app.dependency_overrides[get_harness_registry]()
    await record_harbor_checks(
        session, first_job_id, run_status=RunStatus.SUCCEEDED, output_dir=None
    )
    await session.execute(
        sa.update(UserCredential)
        .where(UserCredential.credential_id == key.credential_id)
        .values(revoked_at=datetime.now(UTC))
    )
    await session.commit()

    worker = object.__new__(JobService)
    worker._services = api_app.state.services
    worker._model_catalogs = api_app.state.model_catalogs
    worker._sessionmaker = api_app.state.sessionmaker
    monkeypatch.setattr(
        worker, "_harness_registry", lambda: _return_async(registry), raising=False
    )
    await worker._advance_harbor_check_sweep(session, first_job_id)
    await session.commit()

    after = await client.get(
        f"/custom-benchmarks/{bm.benchmark_id}/harbor-checks",
        headers=as_user(key.user_id),
    )
    assert after.status_code == 200, after.text
    body = after.json()
    assert body["status"] == "stopped"
    assert "revok" in (body["stop_reason"] or "").lower()
    assert [task["state"] for task in body["tasks"]] == ["failed", "stopped"]


async def test_cancel_sweep_does_not_deadlock_with_concurrent_job_completion(
    isolated_engine, api_app, monkeypatch
) -> None:
    """Interleaving sweep cancel and completion advance never deadlocks."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import User
    from ge_api.services.harbor_check_sweeps import (
        advance_harbor_check_sweep,
        cancel_harbor_check_sweep,
        start_harbor_check_sweep,
    )
    from ge_core.ports.identity import Principal

    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    monkeypatch.setattr(
        "ge_api.services.harbor_check_sweeps.resolve_sandbox",
        lambda selection, **_k: _return_async(
            (selection.provider, {"project_id": "p", "region": "r"})
        ),
    )
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    owner = f"dl-owner-{uuid4().hex[:8]}"
    async with factory() as seed, seed.begin():
        seed.add(User(user_id=owner, role=Role.CONTRIBUTOR, display_name="Deadlock"))
        await seed.flush()
        await _claude(seed, owner)
        tasks = [
            Task(
                task_id=uuid4(),
                org="dl-org",
                name=f"dl-{i}-{uuid4().hex[:6]}",
                version=1,
                digest=_digest(f"dl-{i}-{uuid4()}"),
                archive_digest=_digest(f"dl-b-{i}-{uuid4()}"),
                contributor_id=owner,
                title=f"DL {i}",
                domain="testing",
                provenance=TaskProvenance.CONTRIBUTED,
                difficulty="medium",
                category="coding",
            )
            for i in range(2)
        ]
        bm = CustomBenchmark(
            benchmark_id=uuid4(),
            owner_id=owner,
            name="Deadlock BM",
            domain_keys=["software_computing"],
            capability_keys=["coding_software_maintenance"],
            taxonomy_version="v1",
        )
        seed.add_all([*tasks, bm])
        await seed.flush()

    principal = Principal(user_id=owner, role=Role.CONTRIBUTOR)
    async with factory() as start_session:
        sweep = await start_harbor_check_sweep(
            start_session,
            api_app.state.services,
            principal,
            source_kind="custom",
            source_id=bm.benchmark_id,
            tasks=tasks,
            estimated_usd=0.10,
        )
        await start_session.commit()
        sweep_id = sweep.sweep_id
        job_id = sweep.current_job_id
        assert job_id is not None

    cancel_started = asyncio.Event()
    real_request_cancel = __import__(
        "ge_api.services.jobs", fromlist=["request_job_cancellation"]
    ).request_job_cancellation

    async def worker_path() -> int:
        """Lock job row first, wait for cancel to start, then advance."""
        async with factory() as ws:
            locked = await ws.scalar(
                sa.select(JobSubmission)
                .where(JobSubmission.job_id == job_id)
                .with_for_update()
            )
            assert locked is not None
            await cancel_started.wait()
            await asyncio.sleep(0.15)
            moved = await advance_harbor_check_sweep(
                ws, api_app.state.services, job_id, sweep_id=sweep_id
            )
            await ws.commit()
            return moved

    async def instrumented_request_cancel(s, job):
        """Signal worker that cancel reached job cancellation before locking job row."""
        cancel_started.set()
        return await real_request_cancel(s, job)

    monkeypatch.setattr(
        "ge_api.services.jobs.request_job_cancellation",
        instrumented_request_cancel,
    )

    async def cancel_path() -> str:
        """Cancel the sweep while worker holds the job row lock."""
        async with factory() as cs:
            target = await cs.get(HarborCheckSweep, sweep_id)
            assert target is not None
            updated = await cancel_harbor_check_sweep(cs, principal, target)
            return updated.status

    worker_res, cancel_status = await asyncio.wait_for(
        asyncio.gather(worker_path(), cancel_path()), timeout=10.0
    )
    assert worker_res == 0
    assert cancel_status == "cancelled"


async def test_recorded_cancelled_check_shows_cancelled_not_failed_in_sweep(
    client, session, users, api_app, monkeypatch
) -> None:
    """A recorded cancelled check stays 'cancelled' rather than flipping to 'failed'."""
    from ge_api.services.harbor_checks import record_harbor_checks
    from ge_core.ports.runner import RunStatus

    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    bm_id, _ = await _custom_benchmark(
        session, users["contributor"], "rec-cancel", count=2
    )
    await _claude(session, users["contributor"])

    started = await client.post(
        f"/custom-benchmarks/{bm_id}/harbor-checks",
        headers=as_user(users["contributor"]),
        json={"selection": {"mode": "all"}},
    )
    assert started.status_code == 202, started.text
    first_job_id = UUID(started.json()["tasks"][0]["job_id"])

    await client.post(
        f"/custom-benchmarks/{bm_id}/harbor-checks/cancel",
        headers=as_user(users["contributor"]),
    )
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == first_job_id)
        .values(status=RunStatus.CANCELLED.value)
    )
    await record_harbor_checks(
        session, first_job_id, run_status=RunStatus.CANCELLED, output_dir=None
    )
    await session.commit()

    view = await client.get(
        f"/custom-benchmarks/{bm_id}/harbor-checks",
        headers=as_user(users["contributor"]),
    )
    assert view.status_code == 200, view.text
    assert [task["state"] for task in view.json()["tasks"]] == [
        "cancelled",
        "cancelled",
    ]


async def test_replacing_shared_pick_stops_admins_only_library_sweep(
    client, session, users, api_app, monkeypatch
) -> None:
    """Replacing PluginSettings shared pick under ADMINS stops later tasks."""
    from ge_api.analysis_targets import PluginLaunch
    from ge_api.db.tables import PluginSettings
    from ge_api.services.harbor_check_sweeps import advance_harbor_check_sweep
    from ge_api.services.harbor_checks import PICK_PLUGIN, record_harbor_checks
    from ge_core.ports.runner import RunStatus

    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    owner_cred = await _claude(session, users["contributor"], pick=False)
    replacement_cred = await _claude(session, users["admin"], pick=False)
    assert owner_cred.credential_id is not None
    assert replacement_cred.credential_id is not None

    session.add(
        PluginSettings(
            plugin=PICK_PLUGIN,
            launch=PluginLaunch.ADMINS.value,
            agent="claude-code",
            model="anthropic/claude-sonnet-5-5",
            picked_model="claude-sonnet-5-5",
            credential_id=owner_cred.credential_id,
            agent_options={},
        )
    )
    dataset_id, _ = await _benchmark(session, count=2)
    await session.commit()

    started = await client.post(
        f"/datasets/{dataset_id}/harbor-checks",
        headers=as_user(users["admin"]),
        json={"selection": {"mode": "all"}},
    )
    assert started.status_code == 202, started.text
    first_job_id = UUID(started.json()["tasks"][0]["job_id"])

    await record_harbor_checks(
        session, first_job_id, run_status=RunStatus.SUCCEEDED, output_dir=None
    )
    await session.execute(
        sa.update(PluginSettings)
        .where(PluginSettings.plugin == PICK_PLUGIN)
        .values(credential_id=replacement_cred.credential_id)
    )
    await session.commit()

    await advance_harbor_check_sweep(session, api_app.state.services, first_job_id)
    await session.commit()

    view = await client.get(
        f"/datasets/{dataset_id}/harbor-checks",
        headers=as_user(users["admin"]),
    )
    assert view.status_code == 200, view.text
    body = view.json()
    assert body["status"] == "stopped"
    assert "withdrew" in (body["stop_reason"] or "").lower()
    assert [task["state"] for task in body["tasks"]] == ["failed", "stopped"]


async def test_reconcile_finishes_job_cancel_after_partial_cancel_failure(
    client, session, users, api_app, monkeypatch
) -> None:
    """Reconcile finishes cancelling a job if cancel crashed right after commit."""
    from ge_api.services.harbor_check_sweeps import (
        cancel_harbor_check_sweep,
        reconcile_harbor_check_sweeps,
    )
    from ge_core.ports.identity import Principal

    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    bm_id, _ = await _custom_benchmark(
        session, users["contributor"], "part-cancel", count=1
    )
    await _claude(session, users["contributor"])

    started = await client.post(
        f"/custom-benchmarks/{bm_id}/harbor-checks",
        headers=as_user(users["contributor"]),
        json={"selection": {"mode": "all"}},
    )
    assert started.status_code == 202, started.text
    sweep_id = UUID(started.json()["sweep_id"])
    job_id = UUID(started.json()["tasks"][0]["job_id"])

    async def crash_job_cancel(_session, _job):
        """Simulate process failure after committing sweep cancel."""
        raise RuntimeError("simulated cancel crash")

    monkeypatch.setattr(
        "ge_api.services.jobs.request_job_cancellation", crash_job_cancel
    )
    sweep = await session.get(HarborCheckSweep, sweep_id)
    assert sweep is not None
    with pytest.raises(RuntimeError, match="simulated cancel crash"):
        await cancel_harbor_check_sweep(
            session,
            Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR),
            sweep,
        )

    reloaded_sweep = await session.scalar(
        sa.select(HarborCheckSweep)
        .where(HarborCheckSweep.sweep_id == sweep_id)
        .execution_options(populate_existing=True)
    )
    assert reloaded_sweep is not None and reloaded_sweep.status == "cancelled"
    job = await session.get(JobSubmission, job_id)
    assert job is not None and job.cancel_requested_at is None

    monkeypatch.undo()
    await reconcile_harbor_check_sweeps(session, api_app.state.services)
    await session.flush()
    await session.refresh(job)
    assert job.cancel_requested_at is not None


async def test_dataset_sweep_read_returns_404_when_dataset_is_unpublished(
    client, session, users, api_app, monkeypatch
) -> None:
    """Unpublishing a dataset hides its sweep over REST just like its live subject."""
    from ge_api.db.tables import CanonicalDatasetPublication

    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    await _claude(session, users["admin"])
    dataset_id, _ = await _benchmark(session, count=1)

    started = await client.post(
        f"/datasets/{dataset_id}/harbor-checks",
        headers=as_user(users["admin"]),
        json={"selection": {"mode": "all"}},
    )
    assert started.status_code == 202, started.text

    await session.execute(
        sa.delete(CanonicalDatasetPublication).where(
            CanonicalDatasetPublication.dataset_id == dataset_id
        )
    )
    await session.commit()

    read = await client.get(
        f"/datasets/{dataset_id}/harbor-checks",
        headers=as_user(users["contributor"]),
    )
    assert read.status_code == 404


async def test_sweep_live_notify_emits_channel_and_source_payload_on_commit(
    api_app, isolated_engine, monkeypatch
) -> None:
    """Inserting and cancelling a sweep commits `harbor_sweep:<source_id>` on LISTEN."""
    import asyncpg
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import User
    from ge_api.services.harbor_check_sweeps import (
        cancel_harbor_check_sweep,
        start_harbor_check_sweep,
    )
    from ge_api.services.live_changes import LIVE_CHANNEL
    from ge_core.ports.identity import Principal

    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    monkeypatch.setattr(
        "ge_api.services.harbor_check_sweeps.resolve_sandbox",
        lambda selection, **_k: _return_async(
            (selection.provider, {"project_id": "p", "region": "r"})
        ),
    )
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    owner = f"live-owner-{uuid4().hex[:8]}"
    async with factory() as seed, seed.begin():
        seed.add(User(user_id=owner, role=Role.CONTRIBUTOR, display_name="Live"))
        await seed.flush()
        await _claude(seed, owner)
        task = Task(
            task_id=uuid4(),
            org="live-org",
            name=f"live-{uuid4().hex[:6]}",
            version=1,
            digest=_digest(f"live-{uuid4()}"),
            archive_digest=_digest(f"live-b-{uuid4()}"),
            contributor_id=owner,
            title="Live notify task",
            domain="testing",
            provenance=TaskProvenance.CONTRIBUTED,
            difficulty="medium",
            category="coding",
        )
        bm = CustomBenchmark(
            benchmark_id=uuid4(),
            owner_id=owner,
            name="Live Listen BM",
            domain_keys=["software_computing"],
            capability_keys=["coding_software_maintenance"],
            taxonomy_version="v1",
        )
        seed.add_all([task, bm])
        await seed.flush()
        bm_id = bm.benchmark_id

    raw_url = isolated_engine.url.render_as_string(hide_password=False).replace(
        "+asyncpg", ""
    )
    conn = await asyncpg.connect(raw_url)
    notices: list[tuple[str, str]] = []
    ready = asyncio.Event()

    def on_notice(_conn, _pid, channel, payload) -> None:
        """Capture every pg_notify payload emitted on ge_live_changes."""
        notices.append((channel, payload))
        if payload == f"harbor_sweep:{bm_id}":
            ready.set()

    await conn.add_listener(LIVE_CHANNEL, on_notice)
    principal = Principal(user_id=owner, role=Role.CONTRIBUTOR)
    try:
        async with factory() as start_session:
            sweep = await start_harbor_check_sweep(
                start_session,
                api_app.state.services,
                principal,
                source_kind="custom",
                source_id=bm_id,
                tasks=[task],
                estimated_usd=0.10,
            )
            await start_session.commit()
        await asyncio.wait_for(ready.wait(), timeout=5.0)
        assert (LIVE_CHANNEL, f"harbor_sweep:{bm_id}") in notices

        ready.clear()
        notices.clear()
        async with factory() as cancel_session:
            loaded = await cancel_session.get(HarborCheckSweep, sweep.sweep_id)
            assert loaded is not None
            await cancel_harbor_check_sweep(cancel_session, principal, loaded)
            await cancel_session.commit()
        await asyncio.wait_for(ready.wait(), timeout=5.0)
        assert (LIVE_CHANNEL, f"harbor_sweep:{bm_id}") in notices
    finally:
        await conn.remove_listener(LIVE_CHANNEL, on_notice)
        await conn.close()


async def test_worker_sweep_continuation_starts_image_publish_and_holds_task(
    client, session, users, api_app, monkeypatch
) -> None:
    """Worker continuation supplies image_publisher and holds tasks awaiting publish."""
    from ge_api.services.harbor_checks import record_harbor_checks
    from ge_api.services.sandbox import ImagePublishPending
    from ge_core.ports.runner import RunStatus
    from ge_worker.service import JobService

    allow_only_lanes(api_app, "gcpbatch")
    monkeypatch.setattr(
        "ge_api.services.harbor_check_sweeps.checks_lane",
        lambda *_a, **_k: "gcpbatch",
    )
    published_datasets: list[str] = []
    calls = 0

    async def fake_resolve_sandbox(selection, *, task, image_publisher=None, **_kwargs):
        """Raise ImagePublishPending once the second task triggers image publishing."""
        nonlocal calls
        calls += 1
        if calls == 1:
            return selection.provider, {"project_id": "p", "region": "r"}
        assert image_publisher is not None
        started = await image_publisher(f"{task.org}/{task.name}")
        assert started is not None
        wf_id, run_id = started
        raise ImagePublishPending(
            dataset=f"{task.org}/{task.name}",
            workflow_id=wf_id,
            run_id=run_id,
            environment_kwargs={"project_id": "p", "region": "r"},
        )

    monkeypatch.setattr(
        "ge_api.services.harbor_check_sweeps.resolve_sandbox",
        fake_resolve_sandbox,
    )

    await _claude(session, users["admin"])
    dataset_id, _ = await _benchmark(session, count=2)
    await session.commit()

    started = await client.post(
        f"/datasets/{dataset_id}/harbor-checks",
        headers=as_user(users["admin"]),
        json={"selection": {"mode": "all"}},
    )
    assert started.status_code == 202, started.text
    first_job_id = UUID(started.json()["tasks"][0]["job_id"])

    await record_harbor_checks(
        session, first_job_id, run_status=RunStatus.SUCCEEDED, output_dir=None
    )
    await session.commit()

    class _FakeImagesClient:
        """Minimal Temporal images client capturing start_images requests."""

        async def start_images(self, dataset: str):
            """Record the dataset publish request and return workflow identifiers."""
            published_datasets.append(dataset)
            return type("Started", (), {"workflow_id": "wf-pub-1", "run_id": "run-1"})()

    worker = object.__new__(JobService)
    worker._services = api_app.state.services
    worker._model_catalogs = api_app.state.model_catalogs
    worker._sessionmaker = api_app.state.sessionmaker
    monkeypatch.setattr(
        worker, "_harness_registry", lambda: _return_async(None), raising=False
    )
    monkeypatch.setattr(worker, "_images_client", lambda: _FakeImagesClient())

    await worker._advance_harbor_check_sweep(session, first_job_id)
    await session.commit()

    assert len(published_datasets) == 1
    view = await client.get(
        f"/datasets/{dataset_id}/harbor-checks",
        headers=as_user(users["admin"]),
    )
    assert view.status_code == 200, view.text
    second_job_id = UUID(view.json()["tasks"][1]["job_id"])
    second_job = await session.get(JobSubmission, second_job_id)
    assert second_job is not None
    assert second_job.wait_reason == "image_publish"
    assert second_job.last_error == "waiting for image publish wf-pub-1"


async def test_ack_terminal_persists_record_and_ack_when_sweep_advance_raises(
    isolated_engine, api_app, monkeypatch
) -> None:
    """A raising sweep advance never rolls back record_harbor_checks or ack."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.services.harbor_check_sweeps import start_harbor_check_sweep
    from ge_core.ports.identity import Principal
    from ge_worker.service import JobService
    from ge_worker.settings import WorkerSettings

    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    monkeypatch.setattr(
        "ge_api.services.harbor_check_sweeps.resolve_sandbox",
        lambda selection, **_k: _return_async(
            (selection.provider, {"project_id": "p", "region": "r"})
        ),
    )
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    owner = f"ack-owner-{uuid4().hex[:8]}"
    async with factory() as seed, seed.begin():
        seed.add(User(user_id=owner, role=Role.CONTRIBUTOR, display_name="Ack"))
        await seed.flush()
        await _claude(seed, owner)
        tasks = [
            Task(
                task_id=uuid4(),
                org="ack-org",
                name=f"ack-{i}-{uuid4().hex[:6]}",
                version=1,
                digest=_digest(f"ack-{i}-{uuid4()}"),
                archive_digest=_digest(f"ack-b-{i}-{uuid4()}"),
                contributor_id=owner,
                title=f"Ack {i}",
                domain="testing",
                provenance=TaskProvenance.CONTRIBUTED,
                difficulty="medium",
                category="coding",
            )
            for i in range(2)
        ]
        bm = CustomBenchmark(
            benchmark_id=uuid4(),
            owner_id=owner,
            name="Ack BM",
            domain_keys=["software_computing"],
            capability_keys=["coding_software_maintenance"],
            taxonomy_version="v1",
        )
        seed.add_all([*tasks, bm])
        await seed.flush()

    principal = Principal(user_id=owner, role=Role.CONTRIBUTOR)
    async with factory() as start_session:
        sweep = await start_harbor_check_sweep(
            start_session,
            api_app.state.services,
            principal,
            source_kind="custom",
            source_id=bm.benchmark_id,
            tasks=tasks,
            estimated_usd=0.10,
        )
        await start_session.commit()
        sweep_id = sweep.sweep_id
        first_job_id = sweep.current_job_id
        assert first_job_id is not None

    worker = JobService(factory, api_app.state.services, WorkerSettings())
    monkeypatch.setattr(worker, "_phase_report", lambda _j: _return_async(None))

    async def boom_advance(*_args, **_kwargs) -> None:
        """Simulate sweep advance failure after terminal job bookkeeping."""
        raise RuntimeError("boom advance")

    monkeypatch.setattr(worker, "_advance_harbor_check_sweep", boom_advance)

    async with factory() as ack_session:
        job = await ack_session.get(JobSubmission, first_job_id)
        assert job is not None
        try:
            await worker._ack_terminal(ack_session, job, status=RunStatus.CANCELLED)
        except RuntimeError:
            await ack_session.rollback()

    async with factory() as verify:
        saved_job = await verify.get(JobSubmission, first_job_id)
        saved_run = await verify.get(HarborCheckRun, first_job_id)
        assert saved_job is not None
        assert saved_run is not None
        assert saved_job.status == RunStatus.CANCELLED
        assert saved_run.recorded_at is not None

        assert (
            await reconcile_harbor_check_sweeps(
                verify, api_app.state.services, runtime=SweepRuntime()
            )
            == 1
        )
        await verify.commit()
        refreshed_sweep = await verify.get(HarborCheckSweep, sweep_id)
        assert refreshed_sweep is not None
        assert refreshed_sweep.current_job_id not in (None, first_job_id)


async def test_active_presser_matches_pick_source_for_custom_and_library(
    client, session, users, api_app, monkeypatch
) -> None:
    """_active_presser matches _pick across custom/ADMINS and library/EVERYONE."""
    from ge_api.analysis_targets import PluginLaunch
    from ge_api.db.tables import PluginSettings
    from ge_api.services.harbor_checks import PICK_PLUGIN, record_harbor_checks
    from ge_core.ports.runner import RunStatus

    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    shared_cred = await _claude(session, users["contributor"], pick=False)
    personal_cred = await _claude(session, users["admin"])
    assert shared_cred.credential_id is not None
    assert personal_cred.credential_id is not None

    settings_row = PluginSettings(
        plugin=PICK_PLUGIN,
        launch=PluginLaunch.ADMINS.value,
        agent="claude-code",
        model="anthropic/claude-sonnet-5-5",
        picked_model="claude-sonnet-5-5",
        credential_id=shared_cred.credential_id,
        agent_options={},
    )
    session.add(settings_row)
    bm_id, _ = await _custom_benchmark(
        session, users["admin"], "admins-personal", count=2
    )
    dataset_id, _ = await _benchmark(session, count=2)
    await session.commit()

    custom_started = await client.post(
        f"/custom-benchmarks/{bm_id}/harbor-checks",
        headers=as_user(users["admin"]),
        json={"selection": {"mode": "all"}},
    )
    assert custom_started.status_code == 202, custom_started.text
    custom_body = custom_started.json()
    assert custom_body["status"] == "running"
    assert [task["state"] for task in custom_body["tasks"]] == ["running", "waiting"]

    settings_row.launch = PluginLaunch.EVERYONE.value
    await session.commit()

    dataset_started = await client.post(
        f"/datasets/{dataset_id}/harbor-checks",
        headers=as_user(users["admin"]),
        json={"selection": {"mode": "all"}},
    )
    assert dataset_started.status_code == 202, dataset_started.text
    dataset_body = dataset_started.json()
    assert dataset_body["status"] == "running"
    assert [task["state"] for task in dataset_body["tasks"]] == ["running", "waiting"]

    first_ds_job_id = UUID(dataset_body["tasks"][0]["job_id"])
    first_ds_job = await session.get(JobSubmission, first_ds_job_id)
    assert first_ds_job is not None and first_ds_job.submitted_by == users["admin"]
    first_ds_sweep = await session.get(HarborCheckSweep, dataset_body["sweep_id"])
    assert (
        first_ds_sweep is not None
        and first_ds_sweep.credential_id == personal_cred.credential_id
    )
    await record_harbor_checks(
        session, first_ds_job_id, run_status=RunStatus.SUCCEEDED, output_dir=None
    )
    moved = await advance_harbor_check_sweep(
        session, api_app.state.services, first_ds_job_id
    )
    assert moved == 1


async def test_ack_terminal_ships_local_gate_output_before_ack_commit(
    isolated_engine, api_app, tmp_path, monkeypatch
) -> None:
    """Worker exit after _ack_terminal still ships local gate output first."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import JobProviderPhase
    from ge_api.services.harbor_check_sweeps import start_harbor_check_sweep
    from ge_api.services.run_outputs import LOCAL_SHIP_PHASE
    from ge_core.ports.identity import Principal
    from ge_worker.service import JobService
    from ge_worker.settings import WorkerSettings

    allow_only_lanes(api_app, "docker")
    monkeypatch.setattr(
        "ge_api.services.harbor_check_sweeps.checks_lane",
        lambda *_a, **_k: "docker",
    )
    monkeypatch.setattr(
        "ge_api.services.harbor_check_sweeps.resolve_sandbox",
        lambda selection, **_k: _return_async((selection.provider, {})),
    )
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    owner = f"ship-owner-{uuid4().hex[:8]}"
    async with factory() as seed, seed.begin():
        seed.add(User(user_id=owner, role=Role.CONTRIBUTOR, display_name="Ship"))
        await seed.flush()
        await _claude(seed, owner)
        task = Task(
            task_id=uuid4(),
            org="ship-org",
            name=f"ship-{uuid4().hex[:6]}",
            version=1,
            digest=_digest(f"ship-{uuid4()}"),
            archive_digest=_digest(f"ship-b-{uuid4()}"),
            contributor_id=owner,
            title="Ship gate output",
            domain="testing",
            provenance=TaskProvenance.CONTRIBUTED,
            difficulty="medium",
            category="coding",
        )
        bm = CustomBenchmark(
            benchmark_id=uuid4(),
            owner_id=owner,
            name="Ship BM",
            domain_keys=["software_computing"],
            capability_keys=["coding_software_maintenance"],
            taxonomy_version="v1",
        )
        seed.add_all([task, bm])
        await seed.flush()

    principal = Principal(user_id=owner, role=Role.CONTRIBUTOR)
    async with factory() as start_session:
        sweep = await start_harbor_check_sweep(
            start_session,
            api_app.state.services,
            principal,
            source_kind="custom",
            source_id=bm.benchmark_id,
            tasks=[task],
            estimated_usd=0.10,
        )
        await start_session.commit()
        first_job_id = sweep.current_job_id
        assert first_job_id is not None

    job_dir = tmp_path / str(first_job_id)
    out_dir = job_dir / "jobs" / str(first_job_id)
    out_dir.mkdir(parents=True)
    (out_dir / "trace.txt").write_text("gate output")

    worker = JobService(factory, api_app.state.services, WorkerSettings())
    monkeypatch.setattr(worker, "_phase_report", lambda _j: _return_async(None))

    async with factory() as ack_session:
        job = await ack_session.get(JobSubmission, first_job_id)
        assert job is not None
        job.output_dir = str(out_dir)
        await worker._ack_terminal(ack_session, job, status=RunStatus.CANCELLED)

    async with factory() as verify:
        shipped = await verify.scalar(
            sa.select(JobProviderPhase).where(
                JobProviderPhase.job_id == first_job_id,
                JobProviderPhase.phase == LOCAL_SHIP_PHASE,
            )
        )
        assert shipped is not None and shipped.output_digest
        assert not job_dir.exists()


async def test_reconcile_pages_stranded_cancellations_by_page_size(
    session, users, api_app, monkeypatch
) -> None:
    """Stranded cancelled-sweep job recovery queries in bounded pages."""
    from ge_api.services.harbor_check_sweeps import (
        _enqueue,
        start_harbor_check_sweep,
    )
    from ge_core.ports.identity import Principal

    _ = _enqueue
    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    await _claude(session, users["contributor"])
    principal = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)

    job_ids: list[UUID] = []
    for i in range(3):
        bm_id, tasks = await _custom_benchmark(
            session, users["contributor"], f"page-cancel-{i}", count=1
        )
        sweep = await start_harbor_check_sweep(
            session,
            api_app.state.services,
            principal,
            source_kind="custom",
            source_id=bm_id,
            tasks=tasks,
            estimated_usd=0.10,
        )
        assert sweep.current_job_id is not None
        sweep.status = "cancelled"
        job_ids.append(sweep.current_job_id)
    await session.flush()

    page_sizes: list[int] = []
    real_execute = session.execute

    async def spy_execute(statement, *args, **kwargs):
        """Record any LIMIT clauses applied to stranded cancellation queries."""
        sql_text = str(statement)
        if "harbor_check_sweeps" in sql_text and "LIMIT" in sql_text:
            limit_clause = getattr(statement, "_limit_clause", None)
            if limit_clause is not None and hasattr(limit_clause, "value"):
                page_sizes.append(limit_clause.value)
        return await real_execute(statement, *args, **kwargs)

    monkeypatch.setattr(session, "execute", spy_execute)
    moved = await reconcile_harbor_check_sweeps(
        session, api_app.state.services, cancel_page_size=2
    )
    assert moved == 3
    assert page_sizes == [2, 2]
    for jid in job_ids:
        job = await session.get(JobSubmission, jid)
        assert job is not None and job.cancel_requested_at is not None


async def test_concurrent_advance_harbor_check_sweep_enqueues_next_task_once(
    isolated_engine, api_app, monkeypatch
) -> None:
    """Two concurrent sessions racing advance enqueue one next job and advance once."""
    import asyncio

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.services.harbor_check_sweeps import start_harbor_check_sweep
    from ge_core.ports.identity import Principal

    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    owner = f"race-owner-{uuid4().hex[:8]}"
    async with factory() as seed, seed.begin():
        seed.add(User(user_id=owner, role=Role.CONTRIBUTOR, display_name="Race"))
        await seed.flush()
        await _claude(seed, owner)
        tasks = [
            Task(
                task_id=uuid4(),
                org="race-org",
                name=f"race-{i}-{uuid4().hex[:6]}",
                version=1,
                digest=_digest(f"race-{i}-{uuid4()}"),
                archive_digest=_digest(f"race-b-{i}-{uuid4()}"),
                contributor_id=owner,
                title=f"Race {i}",
                domain="testing",
                provenance=TaskProvenance.CONTRIBUTED,
                difficulty="medium",
                category="coding",
            )
            for i in range(2)
        ]
        bm = CustomBenchmark(
            benchmark_id=uuid4(),
            owner_id=owner,
            name="Race BM",
            domain_keys=["software_computing"],
            capability_keys=["coding_software_maintenance"],
            taxonomy_version="v1",
        )
        seed.add_all([*tasks, bm])
        await seed.flush()

    principal = Principal(user_id=owner, role=Role.CONTRIBUTOR)
    async with factory() as start_session:
        sweep = await start_harbor_check_sweep(
            start_session,
            api_app.state.services,
            principal,
            source_kind="custom",
            source_id=bm.benchmark_id,
            tasks=tasks,
            estimated_usd=0.10,
        )
        await start_session.commit()
        first_job_id = sweep.current_job_id
        sweep_id = sweep.sweep_id
        assert first_job_id is not None

    async with factory() as term_session:
        await record_harbor_checks(
            term_session, first_job_id, run_status=RunStatus.FAILED, output_dir=None
        )
        job = await term_session.get(JobSubmission, first_job_id)
        assert job is not None
        job.status = RunStatus.FAILED
        await term_session.commit()

    barrier = asyncio.Barrier(2)

    async def racer() -> int:
        """Open an isolated DB session and race to claim the next sweep task."""
        async with factory() as race_session:
            await barrier.wait()
            moved = await advance_harbor_check_sweep(
                race_session,
                api_app.state.services,
                first_job_id,
                sweep_id=sweep_id,
            )
            await race_session.commit()
            return moved

    results = await asyncio.gather(racer(), racer())
    assert sorted(results) == [0, 1]

    async with factory() as verify:
        sweep_row = await verify.get(HarborCheckSweep, sweep_id)
        assert sweep_row is not None
        assert sweep_row.next_index == 1
        assert len(sweep_row.job_ids) == 2
        jobs = list(await verify.scalars(sa.select(JobSubmission)))
        assert len(jobs) == 2


async def test_sweep_response_sets_can_cancel_only_for_presser_or_admin(
    client, session, users, api_app, monkeypatch
) -> None:
    """Only the presser or an admin receives can_cancel=True on a sweep response."""
    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    bm_id, _ = await _custom_benchmark(
        session, users["contributor"], "cancel-flag", count=2
    )
    await _claude(session, users["admin"])

    started = await client.post(
        f"/custom-benchmarks/{bm_id}/harbor-checks",
        headers=as_user(users["admin"]),
        json={"selection": {"mode": "all"}},
    )
    assert started.status_code == 202, started.text
    assert started.json()["can_cancel"] is True

    owner_read = await client.get(
        f"/custom-benchmarks/{bm_id}/harbor-checks",
        headers=as_user(users["contributor"]),
    )
    assert owner_read.status_code == 200, owner_read.text
    assert owner_read.json()["can_cancel"] is False

    owner_cancel = await client.post(
        f"/custom-benchmarks/{bm_id}/harbor-checks/cancel",
        headers=as_user(users["contributor"]),
    )
    assert owner_cancel.status_code == 403, owner_cancel.text
