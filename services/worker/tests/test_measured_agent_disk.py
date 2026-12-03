"""A task's measured agent-disk and grader peaks, kept per paying account, size that
account's next launch and kept launch need (STA-170, trial 3a9217b9)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql

from ge_core.gcp_batch.manifest import AGENT_DISK_PEAK, GRADER_PEAK, KEPT_BOOT_DISK
from ge_core.gcp_batch.usage import PhaseUsage
from ge_core.ports.runner import JobSpec
from ge_worker import metering
from ge_worker import service as worker_service
from ge_worker.service import JobService

TASK = "sha256:" + "ab" * 32
CONFIG = {
    "tasks": [{"path": f"cas:{TASK}"}],
    "agents": [{"name": "claude-code", "model_name": "anthropic/claude-sonnet-5-5"}],
}


def _sql(statement: Any) -> str:
    """*statement* as PostgreSQL text with its values inlined."""
    return str(
        statement.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )


async def test_a_phases_disk_peak_is_stored_with_its_measurement():
    """A Batch job's peak reaches `compute_usage_measurements` under its task's digest,
    the key the task's next launch reads it by."""
    session = AsyncMock()
    session.get.return_value = SimpleNamespace(
        harbor_job_config=CONFIG, source_agent_job_id=None
    )
    attempt: Any = SimpleNamespace(
        attempt_id=uuid4(), subject_kind="job", subject_id=str(uuid4())
    )
    await metering._record_measurement(
        session, attempt, PhaseUsage(disk_used_gib=31, disk_peak_gib=49)
    )
    insert = session.execute.await_args.args[0]
    params = insert.compile(dialect=postgresql.dialect()).params
    assert params["task_digest"] == TASK
    assert (params["disk_used_gib"], params["disk_peak_gib"]) == (31, 49)


async def test_the_measured_agent_disk_is_the_tasks_agent_peak_over_every_agent():
    """One account's agent-phase peaks of a task from any agent and model, failed runs
    included; the grader's peak, which holds the agent tree, is no agent disk."""
    session = AsyncMock()
    session.scalar.return_value = 80
    assert await metering.measured_agent_disk(session, CONFIG, owner="owner-a") == 80
    sql = _sql(session.scalar.await_args.args[0])
    where = sql.split("WHERE", 1)[1]
    assert "max(compute_usage_measurements.disk_peak_gib)" in sql
    assert f"compute_usage_measurements.task_digest = '{TASK}'" in where
    assert "compute_usage_attempts.phase = 'agent'" in where
    assert "compute_usage_measurements.agent" not in where
    assert "compute_usage_measurements.model" not in where
    assert "job_submissions" not in sql


@pytest.mark.parametrize(
    ("owner", "match"),
    [
        ("owner-b", "compute_usage_attempts.user_id IS NOT DISTINCT FROM 'owner-b'"),
        (None, "compute_usage_attempts.user_id IS NOT DISTINCT FROM NULL"),
    ],
)
async def test_another_accounts_agent_disk_never_sizes_this_one(owner, match):
    """Owner A's peaks are not read for owner B's launch, nor for a launch the platform
    pays; each reads only the attempts metered to its own account."""
    session = AsyncMock()
    session.scalar.return_value = None
    assert await metering.measured_agent_disk(session, CONFIG, owner=owner) is None
    where = _sql(session.scalar.await_args.args[0]).split("WHERE", 1)[1]
    assert match in where


@pytest.mark.parametrize(
    ("owner", "match"),
    [
        ("owner-b", "compute_usage_attempts.user_id IS NOT DISTINCT FROM 'owner-b'"),
        (None, "compute_usage_attempts.user_id IS NOT DISTINCT FROM NULL"),
    ],
)
async def test_another_accounts_grader_peak_never_sizes_this_one(owner, match):
    """The grader peak of the task, agent and model is read from the launch's own
    account only, as the agent disk is."""
    session = AsyncMock()
    session.execute.return_value = SimpleNamespace(one=lambda: (2.0, 4096, False))
    peak = await metering.measured_grader_peak(session, CONFIG, owner=owner)
    assert peak == {"cores": 2.0, "memory_mib": 4096}
    where = _sql(session.execute.await_args.args[0]).split("WHERE", 1)[1]
    assert match in where


async def test_a_job_of_several_tasks_has_no_measured_agent_disk():
    """A job naming no single task matches no measurement and reads nothing."""
    session = AsyncMock()
    two = {"tasks": [{"path": f"cas:{TASK}"}, {"path": f"cas:{TASK}"}]}
    assert await metering.measured_agent_disk(session, two, owner="owner-a") is None
    session.scalar.assert_not_awaited()


