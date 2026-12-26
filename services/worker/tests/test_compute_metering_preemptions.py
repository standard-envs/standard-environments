"""Worker metering writes preempted Batch slices and outcomes as platform-paid."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

from ge_api.db.tables import ComputeUsageAttempt, JobSubmission
from ge_core.metering.payer import AttemptOutcome, Payer
from ge_core.metering.usage import UsageSource
from ge_core.ports.runner import PhaseEnding, RunStatus
from ge_worker.metering import JobUsageMeter, close_job_attempts

NOW = datetime(2026, 12, 25, 12, tzinfo=UTC)


class _FakeResult:
    """Minimal SQLAlchemy result wrapper for mocked async sessions."""

    def __init__(self, rows: list[Any]) -> None:
        """Store *rows* to return from `scalars`."""
        self._rows = rows

    def scalars(self) -> list[Any]:
        """Return stored rows."""
        return self._rows


class _NestedTx:
    """No-op async savepoint context manager."""

    async def __aenter__(self) -> _NestedTx:
        """Enter the no-op savepoint."""
        return self

    async def __aexit__(self, *_: object) -> bool:
        """Exit without suppressing errors."""
        return False


class _Session:
    """In-memory session recording inserts into `compute_usage_attempts` and closes."""

    def __init__(self, attempts: list[ComputeUsageAttempt]) -> None:
        """Seed the session with open *attempts*."""
        self.attempts = {a.attempt_key: a for a in attempts}
        self.closed_ids: set[Any] = set()
        self.attempt_inserts: list[dict[str, Any]] = []
        self.close_inserts: list[dict[str, Any]] = []
        self.measurement_inserts: list[dict[str, Any]] = []
        self.committed = 0

    def begin_nested(self) -> _NestedTx:
        """Return a no-op savepoint context manager."""
        return _NestedTx()

    async def __aenter__(self) -> _Session:
        """Enter the session context."""
        return self

    async def __aexit__(self, *_: object) -> bool:
        """Exit without suppressing errors."""
        return False

    async def commit(self) -> None:
        """Count committed calls."""
        self.committed += 1

    async def get(self, _model: Any, _pk: Any) -> Any:
        """Return no job row for measurement lookups."""
        return None

    async def scalars(self, stmt: Any) -> list[Any]:
        """Return empty closed months or open attempts."""
        sql = str(stmt)
        if "compute_month_closes" in sql:
            return []
        return [
            a for a in self.attempts.values() if a.attempt_id not in self.closed_ids
        ]

    async def scalar(self, stmt: Any) -> Any:
        """Record a close insert once or look up an attempt by key."""
        sql = str(stmt)
        if sql.startswith("INSERT INTO compute_usage_closes"):
            params = stmt.compile().params
            aid = params["attempt_id"]
            if aid in self.closed_ids:
                return None
            self.closed_ids.add(aid)
            self.close_inserts.append(dict(params))
            return aid
        params = stmt.compile().params
        key = params.get("attempt_key_1")
        return self.attempts.get(key)

    async def execute(self, stmt: Any) -> _FakeResult:
        """Record attempt and measurement inserts idempotently."""
        sql = str(stmt)
        params = stmt.compile().params
        if sql.startswith("INSERT INTO compute_usage_attempts"):
            key = params["attempt_key"]
            if key not in self.attempts:
                self.attempts[key] = ComputeUsageAttempt(
                    attempt_id=uuid4(),
                    attempt_key=key,
                    source=params["source"],
                    user_id=params["user_id"],
                    organization_id=params["organization_id"],
                    feature=params["feature"],
                    lane=params["lane"],
                    subject_kind=params["subject_kind"],
                    subject_id=params["subject_id"],
                    phase=params["phase"],
                    attempt_number=params["attempt_number"],
                    machine_type=params["machine_type"],
                    vcpus=params["vcpus"],
                    memory_mib=params["memory_mib"],
                    gpu_type=params["gpu_type"],
                    gpu_count=params["gpu_count"],
                    boot_disk_gib=params["boot_disk_gib"],
                    region=params["region"],
                    provisioning_model=params["provisioning_model"],
                    cost_micros_per_second=params["cost_micros_per_second"],
                    charge_micros_per_second=params["charge_micros_per_second"],
                    started_at=params["started_at"],
                    approximations=params["approximations"],
                )
                self.attempt_inserts.append(dict(params))
        elif sql.startswith("INSERT INTO compute_usage_measurements"):
            self.measurement_inserts.append(dict(params))
        return _FakeResult([])


def _attempt(
    job_id: Any, key: str | None = None, phase: str = "agent"
) -> ComputeUsageAttempt:
    """A Spot Batch attempt row with fixed launch rates."""
    return ComputeUsageAttempt(
        attempt_id=uuid4(),
        attempt_key=key or f"ge-{job_id}-{phase}",
        source=UsageSource.LIVE,
        user_id="user-1",
        organization_id="org-1",
        feature="harbor_run",
        lane="gcpbatch",
        subject_kind="job",
        subject_id=str(job_id),
        phase=phase,
        attempt_number=0,
        machine_type="n2-standard-4",
        vcpus=Decimal("4"),
        memory_mib=16384,
        gpu_type=None,
        gpu_count=0,
        boot_disk_gib=50,
        region="us-east1",
        provisioning_model="SPOT",
        cost_micros_per_second=Decimal("500"),
        charge_micros_per_second=Decimal("625"),
        started_at=NOW,
        approximations=[],
    )


async def test_phase_ending_splits_preempted_slices_with_same_rates() -> None:
    """`JobUsageMeter._ended` keeps the main key COMPLETED/USER and writes `-p1`
    PREEMPTED/PLATFORM with identical fixed rates and no copied measurement."""
    job_id = uuid4()
    attempt = _attempt(job_id)
    session = _Session([attempt])
    meter = JobUsageMeter(lambda: session, clock=lambda: NOW)  # type: ignore[arg-type]
    boot1 = NOW + timedelta(seconds=10)
    preempt1 = NOW + timedelta(minutes=6)
    ran2 = NOW + timedelta(minutes=8)
    end2 = NOW + timedelta(minutes=15)

    await meter._ended(
        PhaseEnding(
            attempt_key=attempt.attempt_key,
            running_at=ran2,
            ended_at=end2,
            completed=True,
            machine_type="n2-standard-4",
            usage={"samples": 3, "interval_seconds": 5.0},
            preempted_slices=[
                {"running_at": boot1.isoformat(), "ended_at": preempt1.isoformat()}
            ],
        )
    )

    by_id = {a.attempt_id: a.attempt_key for a in session.attempts.values()}
    closes = {by_id[row["attempt_id"]]: row for row in session.close_inserts}
    assert set(closes) == {attempt.attempt_key, f"{attempt.attempt_key}-p1"}
    main = closes[attempt.attempt_key]
    slice1 = closes[f"{attempt.attempt_key}-p1"]
    assert (main["outcome"], main["payer"], main["running_at"], main["ended_at"]) == (
        AttemptOutcome.COMPLETED,
        Payer.USER,
        ran2,
        end2,
    )
    assert (
        slice1["outcome"],
        slice1["payer"],
        slice1["reason"],
        slice1["running_at"],
        slice1["ended_at"],
    ) == (
        AttemptOutcome.PREEMPTED,
        Payer.PLATFORM,
        "spot_preempted",
        boot1,
        preempt1,
    )
    [inserted] = session.attempt_inserts
    assert inserted["attempt_key"] == f"{attempt.attempt_key}-p1"
    assert inserted["cost_micros_per_second"] == Decimal("500")
    assert inserted["charge_micros_per_second"] == Decimal("625")
    assert inserted["organization_id"] == "org-1"
    assert [m["attempt_id"] for m in session.measurement_inserts] == [
        attempt.attempt_id
    ]


async def test_close_job_attempts_handles_exhausted_spot_and_pre_running_slice() -> (
    None
):
    """Exhausted Spot retries close `-p1` (pre-RUNNING) and main key as PREEMPTED."""
    job_id = uuid4()
    job = JobSubmission(
        job_id=job_id,
        status=RunStatus.FAILED,
        failure_reason="batch_job_failed",
        finished_at=NOW + timedelta(minutes=12),
    )
    attempt = _attempt(job_id)
    session = _Session([attempt])
    preempt1 = NOW + timedelta(minutes=2)
    ran2 = NOW + timedelta(minutes=4)
    end2 = NOW + timedelta(minutes=12)
    report = {
        "phases": {
            "agent": {
                "job_name": f"projects/p/locations/us-east1/jobs/{attempt.attempt_key}",
                "state": "FAILED",
                "running_at": (NOW + timedelta(minutes=1)).isoformat(),
                "machine_started_at": NOW.isoformat(),
                "final_running_at": ran2.isoformat(),
                "ended_at": end2.isoformat(),
                "preempted": True,
                "preempted_slices": [
                    {"running_at": None, "ended_at": preempt1.isoformat()}
                ],
            }
        }
    }

    async def get_report() -> dict[str, Any]:
        """Return the synthetic phase report."""
        return report

    closed = await close_job_attempts(
        session,  # type: ignore[arg-type]
        job,
        RunStatus.FAILED,
        get_report,
        end2,
    )
    by_id = {a.attempt_id: a.attempt_key for a in session.attempts.values()}
    closes = {by_id[row["attempt_id"]]: row for row in session.close_inserts}
    assert closed == 1
    assert set(closes) == {attempt.attempt_key, f"{attempt.attempt_key}-p1"}
    assert (
        closes[attempt.attempt_key]["outcome"],
        closes[attempt.attempt_key]["payer"],
        closes[attempt.attempt_key]["running_at"],
        closes[attempt.attempt_key]["reason"],
    ) == (AttemptOutcome.PREEMPTED, Payer.PLATFORM, ran2, "spot_preempted")
    assert (
        closes[f"{attempt.attempt_key}-p1"]["outcome"],
        closes[f"{attempt.attempt_key}-p1"]["payer"],
        closes[f"{attempt.attempt_key}-p1"]["running_at"],
    ) == (AttemptOutcome.PREEMPTED, Payer.PLATFORM, None)


async def test_close_job_attempts_keeps_succeeded_agent_on_grader_preempt() -> None:
    """`job.failure_reason == spot_preempted` marks only the failed phase."""
    job_id = uuid4()
    job = JobSubmission(
        job_id=job_id,
        status=RunStatus.FAILED,
        failure_reason="spot_preempted",
        finished_at=NOW + timedelta(minutes=10),
    )
    agent = _attempt(job_id, phase="agent")
    grader = _attempt(job_id, phase="grader")
    session = _Session([agent, grader])
    report = {
        "phases": {
            "agent": {
                "job_name": f"projects/p/locations/us-east1/jobs/{agent.attempt_key}",
                "state": "SUCCEEDED",
                "running_at": NOW.isoformat(),
                "ended_at": (NOW + timedelta(minutes=5)).isoformat(),
            },
            "grader": {
                "job_name": f"projects/p/locations/us-east1/jobs/{grader.attempt_key}",
                "state": "FAILED",
                "running_at": (NOW + timedelta(minutes=6)).isoformat(),
                "ended_at": (NOW + timedelta(minutes=10)).isoformat(),
            },
        }
    }

    async def get_report() -> dict[str, Any]:
        """Return the synthetic phase report."""
        return report

    await close_job_attempts(
        session,  # type: ignore[arg-type]
        job,
        RunStatus.FAILED,
        get_report,
        NOW + timedelta(minutes=10),
    )
    by_id = {a.attempt_id: a.attempt_key for a in session.attempts.values()}
    closes = {by_id[row["attempt_id"]]: row for row in session.close_inserts}
    assert (
        closes[agent.attempt_key]["outcome"],
        closes[agent.attempt_key]["payer"],
    ) == (
        AttemptOutcome.COMPLETED,
        Payer.USER,
    )
    assert (
        closes[grader.attempt_key]["outcome"],
        closes[grader.attempt_key]["payer"],
    ) == (
        AttemptOutcome.PREEMPTED,
        Payer.PLATFORM,
    )


async def test_completed_retry_without_final_running_at_falls_back() -> None:
    """Missing `final_running_at` on a succeeded retry uses the last slice end."""
    job_id = uuid4()
    end = NOW + timedelta(minutes=15)
    preempt1 = NOW + timedelta(minutes=6)
    job = JobSubmission(job_id=job_id, status=RunStatus.SUCCEEDED, finished_at=end)
    attempt = _attempt(job_id)
    session = _Session([attempt])
    report = {
        "phases": {
            "agent": {
                "job_name": f"projects/p/locations/us-east1/jobs/{attempt.attempt_key}",
                "state": "SUCCEEDED",
                "running_at": NOW.isoformat(),
                "final_running_at": None,
                "ended_at": end.isoformat(),
                "preempted_slices": [
                    {"running_at": NOW.isoformat(), "ended_at": preempt1.isoformat()}
                ],
            }
        }
    }

    async def get_report() -> dict[str, Any]:
        """Return the synthetic succeeded-retry phase report."""
        return report

    await close_job_attempts(session, job, RunStatus.SUCCEEDED, get_report, end)  # type: ignore[arg-type]
    by_id = {a.attempt_id: a.attempt_key for a in session.attempts.values()}
    closes = {by_id[row["attempt_id"]]: row for row in session.close_inserts}
    assert (
        closes[attempt.attempt_key]["outcome"],
        closes[attempt.attempt_key]["payer"],
        closes[attempt.attempt_key]["running_at"],
    ) == (AttemptOutcome.COMPLETED, Payer.USER, preempt1)
