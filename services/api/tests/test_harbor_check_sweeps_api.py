"""A benchmark Harbor-checks sweep: one enqueue per ended job, and who may press."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from harbor_check_sweep_test_support import (
    _admin_pick,
    _custom_benchmark,
    _jobs,
    _patch_lane,
    _return_async,
)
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
)
from ge_api.services.harbor_check_sweeps import (
    advance_harbor_check_sweep,
)
from ge_api.services.harbor_checks import record_harbor_checks
from ge_api.testing import allow_only_lanes, as_user
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.ports.meter import CeilingDecision, SpendRefused
from ge_core.ports.runner import RunStatus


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


async def test_pressing_admin_can_cancel_dataset_sweep_after_unpublish(
    client, session, users, api_app, monkeypatch
) -> None:
    """An unpublished library dataset lets its pressing admin cancel cleanly."""
    from ge_api.db.tables import CanonicalDatasetPublication

    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    await _claude(session, users["admin"])
    dataset_id, _ = await _benchmark(session, count=2)

    started = await client.post(
        f"/datasets/{dataset_id}/harbor-checks",
        headers=as_user(users["admin"]),
        json={"selection": {"mode": "all"}},
    )
    assert started.status_code == 202, started.text
    first_job_id = started.json()["tasks"][0]["job_id"]
    assert first_job_id is not None

    await session.execute(
        sa.delete(CanonicalDatasetPublication).where(
            CanonicalDatasetPublication.dataset_id == dataset_id
        )
    )
    await session.commit()

    assert (
        await client.get(
            f"/datasets/{dataset_id}/harbor-checks",
            headers=as_user(users["admin"]),
        )
    ).status_code == 404
    assert (
        await client.post(
            f"/datasets/{dataset_id}/harbor-checks/cancel",
            headers=as_user(users["contributor"]),
        )
    ).status_code == 404

    cancelled = await client.post(
        f"/datasets/{dataset_id}/harbor-checks/cancel",
        headers=as_user(users["admin"]),
    )
    assert cancelled.status_code == 202, cancelled.text
    body = cancelled.json()
    assert body["status"] == "cancelled"
    assert body["tasks"] == []
    job = await session.get(JobSubmission, first_job_id)
    assert job is not None and job.cancel_requested_at is not None
    sweep = await session.get(HarborCheckSweep, body["sweep_id"])
    assert sweep is not None and sweep.status == "cancelled"


async def test_active_presser_matches_pick_source_for_custom_and_library(
    client, session, users, api_app, monkeypatch
) -> None:
    """_active_presser matches _pick across custom/ADMINS and library/EVERYONE."""
    from ge_api.analysis_targets import PluginLaunch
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


async def test_start_refusal_redacts_hidden_unapproved_task_name(
    client, session, users, api_app, monkeypatch
) -> None:
    """Starting a sweep refuses without disclosing unreadable unapproved task names."""
    from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
    from ge_api.db.tables.tasks import GENERATED_ORIGIN_UNAPPROVED

    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    await _claude(session, users["contributor"])
    hidden_name = "secret-unapproved-task"
    hidden_task = Task(
        task_id=uuid4(),
        org="hidden-org",
        name=hidden_name,
        version=1,
        digest=_digest("hidden-unapproved"),
        archive_digest=_digest("hidden-unapproved-bundle"),
        contributor_id=users["admin"],
        title="Secret",
        domain="testing",
        visibility=TaskVisibility.PRIVATE,
        provenance=TaskProvenance.CONTRIBUTED,
        generated_origin=GENERATED_ORIGIN_UNAPPROVED,
        difficulty="medium",
        category="coding",
    )
    bm = CustomBenchmark(
        benchmark_id=uuid4(),
        owner_id=users["admin"],
        name=f"hidden-leak-{uuid4().hex[:6]}",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add_all([hidden_task, bm])
    await session.flush()
    session.add(
        CustomBenchmarkTask(
            benchmark_id=bm.benchmark_id,
            ordinal=0,
            task_id=hidden_task.task_id,
            task_digest=hidden_task.digest,
        )
    )
    session.add(
        CustomBenchmarkShare(
            benchmark_id=bm.benchmark_id,
            user_id=users["contributor"],
            granted_by=users["admin"],
            can_edit=True,
        )
    )
    await session.commit()

    response = await client.post(
        f"/custom-benchmarks/{bm.benchmark_id}/harbor-checks",
        headers=as_user(users["contributor"]),
        json={"selection": {"mode": "all"}},
    )
    assert response.status_code == 409, response.text
    assert hidden_name not in response.json()["detail"]


async def test_subset_refusal_matches_nonmember_for_unreadable_benchmark_task(
    client, session, users, api_app, monkeypatch
) -> None:
    """Subset refusals never distinguish an unreadable member from a non-member UUID."""
    from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
    from ge_api.db.tables.tasks import GENERATED_ORIGIN_UNAPPROVED

    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    await _claude(session, users["contributor"])
    own_task = Task(
        task_id=uuid4(),
        org="probe-org",
        name=f"own-probe-{uuid4().hex[:6]}",
        version=1,
        digest=_digest("own-probe"),
        archive_digest=_digest("own-probe-b"),
        contributor_id=users["contributor"],
        title="Own task",
        domain="testing",
        visibility=TaskVisibility.PRIVATE,
        provenance=TaskProvenance.CONTRIBUTED,
        difficulty="medium",
        category="coding",
    )
    hidden_task = Task(
        task_id=uuid4(),
        org="probe-org",
        name=f"hidden-probe-{uuid4().hex[:6]}",
        version=1,
        digest=_digest("hidden-probe"),
        archive_digest=_digest("hidden-probe-b"),
        contributor_id=users["admin"],
        title="Hidden unapproved",
        domain="testing",
        visibility=TaskVisibility.PRIVATE,
        provenance=TaskProvenance.CONTRIBUTED,
        generated_origin=GENERATED_ORIGIN_UNAPPROVED,
        difficulty="medium",
        category="coding",
    )
    bm = CustomBenchmark(
        benchmark_id=uuid4(),
        owner_id=users["admin"],
        name=f"subset-probe-{uuid4().hex[:6]}",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add_all([own_task, hidden_task, bm])
    await session.flush()
    for ordinal, task in enumerate((own_task, hidden_task)):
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
            user_id=users["contributor"],
            granted_by=users["admin"],
            can_edit=True,
        )
    )
    await session.commit()

    non_member_id = uuid4()
    details = []
    for selection_ids in (
        [str(hidden_task.task_id)],
        [str(non_member_id)],
        [str(own_task.task_id), str(hidden_task.task_id)],
        [str(own_task.task_id), str(non_member_id)],
    ):
        resp = await client.post(
            f"/custom-benchmarks/{bm.benchmark_id}/harbor-checks",
            headers=as_user(users["contributor"]),
            json={"selection": {"mode": "subset", "task_ids": selection_ids}},
        )
        assert resp.status_code == 409, resp.text
        details.append(resp.json()["detail"])

    assert details == ["the exact task selection is not runnable"] * 4


async def test_enqueue_harbor_checks_adopts_older_active_check_behind_newer_failed_row(
    session, users, api_app, monkeypatch
) -> None:
    """_latest prefers the active check over a newer failed row so press adopts it."""
    from datetime import timedelta

    from ge_api.db.tables import ValidityGateRun
    from ge_api.services.gate import GATE_KIND
    from ge_api.services.harbor_checks import enqueue_harbor_checks, own_checker_pick

    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    await _claude(session, users["contributor"])
    _, tasks = await _custom_benchmark(
        session, users["contributor"], "older-active", count=1
    )
    task = tasks[0]
    t0 = datetime(2026, 11, 26, 10, 0, tzinfo=UTC)
    t1 = t0 + timedelta(minutes=5)
    older_job_id = uuid4()
    newer_job_id = uuid4()
    for jid, status, ts, active, recorded in (
        (older_job_id, RunStatus.PENDING, t0, True, None),
        (newer_job_id, RunStatus.FAILED, t1, False, t1),
    ):
        session.add(
            JobSubmission(
                job_id=jid,
                kind=GATE_KIND,
                submitted_by=users["contributor"],
                status=status,
                environment="docker",
                harbor_job_config={},
            )
        )
        await session.flush()
        session.add(
            ValidityGateRun(
                job_id=jid,
                task_id=task.task_id,
                digest=task.digest,
                rung=None,
                oracle_authorized=True,
            )
        )
        await session.flush()
        session.add(
            HarborCheckRun(
                job_id=jid,
                task_id=task.task_id,
                active=active,
                agent="claude-code",
                model="claude-sonnet-5-5",
                harbor_version="0.25.0",
                passed=False if recorded else None,
                recorded_at=recorded,
                created_at=ts,
            )
        )
        await session.flush()

    from ge_api.services.harbor_check_sweeps import _subject

    pick = await own_checker_pick(session, users["contributor"])
    res = await enqueue_harbor_checks(
        session,
        _subject(task),
        submitted_by=users["contributor"],
        pressed_by=users["contributor"],
        meter=api_app.state.services.meter,
        environment="docker",
        admit=lambda _gw: _return_async(({}, {})),
        pick=pick,
        estimated_usd=0.05,
    )
    assert res.created is False
    assert res.job.job_id == older_job_id


async def test_fresh_subset_sweep_enqueues_only_selected_tasks_and_refuses_foreign_task(
    client, session, users, api_app, monkeypatch
) -> None:
    """A fresh subset sweep queues only the selected subset and refuses non-members."""
    allow_only_lanes(api_app, "gcpbatch")
    _patch_lane(monkeypatch)
    await _admin_pick(session, users["admin"])
    await _claude(session, users["contributor"])
    dataset_id, ds_tasks = await _benchmark(session, count=3)
    bm_id, bm_tasks = await _custom_benchmark(
        session, users["contributor"], "subset-only", count=3
    )
    _, foreign_tasks = await _custom_benchmark(
        session, users["contributor"], "foreign-only", count=1
    )
    await session.commit()

    bad_ds = await client.post(
        f"/datasets/{dataset_id}/harbor-checks",
        headers=as_user(users["admin"]),
        json={
            "selection": {
                "mode": "subset",
                "task_ids": [
                    str(ds_tasks[1].task_id),
                    str(foreign_tasks[0].task_id),
                ],
            }
        },
    )
    assert bad_ds.status_code == 409, bad_ds.text

    good_ds = await client.post(
        f"/datasets/{dataset_id}/harbor-checks",
        headers=as_user(users["admin"]),
        json={
            "selection": {
                "mode": "subset",
                "task_ids": [str(ds_tasks[1].task_id)],
            }
        },
    )
    assert good_ds.status_code == 202, good_ds.text
    ds_body = good_ds.json()
    assert [t["task_id"] for t in ds_body["tasks"]] == [str(ds_tasks[1].task_id)]
    ds_sweep = await session.get(HarborCheckSweep, ds_body["sweep_id"])
    assert ds_sweep is not None and ds_sweep.task_ids == [ds_tasks[1].task_id]

    ds_job_id = UUID(ds_body["tasks"][0]["job_id"])
    await record_harbor_checks(
        session, ds_job_id, run_status=RunStatus.FAILED, output_dir=None
    )
    moved_ds = await advance_harbor_check_sweep(
        session, api_app.state.services, ds_job_id
    )
    assert moved_ds == 0
    await session.refresh(ds_sweep)
    assert ds_sweep.status == "done"

    await session.execute(
        sa.update(PluginSettings)
        .where(PluginSettings.plugin == "harbor-checks")
        .values(launch="everyone")
    )
    await session.commit()

    bad_custom = await client.post(
        f"/custom-benchmarks/{bm_id}/harbor-checks",
        headers=as_user(users["contributor"]),
        json={
            "selection": {
                "mode": "subset",
                "task_ids": [
                    str(bm_tasks[1].task_id),
                    str(foreign_tasks[0].task_id),
                ],
            }
        },
    )
    assert bad_custom.status_code == 409, bad_custom.text

    good_custom = await client.post(
        f"/custom-benchmarks/{bm_id}/harbor-checks",
        headers=as_user(users["contributor"]),
        json={
            "selection": {
                "mode": "subset",
                "task_ids": [str(bm_tasks[2].task_id)],
            }
        },
    )
    assert good_custom.status_code == 202, good_custom.text
    bm_body = good_custom.json()
    assert [t["task_id"] for t in bm_body["tasks"]] == [str(bm_tasks[2].task_id)]
    bm_sweep = await session.get(HarborCheckSweep, bm_body["sweep_id"])
    assert bm_sweep is not None and bm_sweep.task_ids == [bm_tasks[2].task_id]
    assert len(await _jobs(session)) == 2


async def test_non_owner_launch_access_sees_generic_stop_reason_on_credential_failure(
    client, session, users, api_app, monkeypatch, tmp_path
) -> None:
    """Credential labels/timestamps in stop_reason stay hidden from non-owners."""
    from datetime import timedelta

    from test_harbor_checks_api import _save_pick
    from test_jobs_api import _with_deepseek_byok

    from ge_api.db.tables import UserCredential
    from ge_api.deps import get_harness_registry
    from ge_api.services.harbor_checks import record_harbor_checks
    from ge_core.ports.runner import RunStatus
    from ge_worker.service import JobService

    allow_only_lanes(api_app, "docker")
    _patch_lane(monkeypatch)
    key = await _with_deepseek_byok(api_app, session, tmp_path)
    await session.execute(
        sa.update(UserCredential)
        .where(UserCredential.credential_id == key.credential_id)
        .values(label="prod $ balance key")
    )
    await _save_pick(
        session,
        key.user_id,
        key.credential_id,
        agent="goose",
        model="deepseek/deepseek-flash",
        picked_model="deepseek/deepseek-flash",
    )
    bm_id, _ = await _custom_benchmark(
        session, key.user_id, "cred-stop-reason", count=2
    )
    bm = await session.get(CustomBenchmark, bm_id)
    assert bm is not None
    bm.visibility = "public"
    bm.published_at = datetime.now(UTC)
    bm.published_by = key.user_id
    await session.commit()

    started = await client.post(
        f"/custom-benchmarks/{bm_id}/harbor-checks",
        headers=as_user(key.user_id),
        json={"selection": {"mode": "all"}},
    )
    assert started.status_code == 202, started.text
    first_job_id = UUID(started.json()["tasks"][0]["job_id"])

    registry = await api_app.dependency_overrides[get_harness_registry]()
    await record_harbor_checks(
        session, first_job_id, run_status=RunStatus.FAILED, output_dir=None
    )
    await session.execute(
        sa.update(UserCredential)
        .where(UserCredential.credential_id == key.credential_id)
        .values(expires_at=datetime.now(UTC) - timedelta(hours=1))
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

    viewer_res = await client.get(
        f"/custom-benchmarks/{bm_id}/harbor-checks",
        headers=as_user(users["reviewer"]),
    )
    presser_res = await client.get(
        f"/custom-benchmarks/{bm_id}/harbor-checks",
        headers=as_user(key.user_id),
    )
    assert viewer_res.status_code == 200 and presser_res.status_code == 200
    assert viewer_res.json()["stop_reason"] == "stopped before completion"
    presser_reason = presser_res.json()["stop_reason"] or ""
    assert "prod $ balance key" in presser_reason
    assert "expired at" in presser_reason