def _service_with_peaks(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A JobService whose measured peaks exist only in owner A's account."""

    async def agent_disk(_session: Any, config: Any, *, owner: str | None) -> Any:
        """Owner A's 80 GiB agent-disk peak for this task."""
        return 80 if config == CONFIG and owner == "owner-a" else None

    async def grader_peak(
        _session: Any, config: Any, _source: Any = None, *, owner: str | None
    ) -> Any:
        """Owner A's grader peak for this task."""
        if config == CONFIG and owner == "owner-a":
            return {"cores": 2.0, "memory_mib": 4096}
        return None

    monkeypatch.setattr(worker_service, "measured_agent_disk", agent_disk)
    monkeypatch.setattr(worker_service, "measured_grader_peak", grader_peak)
    return JobService.__new__(JobService)


@pytest.mark.parametrize(
    ("owner", "kwargs"),
    [
        ("owner-a", {AGENT_DISK_PEAK: 80}),
        ("owner-b", {}),
    ],
)
async def test_an_agent_disk_peak_sizes_only_its_own_accounts_launch(
    monkeypatch, owner, kwargs
):
    """Owner A's 80 GiB peak sizes A's next launch and leaves owner B's at the
    declared size."""
    service = _service_with_peaks(monkeypatch)
    spec = JobSpec(job_id=uuid4(), harbor_job_config=CONFIG)
    sized = await service._with_agent_disk(AsyncMock(), spec, owner)
    assert sized.environment_kwargs == kwargs


@pytest.mark.parametrize(
    ("kept", "kwargs"), [(50, {KEPT_BOOT_DISK: 50}), (None, {AGENT_DISK_PEAK: 80})]
)
async def test_a_child_launches_on_its_kept_needs_disk_not_a_later_peak(
    monkeypatch, kept, kwargs
):
    """B's need was kept at 50 GB before a sibling raised the task's peak to 80 GiB,
    so B launches on 50; a job with no kept need takes the peak."""
    service = _service_with_peaks(monkeypatch)
    session = AsyncMock()
    session.scalar.return_value = kept
    spec = JobSpec(job_id=uuid4(), harbor_job_config=CONFIG)
    sized = await service._with_launch_disk(session, spec, "owner-a")
    assert sized.environment_kwargs == kwargs


@pytest.mark.parametrize(
    ("owner", "kwargs"),
    [
        ("owner-a", {GRADER_PEAK: {"cores": 2.0, "memory_mib": 4096}}),
        ("owner-b", {}),
    ],
)
async def test_a_grader_peak_sizes_only_its_own_accounts_launch(
    monkeypatch, owner, kwargs
):
    """Owner A's grader peak sizes A's next grader and leaves owner B's at the
    declared limits."""
    service = _service_with_peaks(monkeypatch)
    spec = JobSpec(job_id=uuid4(), harbor_job_config=CONFIG)
    sized = await service._with_grader_peak(AsyncMock(), spec, None, owner)
    assert sized.environment_kwargs == kwargs


class _Session:
    """One session whose single row read answers *row*."""

    def __init__(self, row: Any) -> None:
        """Answer *row* to the row read."""
        self.row = row

    async def __aenter__(self) -> _Session:
        """The session itself."""
        return self

    async def __aexit__(self, *_exc: object) -> None:
        """Nothing to release."""

    async def scalar(self, _statement: Any) -> Any:
        """The pending group child."""
        return self.row

    async def commit(self) -> None:
        """Nothing to commit."""


@pytest.mark.parametrize(
    ("owner", "kwargs"),
    [
        ("owner-a", {AGENT_DISK_PEAK: 80}),
        ("owner-b", {}),
    ],
)
async def test_a_kept_launch_need_carries_the_tasks_measured_agent_disk(
    monkeypatch, owner, kwargs
):
    """A group child's kept need is sized like its launch, from its own account's
    peak, so the group's quota check holds the disk the launch takes."""
    job_id = uuid4()
    row = SimpleNamespace(
        harbor_job_config=CONFIG,
        environment="gcpbatch",
        environment_kwargs={},
        submitted_by=owner,
    )
    seen: list[Any] = []
    kept: dict[Any, Any] = {}

    async def launch_need(spec: Any) -> str:
        """Record the spec the lane sizes."""
        seen.append(spec)
        return "need"

    async def record_launch_needs(_session: Any, needs: dict[Any, Any]) -> None:
        """Keep what the lane derived."""
        kept.update(needs)

    service = _service_with_peaks(monkeypatch)
    monkeypatch.setattr(
        worker_service.store, "record_launch_needs", record_launch_needs
    )
    service._sessionmaker = lambda: _Session(row)
    service._services = SimpleNamespace(
        runner_for=lambda _env: SimpleNamespace(launch_need=launch_need)
    )
    await service._keep_launch_need(job_id, "run-1")
    assert seen[0].environment_kwargs == kwargs
    assert kept == {job_id: "need"}
