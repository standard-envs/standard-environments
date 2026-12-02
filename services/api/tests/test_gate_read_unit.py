"""Unit tests for validity gate read models without a database."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from ge_api.db.tables import (
    DraftQualityCheckRun,
    HarborCheckRun,
    JobSubmission,
    ValidityGateResult,
    ValidityGateRun,
)
from ge_api.services.gate_read import (
    _active_status,
    _harbor_checks_rungs,
    _scored_rung_status,
    read_task_validity_gate,
)
from ge_core.models.task import GateRung
from ge_core.ports.runner import RunStatus

DIGEST = "sha256:" + "a" * 64
T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


class _ExecuteResult:
    """Minimal synchronous SQLAlchemy Result stub for mocked session.execute calls."""

    def __init__(self, *, rows: list | None = None, single: object = None) -> None:
        """Store stub query rows or a single scalar/tuple result."""
        self._rows = rows if rows is not None else []
        self._single = single

    def all(self) -> list:
        """Return all rows."""
        return self._rows

    def one_or_none(self) -> object:
        """Return one row or None."""
        return self._single


def _job(
    *,
    job_id: UUID | None = None,
    status: RunStatus = RunStatus.SUCCEEDED,
    environment: str = "docker",
    region: str | None = "us-central1",
) -> JobSubmission:
    """Construct a real JobSubmission row for gate-read tests."""
    return JobSubmission(
        job_id=job_id or uuid4(),
        kind="validity_gate",
        status=status,
        environment=environment,
        sandbox_region=region,
        harbor_job_config={},
    )


def _gate(
    task_id: UUID,
    *,
    nop_reward: float | None = 0.0,
    oracle_reward: float | None = 1.0,
    nop_exceptions: int | None = 0,
    oracle_exceptions: int | None = 0,
    quality_check_passed: bool = True,
) -> ValidityGateResult:
    """Construct a real ValidityGateResult projection row."""
    passed = (
        (nop_exceptions or 0) == 0
        and (oracle_exceptions or 0) == 0
        and nop_reward == 0.0
        and oracle_reward == 1.0
        and quality_check_passed
    )
    return ValidityGateResult(
        task_id=task_id,
        digest=DIGEST,
        nop_reward=nop_reward,
        oracle_reward=oracle_reward,
        nop_exceptions=nop_exceptions,
        oracle_exceptions=oracle_exceptions,
        canary_present=True,
        schema_valid=True,
        quality_check_passed=quality_check_passed,
        checked_at=T0,
        passed=passed,
    )


def _gate_run(
    task_id: UUID,
    job_id: UUID,
    *,
    rung: GateRung | None,
    requested_at: datetime = T0,
    result_recorded_at: datetime | None = T0,
    predecessor_job_id: UUID | None = None,
) -> ValidityGateRun:
    """Construct a real ValidityGateRun row."""
    return ValidityGateRun(
        job_id=job_id,
        task_id=task_id,
        digest=DIGEST,
        rung=rung,
        requested_at=requested_at,
        result_recorded_at=result_recorded_at,
        predecessor_job_id=predecessor_job_id,
    )


def _harbor_check(job_id: UUID, *, recorded_at: datetime | None = T0) -> HarborCheckRun:
    """Construct a real HarborCheckRun row."""
    return HarborCheckRun(
        job_id=job_id,
        agent="claude-code",
        model="anthropic/claude-sonnet-5-5",
        harbor_version="0.21.0",
        recorded_at=recorded_at,
    )


def _quality_run(
    task_id: UUID,
    job_id: UUID,
    *,
    oracle_job_id: UUID,
    trial_id: UUID | None = None,
    result_recorded_at: datetime | None = None,
) -> DraftQualityCheckRun:
    """Construct a real DraftQualityCheckRun row."""
    return DraftQualityCheckRun(
        job_id=job_id,
        task_id=task_id,
        digest=DIGEST,
        predecessor_oracle_job_id=oracle_job_id,
        harbor_version="0.21.0",
        agent="claude-code",
        model="anthropic/claude-sonnet-5-5",
        rubric_digest=DIGEST,
        prompt_digest=DIGEST,
        output_digest=DIGEST,
        trial_id=trial_id,
        result_recorded_at=result_recorded_at,
    )


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (RunStatus.PENDING, "pending"),
        (RunStatus.RUNNING, "running"),
        (RunStatus.SUCCEEDED, "void"),
        (RunStatus.FAILED, "void"),
        (RunStatus.CANCELLED, "void"),
    ],
)
def test_active_status_maps_job_status(status: RunStatus, expected: str) -> None:
    """Active helper maps only pending and running to live states."""
    assert _active_status(_job(status=status)) == expected


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (RunStatus.PENDING, "pending"),
        (RunStatus.RUNNING, "running"),
        (RunStatus.FAILED, "void"),
    ],
)
def test_scored_rung_status_unrecorded_reads_job_status(
    status: RunStatus, expected: str
) -> None:
    """Unrecorded rungs defer to their job's active lifecycle state."""
    task_id = uuid4()
    job = _job(status=status)
    run = _gate_run(task_id, job.job_id, rung=GateRung.NOP, result_recorded_at=None)
    gate = _gate(task_id, nop_reward=0.0, nop_exceptions=0)
    assert _scored_rung_status(run, job, gate, GateRung.NOP) == expected


