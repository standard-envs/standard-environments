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
from ge_core.models.task import TaskProvenance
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
            launch="everyone",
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

    async def press(source_id: UUID) -> UUID:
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
            assert sweep.current_job_id is not None
            return sweep.current_job_id

    first_job, second_job = await asyncio.gather(
        press(bm1.benchmark_id), press(bm2.benchmark_id)
    )
    assert first_job == second_job
    async with factory() as verify:
        jobs = list(
            await verify.scalars(
                sa.select(JobSubmission).where(JobSubmission.kind == GATE_KIND)
            )
        )
        assert len(jobs) == 1
