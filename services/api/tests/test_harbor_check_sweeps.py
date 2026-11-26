"""A benchmark Harbor-checks sweep: one enqueue per ended job, and who may press."""

from __future__ import annotations

from uuid import uuid4

import sqlalchemy as sa
from run_groups_api_support import _benchmark
from test_harbor_checks_api import _claude

from ge_api.db.tables import (
    HarborCheckRun,
    HarborCheckSweep,
    JobSubmission,
    PluginSettings,
)
from ge_api.services.gate import GATE_KIND
from ge_api.services.harbor_check_sweeps import (
    advance_harbor_check_sweep,
    reconcile_harbor_check_sweeps,
)
from ge_api.services.harbor_checks import record_harbor_checks
from ge_api.testing import allow_only_lanes, as_user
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
    assert len(await _jobs(session)) == 1