@pytest.mark.parametrize(
    ("rung", "gate_overrides", "expected"),
    [
        (GateRung.NOP, {"nop_reward": 0.0, "nop_exceptions": 0}, "pass"),
        (GateRung.NOP, {"nop_reward": 0.5, "nop_exceptions": 0}, "fail"),
        (GateRung.NOP, {"nop_reward": None, "nop_exceptions": 0}, "void"),
        (GateRung.NOP, {"nop_reward": 0.0, "nop_exceptions": 1}, "void"),
        (GateRung.ORACLE, {"oracle_reward": 1.0, "oracle_exceptions": 0}, "pass"),
        (GateRung.ORACLE, {"oracle_reward": 0.25, "oracle_exceptions": 0}, "fail"),
        (GateRung.ORACLE, {"oracle_reward": 1.0, "oracle_exceptions": 2}, "void"),
        (GateRung.ORACLE, {"oracle_reward": None, "oracle_exceptions": None}, "void"),
    ],
)
def test_scored_rung_status_recorded_reads_gate_projection(
    rung: GateRung, gate_overrides: dict[str, object], expected: str
) -> None:
    """Recorded rungs evaluate target reward and exception counts per rung."""
    task_id = uuid4()
    job = _job(status=RunStatus.SUCCEEDED)
    run = _gate_run(task_id, job.job_id, rung=rung, result_recorded_at=T0)
    gate = _gate(task_id, **gate_overrides)  # type: ignore[arg-type]
    assert _scored_rung_status(run, job, gate, rung) == expected


@pytest.mark.parametrize(
    ("recorded_at", "job_status", "quality_passed", "expected_check"),
    [
        (None, RunStatus.RUNNING, True, "running"),
        (T0, RunStatus.CANCELLED, True, "void"),
        (T0, RunStatus.SUCCEEDED, True, "pass"),
        (T0, RunStatus.FAILED, False, "fail"),
    ],
)
def test_harbor_checks_rungs_uses_active_status_when_unrecorded_or_cancelled(
    recorded_at: datetime | None,
    job_status: RunStatus,
    quality_passed: bool,
    expected_check: str,
) -> None:
    """Harbor checks emit all three rungs and treat cancelled checks as void."""
    task_id = uuid4()
    job = _job(status=job_status, environment="gcpbatch", region="us-east1")
    run = _gate_run(task_id, job.job_id, rung=None, result_recorded_at=T0)
    checks = _harbor_check(job.job_id, recorded_at=recorded_at)
    gate = _gate(task_id, quality_check_passed=quality_passed)

    rungs = _harbor_checks_rungs(run, job, checks, gate)

    assert [r.rung for r in rungs] == ["nop", "oracle", "check"]
    assert rungs[2].status == expected_check
    assert all(
        r.job_id == job.job_id
        and r.environment == "gcpbatch"
        and r.region == "us-east1"
        for r in rungs
    )


async def test_read_task_validity_gate_missing_gate_returns_none() -> None:
    """Missing projection row returns None."""
    session = AsyncMock()
    session.get.return_value = None

    assert await read_task_validity_gate(session, uuid4()) is None


@pytest.mark.parametrize("checks_offset_seconds", [0, 60])
async def test_read_task_validity_gate_newer_or_tied_harbor_checks_supersedes_nop(
    checks_offset_seconds: int,
) -> None:
    """A Harbor checks run at or after the latest nop supplies all three rungs."""
    task_id = uuid4()
    gate = _gate(task_id)
    nop_job = _job(environment="docker", region=None)
    nop_run = _gate_run(task_id, nop_job.job_id, rung=GateRung.NOP, requested_at=T0)
    checks_job = _job(environment="gcpbatch", region="us-central1")
    checks_run = _gate_run(
        task_id,
        checks_job.job_id,
        rung=None,
        requested_at=T0 + timedelta(seconds=checks_offset_seconds),
    )
    checks = _harbor_check(checks_job.job_id, recorded_at=T0)

    session = AsyncMock()
    session.get.return_value = gate
    session.execute.side_effect = [
        _ExecuteResult(rows=[(nop_run, nop_job)]),
        _ExecuteResult(single=(checks_run, checks_job, checks)),
    ]

    result = await read_task_validity_gate(session, task_id)

    assert result is not None
    assert [(r.rung, r.job_id, r.status) for r in result.rungs] == [
        ("nop", checks_job.job_id, "pass"),
        ("oracle", checks_job.job_id, "pass"),
        ("check", checks_job.job_id, "pass"),
    ]


