"""Bounded task-version eligibility reads preserve ordered retry choices."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Task, Trial
from ge_api.services import regrade
from ge_api.services.task_storage import TaskStorageUnreachable
from ge_cli_core.harbor.pin import running_harbor_commit
from ge_core.harbor.regrade_policy import HARBOR_COMMIT_KEY
from ge_core.ports.identity import Principal, Role
from ge_core.ports.storage import ObjectStorage


def _choices(count: int = 9) -> tuple[AsyncMock, Trial, list[Task]]:
    """Provide materialized ORM rows in the same newest-first order as SQL."""
    versions = [
        Task(task_id=uuid4(), org="team", name="task", version=version)
        for version in range(count, 0, -1)
    ]
    trial = Trial(task_id=versions[0].task_id, harbor_payload={"step_results": []})
    session = AsyncMock(spec=AsyncSession)
    session.get.return_value = versions[0]
    session.scalars.return_value = versions
    # No regrade of the trial recorded Harbor's refusal (`regrade_refusals` reads none).
    session.execute.return_value = MagicMock(**{"tuples.return_value": []})
    return session, trial, versions


async def test_bundle_reads_overlap_with_at_most_four_and_preserve_order(monkeypatch):
    """All versions and recorded evidence survive out-of-order storage completion."""
    session, trial, versions = _choices()
    storage = AsyncMock(spec=ObjectStorage)
    entered = asyncio.Event()
    release = asyncio.Event()
    active = 0
    peak = 0
    completed: list[int] = []

    async def inspect(task, *, storage: object, **kwargs):
        """Hold four reads together, then complete them out of order."""
        nonlocal active, peak
        assert storage is expected_storage
        assert kwargs["trial"] is trial
        assert session.scalars.await_count == 1
        active += 1
        peak = max(peak, active)
        if active == 4:
            entered.set()
        try:
            await release.wait()
            for _ in range(task.version):
                await asyncio.sleep(0)
            completed.append(task.version)
            return [f"version {task.version}"]
        finally:
            active -= 1

    expected_storage = storage
    monkeypatch.setattr(regrade, "stored_task_regrade_reasons", inspect)
    request = asyncio.create_task(
        regrade.regrade_task_choices(
            session,
            trial,
            principal=Principal(user_id="owner", role=Role.CONTRIBUTOR),
            storage=storage,
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=0.5)
        release.set()
        results = await request
    finally:
        request.cancel()
        await asyncio.gather(request, return_exceptions=True)
    assert peak == 4
    assert active == 0
    assert [choice.task for choice in results] == versions
    assert [choice.refusal for choice in results] == [
        f"task cannot be regraded: version {task.version}" for task in versions
    ]
    assert completed != [task.version for task in versions]


@pytest.mark.parametrize("failure", ["own", "sibling", "outage"])
async def test_bundle_errors_keep_the_existing_retry_policy(monkeypatch, failure):
    """Only an unreadable sibling becomes a refusal; own failures and outages raise."""
    session, trial, versions = _choices(3)
    failed = versions[0] if failure == "own" else versions[1]
    error = (
        TaskStorageUnreachable()
        if failure == "outage"
        else regrade.RegradeEligibilityUnavailable("unreadable")
    )

    async def inspect(task, **_kwargs):
        """Fail one immutable bundle while the others remain regradable."""
        if task is failed:
            raise error
        return []

    monkeypatch.setattr(regrade, "stored_task_regrade_reasons", inspect)
    pending = regrade.regrade_task_choices(
        session,
        trial,
        principal=Principal(user_id="owner", role=Role.CONTRIBUTOR),
        storage=AsyncMock(spec=ObjectStorage),
    )
    if failure != "sibling":
        with pytest.raises(type(error)) as raised:
            await pending
        assert raised.value is error
    else:
        choices = await pending
        assert [choice.refusal for choice in choices] == [
            None,
            "task cannot be regraded: eligibility is temporarily unavailable",
            None,
        ]


async def test_cancelling_choices_drains_active_bundle_reads(monkeypatch):
    """A cancelled request awaits every eligibility coroutine before returning."""
    session, trial, _ = _choices()
    entered = asyncio.Event()
    active = 0

    async def inspect(_task, **_kwargs):
        """Remain in storage until the caller cancels its request."""
        nonlocal active
        active += 1
        if active == 4:
            entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            active -= 1

    monkeypatch.setattr(regrade, "stored_task_regrade_reasons", inspect)
    request = asyncio.create_task(
        regrade.regrade_task_choices(
            session,
            trial,
            principal=Principal(user_id="owner", role=Role.CONTRIBUTOR),
            storage=AsyncMock(spec=ObjectStorage),
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=0.5)
    finally:
        request.cancel()
        await asyncio.gather(request, return_exceptions=True)
    assert request.cancelled()
    assert active == 0


@pytest.mark.parametrize("failure", ["own", "outage"])
async def test_fatal_bundle_errors_cancel_and_drain_blocked_siblings(
    monkeypatch, failure
):
    """A known fatal read returns without waiting for stalled or queued versions."""
    session, trial, versions = _choices()
    failed = versions[0] if failure == "own" else versions[1]
    error = (
        regrade.RegradeEligibilityUnavailable("unreadable")
        if failure == "own"
        else TaskStorageUnreachable()
    )
    entered = asyncio.Event()
    blocked = asyncio.Event()
    started = []
    active = 0

    async def inspect(task, **_kwargs):
        """Fail one read after the first batch starts; every sibling stays blocked."""
        nonlocal active
        started.append(task)
        active += 1
        if active == 4:
            entered.set()
        try:
            await entered.wait()
            if task is failed:
                raise error
            await blocked.wait()
            return []
        finally:
            await asyncio.sleep(0)
            active -= 1

    monkeypatch.setattr(regrade, "stored_task_regrade_reasons", inspect)
    request = asyncio.create_task(
        regrade.regrade_task_choices(
            session,
            trial,
            principal=Principal(user_id="owner", role=Role.CONTRIBUTOR),
            storage=AsyncMock(spec=ObjectStorage),
        )
    )
    try:
        done, _ = await asyncio.wait({request}, timeout=0.5)
        assert request in done, "fatal read waited for blocked sibling bundles"
        with pytest.raises(type(error)) as raised:
            await request
        assert raised.value is error
        assert active == 0
        assert len(started) < len(versions)
    finally:
        request.cancel()
        await asyncio.gather(request, return_exceptions=True)


async def test_the_version_harbor_already_refused_names_that_refusal(monkeypatch):
    """Seven Gemini regrades (2026-10-27) each booted a grader to hear what the trial's
    record already said; the version that graded it is refused, others stay open."""
    session, trial, versions = _choices(2)
    for version in versions:
        version.archive_digest = "sha256:" + "a" * 64
    trial.harbor_payload = {
        HARBOR_COMMIT_KEY: running_harbor_commit(),
        "exception_info": {
            "exception_type": "RegradeError",
            "exception_message": (
                "Task 'apex-agents-v1.1/world-420-lb-02-d6b33bef' cannot regrade "
                "source trial 'sha256-af1caf8d7200ccf393a320102__dQTrTZZ': "
                "/logs/agent/trajectory.json: collection failed in the source "
                "trial; the record does not contain it"
            ),
        },
    }

    async def task_toml(task, **_kwargs):
        """Both bundles hold a single-step task Harbor's step rule accepts."""
        return 'schema_version = "1.4"\n\n[task]\nname = "team/task"\n'

    monkeypatch.setattr(regrade, "stored_task_toml", task_toml)
    principal = Principal(user_id="owner", role=Role.CONTRIBUTOR)
    own, other = await regrade.regrade_task_choices(
        session,
        trial,
        principal=principal,
        storage=AsyncMock(spec=ObjectStorage),
    )

    assert own.task is versions[0] and own.refusal is not None
    assert own.refusal.startswith("task cannot be regraded: Harbor already refused")
    assert "trajectory.json: collection failed" in own.refusal
    assert other.refusal is None
    # The newest version the owner may run, as the lineage read returns it by task id.
    session.execute.return_value = MagicMock(
        **{"tuples.return_value": [(own.task.task_id, own.task)]}
    )
    assert await regrade.latest_regrade_choice(session, [own, other], principal) is own
