"""Batch attempts reach the usage books at launch and close by phase or at terminal."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
import sqlalchemy as sa
from google.api_core.exceptions import PermissionDenied
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_plugin_run_activities import LeakedJobs

from ge_api.db.tables import ComputeUsageAttempt, ComputeUsageClose, JobSubmission
from ge_core.adapters.cloud_run_jobs import CloudRunJobError, JobShape
from ge_core.gcp_batch.testing import Harness
from ge_core.lanes import METERED_LANES
from ge_core.ports.runner import (
    LaunchRecord,
    PhaseEnding,
    RunnerLaunchMetering,
    RunStatus,
)
from ge_worker import lost_launches
from ge_worker.metering import (
    JobUsageMeter,
    close_cloud_run,
    cloud_run_recorder,
    record_cloud_run_start,
    record_start,
)

NOW = datetime(2026, 9, 14, 12, tzinfo=UTC)


async def _job(session, *, kind: str = "harbor_run") -> JobSubmission:
    """A gcpbatch job submitted by the dev contributor."""
    job = JobSubmission(
        job_id=uuid4(),
        kind=kind,
        status=RunStatus.RUNNING,
        environment="gcpbatch",
        submitted_by="dev-contributor",
        harbor_job_config={"n_attempts": 1, "agents": [{"name": "nop"}]},
        max_attempts=3,
    )
    session.add(job)
    await session.flush()
    return job


def _launch(job: JobSubmission, phase: str, attempt: int = 0) -> LaunchRecord:
    """The record the Batch runner sends for *phase* (as `_launch_record` builds it)."""
    suffix = f"-r{attempt}" if attempt else ""
    return LaunchRecord(
        job_id=job.job_id,
        attempt_key=f"ge-{job.job_id}-{phase}{suffix}",
        phase=phase,
        attempt=attempt,
        machine_type="n2-standard-4",
        region="us-east1",
        provisioning_model="STANDARD",
        boot_disk_gib=50,
    )


def _meter(session, job: JobSubmission) -> JobUsageMeter:
    """A meter writing through the test transaction."""
    sessions = async_sessionmaker(
        session.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
    )
    return JobUsageMeter(sessions, clock=lambda: NOW)


async def _closes(session, job: JobSubmission) -> dict[str, ComputeUsageClose]:
    """The job's closes keyed by attempt key."""
    rows = await session.execute(
        sa.select(ComputeUsageAttempt.attempt_key, ComputeUsageClose)
        .join(ComputeUsageClose)
        .where(ComputeUsageAttempt.subject_id == str(job.job_id))
    )
    return {key: close for key, close in rows.all()}


async def test_a_books_failure_never_fails_a_cloud_run_finish():
    """PR 1048 review: a `jobs.get` or database error is logged, not raised."""

    class Unreachable:
        """Cloud Run answers no execution read."""

        async def get(self, name):
            """Fail as a 503 would."""
            raise RuntimeError("Cloud Run 503")

    def down():
        """A session factory whose database is unreachable."""
        raise ConnectionError("database down")

    await close_cloud_run(down, Unreachable(), "plugin_run:x", "executions/x")  # type: ignore[arg-type]
    await close_cloud_run(down, Unreachable(), "plugin_run:x", "")  # type: ignore[arg-type]


def test_every_metered_lane_runner_reports_its_launches(tmp_path):
    """The lane rows that meter compute are served by runners with the metering port."""
    assert {"gcpbatch"} == METERED_LANES
    assert isinstance(Harness(tmp_path).runner, RunnerLaunchMetering)


#: What the runner reads off the VM's usage.json and hands over with the ending.
USED = {
    "vm_memory_peak_mib": 5200,
    "vm_memory_total_mib": 7953,
    "trial_memory_peak_mib": 3072,
    "trial_cpu_peak_cores": 1.5,
    "oom_kills": 1,
    "disk_used_gib": 31,
    "disk_total_gib": 49,
    "limit_cpus": None,
    "limit_memory_mib": None,
    "samples": 40,
    "interval_seconds": 5.0,
}
TASK = "sha256:" + "ab" * 32


async def _graded(session, job, phase: str, attempt: int, **used) -> None:
    """One closed attempt of *job*'s *phase* that measured *used*."""
    meter = _meter(session, job)
    await meter.launched(_launch(job, phase, attempt))
    suffix = f"-r{attempt}" if attempt else ""
    await meter.ended(
        PhaseEnding(
            attempt_key=f"ge-{job.job_id}-{phase}{suffix}",
            running_at=NOW,
            ended_at=NOW + timedelta(minutes=3),
            completed=True,
            usage={**USED, "oom_kills": 0, **used},
        )
    )


