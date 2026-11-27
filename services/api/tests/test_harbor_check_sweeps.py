"""A benchmark Harbor-checks sweep: one enqueue per ended job, and who may press."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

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
    JobSubmission,
    PluginSettings,
    Task,
)
from ge_api.services.gate import GATE_KIND
from ge_api.services.harbor_check_sweeps import (
    advance_harbor_check_sweep,
    reconcile_harbor_check_sweeps,
)
from ge_api.services.harbor_checks import record_harbor_checks
from ge_api.testing import allow_only_lanes, as_user
from ge_core.models.task import TaskProvenance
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
