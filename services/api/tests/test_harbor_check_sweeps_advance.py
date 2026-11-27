"""A benchmark Harbor-checks sweep: one enqueue per ended job, and who may press."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from uuid import UUID, uuid4

import sqlalchemy as sa
from harbor_check_sweep_test_support import (
    _admin_pick,
    _attach_members,
    _custom_benchmark,
    _jobs,
    _patch_lane,
    _return_async,
)
from run_groups_api_support import _benchmark, _digest
from test_harbor_checks_api import _claude

from ge_api.db.tables import (
    CustomBenchmark,
    CustomBenchmarkTask,
    HarborCheckRun,
    HarborCheckSweep,
    JobSubmission,
    PluginSettings,
    Task,
    User,
    UserCredential,
)
from ge_api.services.gate import GATE_KIND
from ge_api.services.harbor_check_sweeps import (
    SweepSource,
    advance_harbor_check_sweep,
    reconcile_harbor_check_sweeps,
)
from ge_api.services.harbor_checks import record_harbor_checks
from ge_api.testing import allow_only_lanes, as_user
from ge_core.models.task import TaskProvenance
from ge_core.ports.identity import Role
from ge_core.ports.meter import CeilingDecision, SpendRefused
from ge_core.ports.runner import RunStatus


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
        await _attach_members(seed, bm1.benchmark_id, [task])
        await _attach_members(seed, bm2.benchmark_id, [task])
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
                source=SweepSource("custom", source_id),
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
        await _attach_members(seed, bm.benchmark_id, tasks)
        await seed.flush()

    principal = Principal(user_id=owner, role=Role.CONTRIBUTOR)
    async with factory() as start_session:
        sweep = await start_harbor_check_sweep(
            start_session,
            api_app.state.services,
            principal,
            source=SweepSource("custom", bm.benchmark_id),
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


async def test_replacing_shared_pick_stops_admins_only_library_sweep(
    client, session, users, api_app, monkeypatch
) -> None:
    """Replacing PluginSettings shared pick under ADMINS stops later tasks."""
    from ge_api.analysis_targets import PluginLaunch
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
        await _attach_members(seed, bm.benchmark_id, tasks)
        await seed.flush()

    principal = Principal(user_id=owner, role=Role.CONTRIBUTOR)
    async with factory() as start_session:
        sweep = await start_harbor_check_sweep(
            start_session,
            api_app.state.services,
            principal,
            source=SweepSource("custom", bm.benchmark_id),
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


async def test_saving_different_personal_pick_under_everyone_keeps_sweep_running(
    client, session, users, api_app, monkeypatch
) -> None:
    """Changing personal pick under Everyone keeps active sweeps running."""
    from ge_api.analysis_targets import PluginLaunch
    from ge_api.services.harbor_checks import PICK_PLUGIN, record_harbor_checks
    from ge_core.ports.runner import RunStatus

    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    key_a = await _claude(session, users["contributor"])
    key_b = UserCredential(
        credential_id=uuid4(),
        user_id=users["contributor"],
        provider="anthropic",
        kind="oauth_subscription",
        label="harbor-checks-b",
        secret_ref=f"test:checks-{uuid4()}",
        fingerprint=uuid4().hex,
        hint="second credential",
    )
    session.add(key_b)
    session.add(PluginSettings(plugin=PICK_PLUGIN, launch=PluginLaunch.EVERYONE.value))
    await session.flush()
    bm_id, _ = await _custom_benchmark(
        session, users["contributor"], "swap-pick", count=2
    )
    await session.commit()

    headers = as_user(users["contributor"])
    started = await client.post(
        f"/custom-benchmarks/{bm_id}/harbor-checks",
        headers=headers,
        json={"selection": {"mode": "all"}},
    )
    assert started.status_code == 202, started.text
    first_job_id = UUID(started.json()["tasks"][0]["job_id"])

    saved = await client.put(
        "/settings/harbor-checks",
        headers=headers,
        json={
            "agent": "claude-code",
            "model": "anthropic/claude-sonnet-5-5",
            "credential_id": str(key_b.credential_id),
            "agent_options": {},
        },
    )
    assert saved.status_code == 200, saved.text

    await record_harbor_checks(
        session, first_job_id, run_status=RunStatus.SUCCEEDED, output_dir=None
    )
    moved = await advance_harbor_check_sweep(
        session, api_app.state.services, first_job_id
    )
    assert moved == 1
    sweep = await session.get(HarborCheckSweep, started.json()["sweep_id"])
    assert sweep is not None and sweep.status == "running"
    assert sweep.credential_id == key_a.credential_id


async def test_sweep_wide_admission_refusal_stops_sweep_once_without_retrial(
    client, session, users, api_app, monkeypatch
) -> None:
    """A sweep-wide preflight admission refusal stops the sweep with its reason."""
    from ge_api.services.harbor_checks import record_harbor_checks
    from ge_core.ports.runner import RunStatus

    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    dataset_id, _tasks = await _benchmark(session, count=3)
    await _admin_pick(session, users["admin"])
    started = await client.post(
        f"/datasets/{dataset_id}/harbor-checks",
        headers=as_user(users["admin"]),
        json={"selection": {"mode": "all"}},
    )
    assert started.status_code == 202, started.text
    first_job_id = UUID(started.json()["tasks"][0]["job_id"])

    await record_harbor_checks(
        session, first_job_id, run_status=RunStatus.FAILED, output_dir=None
    )
    from ge_api.services.sandbox import SweepWideAdmissionRefused

    def raise_wide(*_a, **_k):
        """Simulate a sweep-wide estate refusal from sandbox admission."""
        raise SweepWideAdmissionRefused("gcpbatch refused at submit: missing estate")

    monkeypatch.setattr(
        "ge_api.services.harbor_check_sweeps.resolve_sandbox",
        raise_wide,
    )
    moved = await advance_harbor_check_sweep(
        session, api_app.state.services, first_job_id
    )
    assert moved == 0
    sweep = await session.get(HarborCheckSweep, started.json()["sweep_id"])
    assert sweep is not None
    assert sweep.status == "stopped"
    assert sweep.stop_reason == "gcpbatch refused at submit: missing estate"


async def test_switching_admins_to_everyone_stops_sweep_on_other_admins_key(
    client, session, users, api_app, monkeypatch
) -> None:
    """Switching Admins to Everyone stops a sweep still billing another user's key."""
    from ge_api.analysis_targets import PluginLaunch
    from ge_api.db.tables import PluginSettings
    from ge_api.services.harbor_checks import PICK_PLUGIN, record_harbor_checks
    from ge_core.ports.identity import Role
    from ge_core.ports.runner import RunStatus

    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    other_admin_id = f"admin-two-{uuid4().hex[:8]}"
    session.add(User(user_id=other_admin_id, role=Role.ADMIN, display_name="Admin Two"))
    await session.flush()

    shared_cred = await _claude(session, other_admin_id, pick=False)
    await _claude(session, users["admin"])
    assert shared_cred.credential_id is not None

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
    dataset_id, _ = await _benchmark(session, count=2)
    await session.commit()

    started = await client.post(
        f"/datasets/{dataset_id}/harbor-checks",
        headers=as_user(users["admin"]),
        json={"selection": {"mode": "all"}},
    )
    assert started.status_code == 202, started.text
    first_job_id = UUID(started.json()["tasks"][0]["job_id"])

    settings_row.launch = PluginLaunch.EVERYONE.value
    await session.commit()

    await record_harbor_checks(
        session, first_job_id, run_status=RunStatus.SUCCEEDED, output_dir=None
    )
    moved = await advance_harbor_check_sweep(
        session, api_app.state.services, first_job_id
    )
    assert moved == 0
    sweep = await session.get(HarborCheckSweep, started.json()["sweep_id"])
    assert sweep is not None
    assert sweep.status == "stopped"
    assert sweep.stop_reason is not None
    assert "personal" in sweep.stop_reason.lower()
    assert len(await _jobs(session)) == 1