@pytest.mark.parametrize(
    ("shape", "key"),
    [
        (JobShape("ge-plugin-run", "us-east1", None, None), "trace_conversion:g1"),
        (
            JobShape("ge-plugin-batch-0a6c", "us-east1", None, None, lane="gcpbatch"),
            "ge-plugin-batch-0a6c",
        ),
    ],
    ids=["cloud-run", "batch"],
)
async def test_the_recorder_answers_the_key_it_filed_the_attempt_under(shape, key):
    """STA-456: the launch marks its execution with this key, so it must be the one the
    attempt was written under on either lane."""
    session = AsyncMock()

    @asynccontextmanager
    async def sessions():
        """The mocked session the recorder commits on."""
        yield session

    record = cloud_run_recorder(
        sessions,  # type: ignore[arg-type]
        attempt_key="trace_conversion:g1",
        user_id="u1",
        feature="trace_conversion",
        subject_kind="trace_group",
        subject_id="g1",
    )
    with patch("ge_worker.metering.record_launch", new=AsyncMock()) as written:
        assert await record(shape) == key
    assert written.await_args.args[1].attempt_key == key


async def test_the_recorder_answers_its_key_when_the_commit_raises(caplog):
    """STA-505: a commit whose reply is lost may still have written the attempt, so the
    recorder logs the failure and still answers the key `run` marks the launch with.
    Review (STA-505): ge-core's `test_run_marks_the_execution_with_only_its_attempt_key`
    covers `run` putting that key in the `:run` env."""
    session = AsyncMock()
    session.commit.side_effect = ConnectionError("connection reset after COMMIT")

    @asynccontextmanager
    async def sessions():
        """The mocked session whose commit raises."""
        yield session

    record = cloud_run_recorder(
        sessions,  # type: ignore[arg-type]
        attempt_key="plugin_run:a1",
        user_id="u1",
        feature="plugin_run",
        subject_kind="analysis",
        subject_id="a1",
    )
    shape = JobShape("ge-plugin-run", "us-east1", None, None)
    with (
        patch("ge_worker.metering.record_launch", new=AsyncMock()),
        caplog.at_level(logging.WARNING, logger="ge_worker.metering"),
    ):
        assert await record(shape) == "plugin_run:a1"
    assert "plugin_run:a1" in caplog.text


async def test_launched_execution_asks_open_attempts_newest_first():
    """STA-456: only the subject's attempts with no close are asked, newest first, and
    the first execution a lane finds is the one recovered."""
    newer = ComputeUsageAttempt(attempt_key="plugin_run:a1", started_at=NOW)
    older = ComputeUsageAttempt(
        attempt_key="ge-plugin-batch-0a6c", started_at=NOW - timedelta(minutes=5)
    )
    session = AsyncMock()
    session.scalars.return_value = MagicMock(all=MagicMock(return_value=[newer, older]))

    @asynccontextmanager
    async def sessions():
        """The mocked session holding the two open attempts."""
        yield session

    name = "projects/p/locations/us-east1/jobs/ge-plugin-batch-0a6c"
    jobs = LeakedJobs("ge-plugin-batch-0a6c", name)

    found = await lost_launches.launched_execution(
        sessions,  # type: ignore[arg-type]
        jobs,
        subject_kind="analysis",
        subject_id="a1",
    )

    assert found == name
    assert jobs.asked == ["plugin_run:a1", older.attempt_key]
    sql = " ".join(
        str(
            session.scalars.await_args.args[0].compile(
                compile_kwargs={"literal_binds": True}
            )
        ).split()
    )
    assert "compute_usage_closes" in sql
    assert "subject_kind = 'analysis'" in sql and "subject_id = 'a1'" in sql
    assert sql.endswith("ORDER BY compute_usage_attempts.started_at DESC")


@pytest.mark.parametrize(
    ("attempt_key", "keyed"),
    [(None, False), ("task_qa:s1:2", True)],
    ids=["every-open-attempt", "one-generation"],
)
async def test_launched_execution_reads_only_the_named_open_attempts(
    attempt_key, keyed
):
    """STA-456 review: a Task QA finish names its generation's key, so the lane is never
    asked about another generation's attempt, nor about an attempt already closed."""
    session = AsyncMock()
    session.scalars.return_value = MagicMock(all=MagicMock(return_value=[]))

    @asynccontextmanager
    async def sessions():
        """The mocked session with no open attempts."""
        yield session

    await lost_launches.launched_execution(
        sessions,  # type: ignore[arg-type]
        LeakedJobs("task_qa:s1:2", "e1"),
        subject_kind="task_qa_session",
        subject_id="s1",
        attempt_key=attempt_key,
    )

    sql = " ".join(
        str(
            session.scalars.await_args.args[0].compile(
                compile_kwargs={"literal_binds": True}
            )
        ).split()
    )
    assert ("compute_usage_attempts.attempt_key = 'task_qa:s1:2'" in sql) is keyed
    assert (
        "NOT (EXISTS (SELECT * FROM compute_usage_closes WHERE "
        "compute_usage_closes.attempt_id = compute_usage_attempts.attempt_id))"
    ) in sql


