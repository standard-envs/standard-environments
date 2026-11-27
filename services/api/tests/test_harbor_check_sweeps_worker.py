"""A benchmark Harbor-checks sweep: one enqueue per ended job, and who may press."""

from __future__ import annotations

from uuid import UUID, uuid4

import pytest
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
    HarborCheckRun,
    HarborCheckSweep,
    JobSubmission,
    Task,
    User,
)
from ge_api.services.harbor_check_sweeps import (
    SweepRuntime,
    SweepSource,
    advance_harbor_check_sweep,
    reconcile_harbor_check_sweeps,
)
from ge_api.services.harbor_checks import record_harbor_checks
from ge_api.testing import allow_only_lanes, as_user
from ge_core.models.task import TaskProvenance
from ge_core.ports.identity import Role
from ge_core.ports.runner import RunStatus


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
        await _attach_members(seed, bm.benchmark_id, [task])
        await seed.flush()

    principal = Principal(user_id=owner, role=Role.CONTRIBUTOR)
    async with factory() as start_session:
        sweep = await start_harbor_check_sweep(
            start_session,
            api_app.state.services,
            principal,
            source=SweepSource("custom", bm.benchmark_id),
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

    events: list[tuple[str, RunStatus]] = []
    from ge_api.services import run_outputs
    from ge_worker import store as worker_store

    real_ship = run_outputs.ship_run_folder
    real_ack = worker_store.ack

    async def spy_ship(job, storage):
        """Record ship order and verify job status is still un-acked in DB."""
        async with factory() as check_session:
            row = await check_session.get(JobSubmission, job.job_id)
            assert row is not None
            events.append(("ship", RunStatus(row.status)))
        return await real_ship(job, storage)

    async def spy_ack(s, job, *, status=RunStatus.SUCCEEDED):
        """Record ack order after pre-upload."""
        events.append(("ack", status))
        await real_ack(s, job, status=status)

    monkeypatch.setattr("ge_worker.service.ship_run_folder", spy_ship)
    monkeypatch.setattr("ge_worker.store.ack", spy_ack)

    async with factory() as ack_session:
        job = await ack_session.get(JobSubmission, first_job_id)
        assert job is not None
        job.output_dir = str(out_dir)
        await worker._ack_terminal(ack_session, job, status=RunStatus.CANCELLED)

    assert events == [
        ("ship", RunStatus.PENDING),
        ("ack", RunStatus.CANCELLED),
    ]
    async with factory() as verify:
        shipped = await verify.scalar(
            sa.select(JobProviderPhase).where(
                JobProviderPhase.job_id == first_job_id,
                JobProviderPhase.phase == LOCAL_SHIP_PHASE,
            )
        )
        assert shipped is not None and shipped.output_digest
        assert not job_dir.exists()


async def test_ack_terminal_upload_failure_still_acks_and_advances_sweep(
    isolated_engine, api_app, tmp_path, monkeypatch
) -> None:
    """An upload failure or deadline before ack still acks and advances."""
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
    owner = f"fail-ship-{uuid4().hex[:8]}"
    async with factory() as seed, seed.begin():
        seed.add(User(user_id=owner, role=Role.CONTRIBUTOR, display_name="FailShip"))
        await seed.flush()
        await _claude(seed, owner)
        tasks = [
            Task(
                task_id=uuid4(),
                org="fship-org",
                name=f"fship-{i}-{uuid4().hex[:6]}",
                version=1,
                digest=_digest(f"fship-{i}-{uuid4()}"),
                archive_digest=_digest(f"fship-b-{i}-{uuid4()}"),
                contributor_id=owner,
                title=f"Fail ship {i}",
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
            name="Fail Ship BM",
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

    job_dir = tmp_path / str(first_job_id)
    out_dir = job_dir / "jobs" / str(first_job_id)
    out_dir.mkdir(parents=True)
    (out_dir / "trace.txt").write_text("gate output")

    worker = JobService(factory, api_app.state.services, WorkerSettings())
    monkeypatch.setattr(worker, "_phase_report", lambda _j: _return_async(None))
    monkeypatch.setattr(
        "ge_worker.service.ship_run_folder",
        lambda *_a, **_k: (_ for _ in ()).throw(TimeoutError("upload deadline")),
    )

    async with factory() as ack_session:
        job = await ack_session.get(JobSubmission, first_job_id)
        assert job is not None
        job.output_dir = str(out_dir)
        await worker._ack_terminal(ack_session, job, status=RunStatus.CANCELLED)

    async with factory() as verify:
        done_job = await verify.get(JobSubmission, first_job_id)
        assert done_job is not None and done_job.status == RunStatus.CANCELLED
        shipped = await verify.scalar(
            sa.select(JobProviderPhase).where(
                JobProviderPhase.job_id == first_job_id,
                JobProviderPhase.phase == LOCAL_SHIP_PHASE,
            )
        )
        assert shipped is None
        assert job_dir.is_dir()
        refreshed_sweep = await verify.get(HarborCheckSweep, sweep_id)
        assert refreshed_sweep is not None
        assert refreshed_sweep.next_index == 1
        assert refreshed_sweep.current_job_id not in (None, first_job_id)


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
            source=SweepSource("custom", bm_id),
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
    assert page_sizes == [2, 2, 2]
    for jid in job_ids:
        job = await session.get(JobSubmission, jid)
        assert job is not None and job.cancel_requested_at is not None


async def test_reconcile_bounds_ready_sweeps_by_page_size(
    session, users, api_app, monkeypatch
) -> None:
    """Ready-sweep reconciliation processes at most page_size sweeps per pass."""
    from ge_api.services.harbor_check_sweeps import start_harbor_check_sweep
    from ge_core.ports.identity import Principal

    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    await _claude(session, users["contributor"])
    principal = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)

    sweeps: list[HarborCheckSweep] = []
    for i in range(3):
        bm_id, tasks = await _custom_benchmark(
            session, users["contributor"], f"ready-page-{i}", count=2
        )
        sweep = await start_harbor_check_sweep(
            session,
            api_app.state.services,
            principal,
            source=SweepSource("custom", bm_id),
            tasks=tasks,
            estimated_usd=0.10,
        )
        assert sweep.current_job_id is not None
        job = await session.get(JobSubmission, sweep.current_job_id)
        assert job is not None
        job.status = RunStatus.FAILED
        sweeps.append(sweep)
    await session.commit()

    failing_sweep_id = sweeps[0].sweep_id
    real_advance = advance_harbor_check_sweep

    async def fail_first(
        s, services, ended_job_id, *, sweep_id=None, runtime=None
    ) -> int:
        """Fail advancing the oldest sweep so later pages must still be visited."""
        if sweep_id == failing_sweep_id:
            raise RuntimeError("transient oldest-sweep failure")
        return await real_advance(
            s, services, ended_job_id, sweep_id=sweep_id, runtime=runtime
        )

    monkeypatch.setattr(
        "ge_api.services.harbor_check_sweeps.advance_harbor_check_sweep",
        fail_first,
    )
    page_sizes: list[int] = []
    real_execute = session.execute

    async def spy_execute(statement, *args, **kwargs):
        """Record any LIMIT clauses applied to ready-sweep queries."""
        if "harbor_check_sweeps" in str(statement):
            limit_clause = getattr(statement, "_limit_clause", None)
            if limit_clause is not None and hasattr(limit_clause, "value"):
                page_sizes.append(limit_clause.value)
        return await real_execute(statement, *args, **kwargs)

    monkeypatch.setattr(session, "execute", spy_execute)
    moved = await reconcile_harbor_check_sweeps(
        session,
        api_app.state.services,
        session_factory=api_app.state.sessionmaker,
        page_size=2,
    )
    assert moved == 2
    assert page_sizes == [2, 2, 2]
    async with api_app.state.sessionmaker() as verify:
        s0 = await verify.get(HarborCheckSweep, sweeps[0].sweep_id)
        s1 = await verify.get(HarborCheckSweep, sweeps[1].sweep_id)
        s2 = await verify.get(HarborCheckSweep, sweeps[2].sweep_id)
        assert s0 is not None and s0.next_index == 0
        assert s1 is not None and s1.next_index == 1
        assert s2 is not None and s2.next_index == 1


async def _seed_local_gate_job(
    factory, tmp_path, owner: str, run_id: str, specs
) -> None:
    """Seed local docker gate jobs with optional private secrets material."""
    from ge_api.db.tables import ValidityGateRun
    from ge_api.services.gate import GATE_KIND
    from ge_core.models.task import TaskProvenance
    from ge_core.ports.identity import Role
    from ge_core.ports.runner import RunStatus

    async with factory() as seed, seed.begin():
        seed.add(User(user_id=owner, role=Role.CONTRIBUTOR, display_name="Lockfree"))
        await seed.flush()
        for idx, (jid, cancel_at, term_status, attempts, with_secret) in enumerate(
            specs
        ):
            tid, digest = uuid4(), _digest(f"lf-{idx}-{uuid4()}")
            seed.add(
                Task(
                    task_id=tid,
                    org=f"lf-{idx}",
                    name=f"lf-{idx}-{uuid4().hex[:6]}",
                    version=1,
                    digest=digest,
                    archive_digest=_digest(f"lf-b-{idx}-{uuid4()}"),
                    contributor_id=owner,
                    title=f"LF {idx}",
                    domain="testing",
                    provenance=TaskProvenance.CONTRIBUTED,
                    difficulty="medium",
                    category="coding",
                )
            )
            await seed.flush()
            out_dir = tmp_path / str(jid) / "jobs" / str(jid)
            out_dir.mkdir(parents=True)
            (out_dir / "trace.txt").write_text("gate output")
            if with_secret:
                sec = tmp_path / str(jid) / "secrets"
                sec.mkdir()
                (sec / "api.key").write_text("secret-token")
            err = "exhausted" if term_status else None
            seed.add(
                JobSubmission(
                    job_id=jid,
                    kind=GATE_KIND,
                    submitted_by=owner,
                    status=RunStatus.RUNNING,
                    environment="docker",
                    harbor_job_config={},
                    workflow_run_id=run_id,
                    output_dir=str(out_dir),
                    cancel_requested_at=cancel_at,
                    terminal_status=term_status,
                    terminalization_attempts=attempts,
                    max_attempts=3,
                    last_error=err,
                )
            )
            await seed.flush()
            seed.add(
                ValidityGateRun(
                    job_id=jid,
                    task_id=tid,
                    digest=digest,
                    rung=None,
                    oracle_authorized=True,
                )
            )
            await seed.flush()
            seed.add(
                HarborCheckRun(
                    job_id=jid,
                    task_id=tid,
                    active=True,
                    agent="claude-code",
                    model="claude-sonnet-5-5",
                    harbor_version="0.25.0",
                )
            )


def _install_lock_checked_ship(
    factory, monkeypatch, *, timeout_job_id: UUID | None = None
) -> list[UUID]:
    """Verify no JobSubmission row lock is held while gate output ships to CAS."""
    from ge_api.services.run_outputs import ship_run_folder

    upload_calls: list[UUID] = []

    async def lock_checked_ship(job, storage):
        """Assert a competing FOR UPDATE NOWAIT succeeds before archiving."""
        upload_calls.append(job.job_id)
        async with factory() as contender, contender.begin():
            row = await contender.scalar(
                sa.select(JobSubmission)
                .where(JobSubmission.job_id == job.job_id)
                .with_for_update(nowait=True)
            )
            assert row is not None
        if timeout_job_id is not None and job.job_id == timeout_job_id:
            raise TimeoutError("upload deadline")
        return await ship_run_folder(job, storage)

    monkeypatch.setattr("ge_worker.service.ship_run_folder", lock_checked_ship)
    return upload_calls


async def _make_local_worker(factory, api_app, monkeypatch, *, timeout_job_id=None):
    """Build a stubbed JobService with lock-checked local gate archiving."""
    from ge_worker.service import JobService, WorkerSettings

    worker = JobService(factory, api_app.state.services, WorkerSettings())
    monkeypatch.setattr(worker, "_phase_report", lambda _j: _return_async(None))
    calls = _install_lock_checked_ship(
        factory, monkeypatch, timeout_job_id=timeout_job_id
    )
    return worker, calls


async def test_cancel_and_exhausted_terminalization_release_job_lock_before_gate_upload(
    isolated_engine, api_app, tmp_path, monkeypatch
) -> None:
    """Cancel and exhausted terminalization upload gate output without a DB row lock."""
    from datetime import UTC, datetime

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_core.ports.runner import RunStatus

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    cancel_job_id, exhaust_job_id, timeout_job_id = uuid4(), uuid4(), uuid4()
    run_id = "run-lockfree-1"
    await _seed_local_gate_job(
        factory,
        tmp_path,
        f"lockfree-ship-{uuid4().hex[:8]}",
        run_id,
        (
            (cancel_job_id, datetime.now(UTC), None, 0, False),
            (exhaust_job_id, None, RunStatus.FAILED, 3, False),
            (timeout_job_id, None, RunStatus.FAILED, 3, False),
        ),
    )
    worker, upload_calls = await _make_local_worker(
        factory, api_app, monkeypatch, timeout_job_id=timeout_job_id
    )

    await worker.cancel(cancel_job_id, run_id)
    await worker.terminalize(exhaust_job_id, run_id)
    await worker.terminalize(timeout_job_id, run_id)

    assert upload_calls == [cancel_job_id, exhaust_job_id, timeout_job_id]
    async with factory() as verify:
        for jid, expected_status in (
            (cancel_job_id, RunStatus.CANCELLED),
            (exhaust_job_id, RunStatus.FAILED),
        ):
            await _assert_local_ship(
                verify, tmp_path, jid, expected_status, shipped=True
            )
        await _assert_local_ship(
            verify, tmp_path, timeout_job_id, RunStatus.FAILED, shipped=False
        )


async def _assert_local_ship(
    verify, tmp_path, jid: UUID, expected_status, *, shipped: bool
) -> None:
    """Assert job status, ship phase digest presence, and local tree cleanup."""
    from ge_api.db.tables import JobProviderPhase
    from ge_api.services.run_outputs import LOCAL_SHIP_PHASE

    job_row = await verify.get(JobSubmission, jid)
    assert job_row is not None and job_row.status == expected_status
    phase = await verify.scalar(
        sa.select(JobProviderPhase).where(
            JobProviderPhase.job_id == jid,
            JobProviderPhase.phase == LOCAL_SHIP_PHASE,
        )
    )
    if shipped:
        assert phase is not None and bool(phase.output_digest)
        assert not (tmp_path / str(jid)).exists()
    else:
        assert phase is None
        assert (tmp_path / str(jid)).is_dir()


async def test_exhausted_terminalization_discards_secrets_before_gate_upload(
    isolated_engine, api_app, tmp_path, monkeypatch
) -> None:
    """Exhausted local Harbor checks discard secrets before unlocked log archiving."""
    import shutil

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_core.ports.runner import RunStatus

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    jid, run_id = uuid4(), "run-exhaust-sec-1"
    await _seed_local_gate_job(
        factory,
        tmp_path,
        f"exhaust-log-{uuid4().hex[:8]}",
        run_id,
        ((jid, None, RunStatus.FAILED, 3, True),),
    )
    worker, upload_calls = await _make_local_worker(factory, api_app, monkeypatch)
    monkeypatch.setattr(
        worker,
        "_runner_attr",
        lambda _j, attr: (
            (lambda target: shutil.rmtree(tmp_path / str(target) / "secrets"))
            if attr == "discard_secrets"
            else None
        ),
    )
    await worker.terminalize(jid, run_id)

    assert upload_calls == [jid]
    async with factory() as verify:
        await _assert_local_ship(verify, tmp_path, jid, RunStatus.FAILED, shipped=True)


async def test_unlocked_gate_upload_aborts_ack_when_owner_or_status_changes(
    isolated_engine, api_app, tmp_path, monkeypatch
) -> None:
    """Owner, status, or cancel changes mid-upload prevent stale terminal acks."""
    from datetime import UTC, datetime

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import JobProviderPhase
    from ge_api.services.run_outputs import LOCAL_SHIP_PHASE, ship_run_folder
    from ge_core.ports.runner import RunStatus
    from ge_worker.service import JobService, WorkerSettings

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    owner_lost_id, status_lost_id, cancel_lost_id = uuid4(), uuid4(), uuid4()
    run_id = "run-lockfree-race"
    await _seed_local_gate_job(
        factory,
        tmp_path,
        f"race-ack-{uuid4().hex[:8]}",
        run_id,
        (
            (owner_lost_id, None, RunStatus.FAILED, 3, False),
            (status_lost_id, None, RunStatus.FAILED, 3, False),
            (cancel_lost_id, datetime.now(UTC), None, 0, False),
        ),
    )

    mutated: list[UUID] = []

    async def mutating_ship(job, storage):
        """Mutate job row in another transaction while upload runs unlocked."""
        mutated.append(job.job_id)
        async with factory() as contender, contender.begin():
            if job.job_id == owner_lost_id:
                await contender.execute(
                    sa.update(JobSubmission)
                    .where(JobSubmission.job_id == job.job_id)
                    .values(workflow_run_id="run-replacement")
                )
            elif job.job_id == status_lost_id:
                await contender.execute(
                    sa.update(JobSubmission)
                    .where(JobSubmission.job_id == job.job_id)
                    .values(status=RunStatus.SUCCEEDED)
                )
            elif job.job_id == cancel_lost_id:
                await contender.execute(
                    sa.update(JobSubmission)
                    .where(JobSubmission.job_id == job.job_id)
                    .values(cancel_requested_at=None)
                )
        return await ship_run_folder(job, storage)

    worker = JobService(factory, api_app.state.services, WorkerSettings())
    monkeypatch.setattr(worker, "_phase_report", lambda _j: _return_async(None))
    monkeypatch.setattr("ge_worker.service.ship_run_folder", mutating_ship)

    await worker.terminalize(owner_lost_id, run_id)
    await worker.terminalize(status_lost_id, run_id)
    await worker.cancel(cancel_lost_id, run_id)

    assert mutated == [owner_lost_id, status_lost_id, cancel_lost_id]

    async with factory() as verify:
        owner_row = await verify.get(JobSubmission, owner_lost_id)
        assert owner_row is not None
        assert owner_row.status == RunStatus.RUNNING
        assert owner_row.workflow_run_id == "run-replacement"

        status_row = await verify.get(JobSubmission, status_lost_id)
        assert status_row is not None
        assert status_row.status == RunStatus.SUCCEEDED

        cancel_row = await verify.get(JobSubmission, cancel_lost_id)
        assert cancel_row is not None
        assert cancel_row.status == RunStatus.RUNNING
        assert cancel_row.cancel_requested_at is None

        for jid in (owner_lost_id, status_lost_id, cancel_lost_id):
            phase = await verify.scalar(
                sa.select(JobProviderPhase).where(
                    JobProviderPhase.job_id == jid,
                    JobProviderPhase.phase == LOCAL_SHIP_PHASE,
                )
            )
            assert phase is None
            assert (tmp_path / str(jid)).is_dir()


async def test_exhausted_terminalization_commits_gate_claim_before_gateway_release(
    isolated_engine, api_app, tmp_path, monkeypatch
) -> None:
    """Exhausted terminalization commits Harbor/gate claims before releasing gateway."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_core.ports.runner import RunStatus

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    exhaust_job_id = uuid4()
    run_id = "run-commit-before-release"
    await _seed_local_gate_job(
        factory,
        tmp_path,
        f"release-lockfree-{uuid4().hex[:8]}",
        run_id,
        ((exhaust_job_id, None, RunStatus.FAILED, 3, False),),
    )
    worker, _ = await _make_local_worker(factory, api_app, monkeypatch)
    release_calls: list[UUID] = []

    async def lock_checked_release(job: JobSubmission) -> bool:
        """Verify HarborCheckRun and Task locks are released before gateway release."""
        release_calls.append(job.job_id)
        async with factory() as contender, contender.begin():
            run = await contender.scalar(
                sa.select(HarborCheckRun)
                .where(HarborCheckRun.job_id == job.job_id)
                .with_for_update(nowait=True)
            )
            assert run is not None
            assert run.recorded_at is not None
            assert run.active is False
            task = await contender.scalar(
                sa.select(Task)
                .where(Task.task_id == run.task_id)
                .with_for_update(nowait=True)
            )
            assert task is not None
        return True

    monkeypatch.setattr(worker, "_release_gateway_route", lock_checked_release)
    await worker.terminalize(exhaust_job_id, run_id)

    assert release_calls == [exhaust_job_id]
    async with factory() as verify:
        await _assert_local_ship(
            verify, tmp_path, exhaust_job_id, RunStatus.FAILED, shipped=True
        )