async def test_read_task_validity_gate_newer_nop_drops_older_checks_and_unpaired() -> (
    None
):
    """A newer nop ignores older checks and unpaired oracle runs."""
    task_id = uuid4()
    gate = _gate(task_id, nop_reward=0.0, oracle_reward=None)
    nop_job = _job(environment="docker", region=None)
    nop_run = _gate_run(
        task_id,
        nop_job.job_id,
        rung=GateRung.NOP,
        requested_at=T0 + timedelta(minutes=2),
    )
    unpaired_oracle_job = _job()
    unpaired_oracle_run = _gate_run(
        task_id,
        unpaired_oracle_job.job_id,
        rung=GateRung.ORACLE,
        requested_at=T0 + timedelta(minutes=3),
        predecessor_job_id=uuid4(),
    )
    old_checks_job = _job()
    old_checks_run = _gate_run(
        task_id, old_checks_job.job_id, rung=None, requested_at=T0
    )
    old_checks = _harbor_check(old_checks_job.job_id, recorded_at=T0)

    session = AsyncMock()
    session.get.return_value = gate
    session.execute.side_effect = [
        _ExecuteResult(
            rows=[(unpaired_oracle_run, unpaired_oracle_job), (nop_run, nop_job)]
        ),
        _ExecuteResult(single=(old_checks_run, old_checks_job, old_checks)),
    ]

    result = await read_task_validity_gate(session, task_id)

    assert result is not None
    assert [(r.rung, r.job_id, r.status) for r in result.rungs] == [
        ("nop", nop_job.job_id, "pass"),
        ("oracle", None, "not_run"),
        ("check", None, "not_run"),
    ]


async def test_read_task_validity_gate_paired_oracle_without_quality_is_not_run() -> (
    None
):
    """A paired oracle with no quality child returns check status not_run."""
    task_id = uuid4()
    gate = _gate(task_id)
    nop_job = _job()
    nop_run = _gate_run(task_id, nop_job.job_id, rung=GateRung.NOP, requested_at=T0)
    oracle_job = _job()
    oracle_run = _gate_run(
        task_id,
        oracle_job.job_id,
        rung=GateRung.ORACLE,
        requested_at=T0 + timedelta(minutes=1),
        predecessor_job_id=nop_job.job_id,
    )

    session = AsyncMock()
    session.get.return_value = gate
    session.execute.side_effect = [
        _ExecuteResult(rows=[(oracle_run, oracle_job), (nop_run, nop_job)]),
        _ExecuteResult(single=None),
        _ExecuteResult(single=None),
    ]

    result = await read_task_validity_gate(session, task_id)

    assert result is not None
    assert [(r.rung, r.job_id, r.status) for r in result.rungs] == [
        ("nop", nop_job.job_id, "pass"),
        ("oracle", oracle_job.job_id, "pass"),
        ("check", None, "not_run"),
    ]


@pytest.mark.parametrize(
    ("recorded_at", "quality_status", "expected_check"),
    [
        (None, RunStatus.RUNNING, "running"),
        (T0, RunStatus.FAILED, "void"),
    ],
)
async def test_read_task_validity_gate_paired_oracle_unrecorded_or_void_quality(
    recorded_at: datetime | None,
    quality_status: RunStatus,
    expected_check: str,
) -> None:
    """Unrecorded quality maps active status; missing trial_id maps void."""
    task_id = uuid4()
    gate = _gate(task_id)
    nop_job = _job()
    nop_run = _gate_run(task_id, nop_job.job_id, rung=GateRung.NOP, requested_at=T0)
    oracle_job = _job()
    oracle_run = _gate_run(
        task_id,
        oracle_job.job_id,
        rung=GateRung.ORACLE,
        requested_at=T0 + timedelta(minutes=1),
        predecessor_job_id=nop_job.job_id,
    )
    quality_job = _job(status=quality_status, environment="docker", region="us-west1")
    quality = _quality_run(
        task_id,
        quality_job.job_id,
        oracle_job_id=oracle_job.job_id,
        trial_id=None,
        result_recorded_at=recorded_at,
    )

    session = AsyncMock()
    session.get.return_value = gate
    session.execute.side_effect = [
        _ExecuteResult(rows=[(oracle_run, oracle_job), (nop_run, nop_job)]),
        _ExecuteResult(single=None),
        _ExecuteResult(single=(quality, quality_job)),
    ]

    result = await read_task_validity_gate(session, task_id)

    assert result is not None
    check_rung = result.rungs[2]
    assert check_rung.rung == "check"
    assert check_rung.status == expected_check
    assert check_rung.job_id == quality_job.job_id
    assert check_rung.region == "us-west1"
    assert result.quality_report is None