async def test_launched_execution_falls_back_when_the_lane_cannot_be_read(caplog):
    """STA-456 review: a lane refusing the lookup answers "" and logs it; the finish
    tests show each caller then still closes the attempt and deletes the secret."""
    attempt = ComputeUsageAttempt(attempt_key="task_qa:s1:2", started_at=NOW)
    session = AsyncMock()
    session.scalars.return_value = MagicMock(all=MagicMock(return_value=[attempt]))

    @asynccontextmanager
    async def sessions():
        """The mocked session holding one open attempt."""
        yield session

    refused = CloudRunJobError("Cloud Run 403: permission denied")
    jobs = MagicMock(launched=AsyncMock(side_effect=refused))

    with caplog.at_level(logging.WARNING, logger="ge_worker.lost_launches"):
        found = await lost_launches.launched_execution(
            sessions,  # type: ignore[arg-type]
            jobs,
            subject_kind="task_qa_session",
            subject_id="s1",
        )

    assert found == ""
    assert "s1" in caplog.text


@pytest.mark.parametrize("refuses", ["session", "query"])
async def test_launched_execution_falls_back_when_the_database_cannot_be_read(
    refuses, caplog
):
    """STA-505: if the session or query raises, the lookup logs the subject and answers
    "", so the finishes still close usage and delete secrets, as on a refused lane.
    Review (STA-505): passing on base is no defect; PR 3581's review asked for this
    coverage, and it fails with the outer `except` in `lost_launches.py` removed."""
    session = AsyncMock()
    session.scalars.side_effect = ConnectionError("database unreachable")

    @asynccontextmanager
    async def sessions():
        """The mocked session factory, refusing to open in the session case."""
        if refuses == "session":
            raise ConnectionError("database unreachable")
        yield session

    jobs = MagicMock(launched=AsyncMock())

    with caplog.at_level(logging.WARNING, logger="ge_worker.lost_launches"):
        found = await lost_launches.launched_execution(
            sessions,  # type: ignore[arg-type]
            jobs,
            subject_kind="analysis",
            subject_id="a1",
        )

    assert found == ""
    assert "a1" in caplog.text
    jobs.launched.assert_not_awaited()


async def test_launched_execution_asks_on_when_one_lane_refuses(caplog):
    """STA-456 review: a Batch lane that refuses the newest attempt's lookup does not
    hide an older Cloud Run attempt whose execution can still be found and stopped."""
    newer = ComputeUsageAttempt(attempt_key="ge-plugin-batch-0a6c", started_at=NOW)
    older = ComputeUsageAttempt(
        attempt_key="plugin_run:a1", started_at=NOW - timedelta(minutes=5)
    )
    session = AsyncMock()
    session.scalars.return_value = MagicMock(all=MagicMock(return_value=[newer, older]))

    @asynccontextmanager
    async def sessions():
        """The mocked session holding the two open attempts."""
        yield session

    name = "namespaces/p/jobs/ge-probe-plugin-run/executions/ge-probe-plugin-run-x1"
    refused = PermissionDenied("Batch 403: permission denied")
    jobs = MagicMock(launched=AsyncMock(side_effect=[refused, name]))

    with caplog.at_level(logging.WARNING, logger="ge_worker.lost_launches"):
        found = await lost_launches.launched_execution(
            sessions,  # type: ignore[arg-type]
            jobs,
            subject_kind="analysis",
            subject_id="a1",
        )

    assert found == name
    assert "a1" in caplog.text


async def test_record_start_inserts_idempotently_and_returns_false_when_unknown():
    """`record_start` skips unknown or already-started keys and inserts once."""
    from uuid import UUID

    session = AsyncMock()
    session.scalar.return_value = None
    assert await record_start(session, "missing-key", NOW) is False
    session.execute.assert_not_awaited()
    select_sql = str(session.scalar.await_args.args[0].compile())
    assert "LEFT OUTER JOIN compute_usage_starts" in select_sql
    assert "compute_usage_starts.attempt_id IS NULL" in select_sql

    aid = UUID(int=42)
    session.scalar.return_value = aid
    assert await record_start(session, "known-key", NOW) is True
    [stmt] = session.execute.await_args.args
    sql = str(stmt.compile())
    assert "INSERT INTO compute_usage_starts" in sql
    assert "ON CONFLICT" in sql


async def test_job_usage_meter_and_cloud_run_start_fail_open_on_db_error(caplog):
    """Start hooks never fail a launch or poll when the database is unavailable."""

    @asynccontextmanager
    async def broken_sessions():
        """Simulate a database outage."""
        raise ConnectionError("db down")
        yield  # pragma: no cover

    meter = JobUsageMeter(broken_sessions)  # type: ignore[arg-type]
    with caplog.at_level(logging.WARNING, logger="ge_worker.metering"):
        await meter.started("ge-job-agent", NOW)
        await record_cloud_run_start(broken_sessions, "plugin_run:a1", NOW)  # type: ignore[arg-type]
    assert "ge-job-agent" in caplog.text
    assert "plugin_run:a1" in caplog.text
