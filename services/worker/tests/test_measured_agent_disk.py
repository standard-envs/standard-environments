"""A task's measured agent-disk peak is stored at close and sizes its next agent disk,
at launch and in a group child's kept launch need (STA-170, trial 3a9217b9)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

from sqlalchemy.dialects import postgresql

from ge_core.gcp_batch.manifest import AGENT_DISK_PEAK
from ge_core.gcp_batch.usage import PhaseUsage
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
    """The sampler's peak reaches `compute_usage_measurements`, where the next launch
    of the task reads it."""
    session = AsyncMock()
    attempt: Any = SimpleNamespace(
        attempt_id=uuid4(), subject_kind="plugin_run", subject_id="x"
    )
    await metering._record_measurement(
        session, attempt, PhaseUsage(disk_used_gib=31, disk_peak_gib=49)
    )
    insert = session.execute.await_args.args[0]
    params = insert.compile(dialect=postgresql.dialect()).params
    assert (params["disk_used_gib"], params["disk_peak_gib"]) == (31, 49)


async def test_the_measured_agent_disk_is_the_tasks_agent_peak_over_every_agent():
    """One task's agent-phase peaks from any agent and model, failed runs included;
    the grader's peak, which holds the agent tree, is no agent disk."""
    session = AsyncMock()
    session.scalar.return_value = 80
    assert await metering.measured_agent_disk(session, CONFIG) == 80
    sql = _sql(session.scalar.await_args.args[0])
    where = sql.split("WHERE", 1)[1]
    assert "max(compute_usage_measurements.disk_peak_gib)" in sql
    assert f"compute_usage_measurements.task_digest = '{TASK}'" in where
    assert "compute_usage_attempts.phase = 'agent'" in where
    assert "compute_usage_measurements.agent" not in where
    assert "compute_usage_measurements.model" not in where
    assert "job_submissions" not in sql


async def test_a_job_of_several_tasks_has_no_measured_agent_disk():
    """A job naming no single task matches no measurement and reads nothing."""
    session = AsyncMock()
    two = {"tasks": [{"path": f"cas:{TASK}"}, {"path": f"cas:{TASK}"}]}
    assert await metering.measured_agent_disk(session, two) is None
    session.scalar.assert_not_awaited()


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


async def test_a_kept_launch_need_carries_the_tasks_measured_agent_disk(monkeypatch):
    """A group child's kept need is sized like its launch, so the group's quota check
    holds the disk the launch takes."""
    job_id = uuid4()
    row = SimpleNamespace(
        harbor_job_config=CONFIG, environment="gcpbatch", environment_kwargs={}
    )
    seen: list[Any] = []
    kept: dict[Any, Any] = {}

    async def launch_need(spec: Any) -> str:
        """Record the spec the lane sizes."""
        seen.append(spec)
        return "need"

    async def measured(_session: Any, config: Any) -> int | None:
        """80 GiB for this job's task."""
        return 80 if config == CONFIG else None

    async def record_launch_needs(_session: Any, needs: dict[Any, Any]) -> None:
        """Keep what the lane derived."""
        kept.update(needs)

    monkeypatch.setattr(worker_service, "measured_agent_disk", measured)
    monkeypatch.setattr(
        worker_service.store, "record_launch_needs", record_launch_needs
    )
    service: Any = JobService.__new__(JobService)
    service._sessionmaker = lambda: _Session(row)
    service._services = SimpleNamespace(
        runner_for=lambda _env: SimpleNamespace(launch_need=launch_need)
    )
    await service._keep_launch_need(job_id, "run-1")
    assert seen[0].environment_kwargs == {AGENT_DISK_PEAK: 80}
    assert kept == {job_id: "need"}