async def test_revoked_custom_share_stops_sweep_over_benchmark_reference_tasks(
    client, session, users, api_app, monkeypatch
) -> None:
    """Revoking Edit access stops a custom sweep even on BENCHMARK_REFERENCE tasks."""
    from ge_api.db.tables import CustomBenchmark, CustomBenchmarkTask, Task
    from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
    from ge_api.services.harbor_checks import record_harbor_checks
    from ge_core.models.task import TaskProvenance, TaskVisibility
    from ge_core.ports.runner import RunStatus

    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    await _claude(session, users["contributor"])
    ref_tasks = []
    for idx in range(2):
        task = Task(
            task_id=uuid4(),
            org=f"ext-ref-{uuid4().hex[:6]}",
            name=f"ref-task-{idx}",
            version=1,
            digest=_digest(f"ref-task-{idx}"),
            archive_digest=_digest(f"ref-bundle-{idx}"),
            contributor_id=users["admin"],
            title=f"Ref {idx}",
            domain="testing",
            visibility=TaskVisibility.PRIVATE,
            provenance=TaskProvenance.BENCHMARK_REFERENCE,
            difficulty="medium",
            category="coding",
        )
        session.add(task)
        ref_tasks.append(task)
    bm = CustomBenchmark(
        benchmark_id=uuid4(),
        owner_id=users["admin"],
        name=f"shared-ref-{uuid4().hex[:6]}",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add(bm)
    await session.flush()
    for ordinal, task in enumerate(ref_tasks):
        session.add(
            CustomBenchmarkTask(
                benchmark_id=bm.benchmark_id,
                ordinal=ordinal,
                task_id=task.task_id,
                task_digest=task.digest,
            )
        )
    share = CustomBenchmarkShare(
        benchmark_id=bm.benchmark_id,
        user_id=users["contributor"],
        granted_by=users["admin"],
        can_edit=True,
    )
    session.add(share)
    await session.commit()

    started = await client.post(
        f"/custom-benchmarks/{bm.benchmark_id}/harbor-checks",
        headers=as_user(users["contributor"]),
        json={"selection": {"mode": "all"}},
    )
    assert started.status_code == 202, started.text
    first_job_id = UUID(started.json()["tasks"][0]["job_id"])

    await session.execute(
        sa.delete(CustomBenchmarkShare).where(
            CustomBenchmarkShare.benchmark_id == bm.benchmark_id,
            CustomBenchmarkShare.user_id == users["contributor"],
        )
    )
    await session.commit()

    await record_harbor_checks(
        session, first_job_id, run_status=RunStatus.SUCCEEDED, output_dir=None
    )
    moved = await advance_harbor_check_sweep(
        session, api_app.state.services, first_job_id
    )
    assert moved == 0
    sweep = await session.get(HarborCheckSweep, started.json()["sweep_id"])
    assert sweep is not None
    assert sweep.status == "stopped"
    assert sweep.stop_reason is not None
    assert len(await _jobs(session)) == 1


async def test_removed_task_from_custom_benchmark_stops_sweep(
    client, session, users, api_app, monkeypatch
) -> None:
    """Removing a remaining task from a custom benchmark stops the sweep."""
    from ge_api.db.tables import CustomBenchmarkTask
    from ge_api.services.harbor_checks import record_harbor_checks
    from ge_core.ports.runner import RunStatus

    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    await _claude(session, users["contributor"])
    bm_id, tasks = await _custom_benchmark(
        session, users["contributor"], "remove-member", count=2
    )
    await session.commit()

    started = await client.post(
        f"/custom-benchmarks/{bm_id}/harbor-checks",
        headers=as_user(users["contributor"]),
        json={"selection": {"mode": "all"}},
    )
    assert started.status_code == 202, started.text
    first_job_id = UUID(started.json()["tasks"][0]["job_id"])

    await session.execute(
        sa.delete(CustomBenchmarkTask).where(
            CustomBenchmarkTask.benchmark_id == bm_id,
            CustomBenchmarkTask.task_id == tasks[1].task_id,
        )
    )
    await session.commit()

    await record_harbor_checks(
        session, first_job_id, run_status=RunStatus.SUCCEEDED, output_dir=None
    )
    moved = await advance_harbor_check_sweep(
        session, api_app.state.services, first_job_id
    )
    assert moved == 0
    sweep = await session.get(HarborCheckSweep, started.json()["sweep_id"])
    assert sweep is not None
    assert sweep.status == "stopped"
    assert sweep.stop_reason is not None
    assert "removed" in sweep.stop_reason.lower()
    assert len(await _jobs(session)) == 1


async def test_normal_sweep_completion_releases_benchmark_slot(
    client, session, users, api_app, monkeypatch
) -> None:
    """Completing every task marks the sweep done and frees the benchmark slot."""
    from ge_api.services.harbor_checks import record_harbor_checks
    from ge_core.ports.runner import RunStatus

    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    await _claude(session, users["contributor"])
    bm_id, _ = await _custom_benchmark(
        session, users["contributor"], "complete-slot", count=2
    )
    await session.commit()

    started = await client.post(
        f"/custom-benchmarks/{bm_id}/harbor-checks",
        headers=as_user(users["contributor"]),
        json={"selection": {"mode": "all"}},
    )
    assert started.status_code == 202, started.text
    first_job_id = UUID(started.json()["tasks"][0]["job_id"])

    await record_harbor_checks(
        session, first_job_id, run_status=RunStatus.FAILED, output_dir=None
    )
    moved = await advance_harbor_check_sweep(
        session, api_app.state.services, first_job_id
    )
    assert moved == 1

    sweep = await session.get(HarborCheckSweep, started.json()["sweep_id"])
    assert sweep is not None and sweep.current_job_id is not None
    second_job_id = sweep.current_job_id

    await record_harbor_checks(
        session, second_job_id, run_status=RunStatus.FAILED, output_dir=None
    )
    moved_done = await advance_harbor_check_sweep(
        session, api_app.state.services, second_job_id
    )
    assert moved_done == 0
    await session.refresh(sweep)
    assert sweep.status == "done"
    assert sweep.current_job_id is None
    await session.commit()

    restarted = await client.post(
        f"/custom-benchmarks/{bm_id}/harbor-checks",
        headers=as_user(users["contributor"]),
        json={"selection": {"mode": "all"}},
    )
    assert restarted.status_code == 202, restarted.text
    assert restarted.json()["sweep_id"] != started.json()["sweep_id"]


async def test_advance_skips_tasks_in_fixed_sql_statement_count(
    session, users, api_app, monkeypatch
) -> None:
    """Skipping already-passed and unrunnable tasks uses fixed queries for 3 vs 30."""
    from ge_api.db.tables import CustomBenchmark, CustomBenchmarkTask, ValidityGateRun
    from ge_core.ports.runner import RunStatus

    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    cred = await _claude(session, users["contributor"])

    async def measure(count: int) -> tuple[int, int, int]:
        """Measure SQL statement counts for advancing past *count* tasks."""
        from ge_core.models.task import GateRung

        tasks = []
        passed_ids: list[UUID] = []
        for idx in range(count):
            t = Task(
                task_id=uuid4(),
                org=f"cnt-{count}",
                name=f"cnt-{count}-{idx}-{uuid4().hex[:5]}",
                version=1,
                digest=_digest(f"cnt-{count}-{idx}-{uuid4()}"),
                archive_digest=_digest(f"b-{count}-{idx}-{uuid4()}"),
                contributor_id=users["contributor"],
                title=f"Count {idx}",
                domain="testing",
                provenance=TaskProvenance.CONTRIBUTED,
                difficulty="medium",
                category="coding",
            )
            session.add(t)
            tasks.append(t)
        await session.flush()

        for idx, t in enumerate(tasks[:-1]):
            jid = uuid4()
            is_passed = idx % 2 == 0
            session.add(
                JobSubmission(
                    job_id=jid,
                    kind="validity_gate",
                    submitted_by=users["contributor"],
                    status=RunStatus.SUCCEEDED if is_passed else RunStatus.RUNNING,
                    environment="gcpbatch",
                    harbor_job_config={},
                )
            )
            await session.flush()
            session.add(
                ValidityGateRun(
                    job_id=jid,
                    task_id=t.task_id,
                    digest=t.digest,
                    rung=None if is_passed else GateRung.NOP,
                    oracle_authorized=True,
                )
            )
            if is_passed:
                await session.flush()
                session.add(
                    HarborCheckRun(
                        job_id=jid,
                        task_id=t.task_id,
                        active=False,
                        passed=True,
                        agent="claude-code",
                        model="claude-sonnet-5-5",
                        harbor_version="0.25.0",
                    )
                )
                passed_ids.append(jid)

        bm = CustomBenchmark(
            benchmark_id=uuid4(),
            owner_id=users["contributor"],
            name=f"cnt-bm-{count}-{uuid4().hex[:6]}",
            domain_keys=["software_computing"],
            capability_keys=["coding_software_maintenance"],
            taxonomy_version="v1",
        )
        session.add(bm)
        await session.flush()
        for idx, t in enumerate(tasks):
            session.add(
                CustomBenchmarkTask(
                    benchmark_id=bm.benchmark_id,
                    ordinal=idx,
                    task_id=t.task_id,
                    task_digest=t.digest,
                )
            )
        sweep = HarborCheckSweep(
            source_kind="custom",
            source_id=bm.benchmark_id,
            pressed_by=users["contributor"],
            submitted_by=users["contributor"],
            agent="claude-code",
            model="anthropic/claude-sonnet-5-5",
            picked_model="claude-sonnet-5-5",
            agent_options={},
            credential_id=cred.credential_id,
            environment="gcpbatch",
            estimated_usd=0.75,
            publish_images=False,
            task_ids=[t.task_id for t in tasks],
            job_ids=[],
        )
        session.add(sweep)
        await session.flush()

        statements = 0
        sync_engine = (
            session.bind.sync_engine
            if hasattr(session.bind, "sync_engine")
            else session.bind
        )

        def count_sql(*_a) -> None:
            """Increment the per-statement SQL counter for the current pass."""
            nonlocal statements
            statements += 1

        sa.event.listen(sync_engine, "before_cursor_execute", count_sql)
        try:
            moved = await advance_harbor_check_sweep(
                session, api_app.state.services, None, sweep_id=sweep.sweep_id
            )
        finally:
            sa.event.remove(sync_engine, "before_cursor_execute", count_sql)
        await session.refresh(sweep)
        assert moved == 1
        assert sweep.next_index == count - 1
        assert list(sweep.job_ids)[:-1] == passed_ids
        return statements, len(passed_ids), len(sweep.job_ids)

    stmts_3, passed_3, jobs_3 = await measure(3)
    stmts_30, passed_30, jobs_30 = await measure(30)
    assert (passed_3, jobs_3) == (1, 2)
    assert (passed_30, jobs_30) == (15, 16)
    assert stmts_3 == stmts_30


async def test_presser_losing_per_task_run_permission_stops_before_second_task(
    client, session, users, api_app, monkeypatch
) -> None:
    """Keeping custom-benchmark launch access still stops on an unrunnable task."""
    from ge_api.services.harbor_check_sweeps import _MAY_NOT_RUN

    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    session.add(
        PluginSettings(
            plugin="harbor-checks",
            launch="everyone",
            agent="claude-code",
            model="anthropic/claude-sonnet-5-5",
            picked_model="claude-sonnet-5-5",
            agent_options={},
        )
    )
    own_task = Task(
        task_id=uuid4(),
        org="perm-bench",
        name="own-task",
        version=1,
        digest=_digest("perm-own"),
        archive_digest=_digest("perm-own-bundle"),
        contributor_id=users["contributor"],
        title="Own Task",
        domain="testing",
        visibility="listed",
        provenance=TaskProvenance.CONTRIBUTED,
        difficulty="medium",
        category="coding",
    )
    other_task = Task(
        task_id=uuid4(),
        org="perm-bench",
        name="other-task",
        version=1,
        digest=_digest("perm-other"),
        archive_digest=_digest("perm-other-bundle"),
        contributor_id=users["contributor"],
        title="Other Task",
        domain="testing",
        state="accepted",
        visibility="listed",
        provenance=TaskProvenance.CONTRIBUTED,
        difficulty="medium",
        category="coding",
    )
    session.add_all([own_task, other_task])
    bm = CustomBenchmark(
        benchmark_id=uuid4(),
        owner_id=users["contributor"],
        name="per-task-recheck",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add(bm)
    await _attach_members(session, bm.benchmark_id, [own_task, other_task])
    await _claude(session, users["contributor"])

    started = await client.post(
        f"/custom-benchmarks/{bm.benchmark_id}/harbor-checks",
        headers=as_user(users["contributor"]),
        json={"selection": {"mode": "all"}},
    )
    assert started.status_code == 202, started.text
    first_job_id = UUID(started.json()["tasks"][0]["job_id"])

    # Transfer other_task ownership away while keeping launch access and listed task
    # visibility intact: per-task run permission is gone before task 2 is queued.
    await session.execute(
        sa.update(Task)
        .where(Task.task_id == other_task.task_id)
        .values(contributor_id=users["admin"])
    )
    session.expire(other_task)
    await record_harbor_checks(
        session, first_job_id, run_status=RunStatus.SUCCEEDED, output_dir=None
    )
    moved = await advance_harbor_check_sweep(
        session, api_app.state.services, first_job_id
    )
    assert moved == 0
    sweep = await session.get(HarborCheckSweep, started.json()["sweep_id"])
    assert sweep is not None and sweep.status == "stopped"
    assert sweep.stop_reason == _MAY_NOT_RUN
    assert len(await _jobs(session)) == 1


async def test_raced_check_revalidates_presser_and_pick_before_next_task(
    client, session, users, api_app, monkeypatch
) -> None:
    """Skipping a raced task clears presser so policy changes stop later tasks."""
    from ge_api.services.harbor_checks import HarborChecksRefused

    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    dataset_id, tasks = await _benchmark(session, count=3)
    await _admin_pick(session, users["dev"])

    started = await client.post(
        f"/datasets/{dataset_id}/harbor-checks",
        headers=as_user(users["admin"]),
        json={"selection": {"mode": "all"}},
    )
    assert started.status_code == 202, started.text
    first_job_id = UUID(started.json()["tasks"][0]["job_id"])
    await record_harbor_checks(
        session, first_job_id, run_status=RunStatus.FAILED, output_dir=None
    )

    from ge_api.services import harbor_check_sweeps as sweep_svc

    orig_enqueue = sweep_svc._enqueue
    raced = {"done": False}

    async def raced_enqueue(db, services, sweep, task, job_id, *, runtime, presser):
        """Simulate a direct check racing task 2 and launch switching to everyone."""
        if task.task_id == tasks[1].task_id and not raced["done"]:
            raced["done"] = True
            await db.execute(
                sa.update(PluginSettings)
                .where(PluginSettings.plugin == "harbor-checks")
                .values(launch="everyone")
            )
            raise HarborChecksRefused("a direct check is already running")
        return await orig_enqueue(
            db, services, sweep, task, job_id, runtime=runtime, presser=presser
        )

    monkeypatch.setattr(sweep_svc, "_enqueue", raced_enqueue)
    moved = await advance_harbor_check_sweep(
        session, api_app.state.services, first_job_id
    )
    assert raced["done"]
    assert moved == 0
    sweep = await session.get(HarborCheckSweep, started.json()["sweep_id"])
    assert sweep is not None and sweep.status == "stopped"
    assert len(await _jobs(session)) == 1
