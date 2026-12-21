"""Batch close stores VM transfer byte totals as untrusted observations only."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import ComputeUsageAttempt, JobSubmission
from ge_api.services.transfer_accounting import transfer_accounting_scope
from ge_core.metering.payer import AttemptOutcome, Payer
from ge_core.ports.runner import RunStatus
from ge_worker import metering

_BYTE_COLUMNS = (
    "cas_read_bytes",
    "registry_pull_bytes",
    "net_rx_bytes",
    "net_tx_bytes",
)


@pytest.fixture
def gateway_wakes() -> None:
    """This isolated measurement test never launches a gateway."""


def _compiled_measurement(session: AsyncMock) -> tuple[str, dict[str, Any]]:
    """Return the SQL text and bound params for the measurement INSERT."""
    assert session.execute.await_args is not None
    statement = session.execute.await_args.args[0]
    compiled = statement.compile(dialect=postgresql.dialect())
    return str(compiled), dict(compiled.params)


def _byte_params(params: dict[str, Any]) -> dict[str, Any]:
    """Extract the four transfer byte columns from compiled INSERT params."""
    return {column: params.get(column) for column in _BYTE_COLUMNS}


def _batch_attempt(
    *,
    attempt_id: UUID | None = None,
    attempt_key: str = "ge-batch-1-agent",
    subject_kind: str = "analysis",
    subject_id: str | None = None,
) -> ComputeUsageAttempt:
    """Build a user-paid GCP Batch attempt in us-east1."""
    return ComputeUsageAttempt(
        attempt_id=attempt_id or uuid4(),
        attempt_key=attempt_key,
        lane="gcpbatch",
        user_id="user-1",
        organization_id=str(uuid4()),
        subject_kind=subject_kind,
        subject_id=subject_id or str(uuid4()),
        region="us-east1",
    )


async def test_user_paid_batch_close_stores_observations_without_transfer_writer_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cross-region Batch usage stores the four totals and makes no transfer call."""
    when = datetime(2026, 12, 21, tzinfo=UTC)
    ended = when + timedelta(seconds=30)
    attempt = _batch_attempt()
    session = AsyncMock()
    session.scalar.side_effect = [attempt, attempt.attempt_id, attempt.attempt_id]
    estimate = AsyncMock()
    charge = AsyncMock()
    monkeypatch.setattr(metering, "_record_estimate", estimate)
    monkeypatch.setattr(metering, "_record_charge", charge)
    writer = AsyncMock()

    with transfer_accounting_scope(writer):
        closed = await metering.record_close(
            session,
            attempt.attempt_key,
            running_at=when,
            ended_at=ended,
            outcome=AttemptOutcome.COMPLETED,
            usage={
                "cas_read_bytes": 123,
                "registry_pull_bytes": 456,
                "registry_pull_bytes_by_region": {"europe-west1": 456},
                "net_rx_bytes": 789,
                "net_tx_bytes": 12,
            },
        )

    assert closed is True
    writer.assert_not_awaited()
    estimate.assert_awaited_once_with(
        session, attempt, Payer.USER, when, ended, closed_months=None
    )
    charge.assert_awaited_once_with(session, attempt, Payer.USER, when, ended)
    sql, params = _compiled_measurement(session)
    assert "INSERT INTO compute_usage_measurements" in sql
    assert _byte_params(params) == {
        "cas_read_bytes": 123,
        "registry_pull_bytes": 456,
        "net_rx_bytes": 789,
        "net_tx_bytes": 12,
    }


async def test_map_only_registry_evidence_keeps_total_null_and_skips_transfer_writer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A regional map alone never synthesizes registry_pull_bytes or a transfer leg."""
    when = datetime(2026, 12, 21, tzinfo=UTC)
    attempt = _batch_attempt()
    session = AsyncMock()
    session.scalar.side_effect = [attempt, attempt.attempt_id, attempt.attempt_id]
    monkeypatch.setattr(metering, "_record_estimate", AsyncMock())
    monkeypatch.setattr(metering, "_record_charge", AsyncMock())
    writer = AsyncMock()

    with transfer_accounting_scope(writer):
        await metering.record_close(
            session,
            attempt.attempt_key,
            running_at=when,
            ended_at=when,
            outcome=AttemptOutcome.COMPLETED,
            usage={"registry_pull_bytes_by_region": {"europe-west1": 456}},
        )

    writer.assert_not_awaited()
    _, params = _compiled_measurement(session)
    assert _byte_params(params) == {
        "cas_read_bytes": None,
        "registry_pull_bytes": None,
        "net_rx_bytes": None,
        "net_tx_bytes": None,
    }


async def test_late_first_measurement_inserts_without_close_lookup_or_transfer() -> (
    None
):
    """A late first measurement stores totals without reading ComputeUsageClose."""
    when = datetime(2026, 12, 21, tzinfo=UTC)
    attempt = _batch_attempt()
    session = AsyncMock()
    session.scalar.side_effect = [attempt, None, attempt.attempt_id]
    writer = AsyncMock()

    with transfer_accounting_scope(writer):
        closed = await metering.record_close(
            session,
            attempt.attempt_key,
            running_at=when,
            ended_at=when + timedelta(hours=1),
            outcome=AttemptOutcome.FAILED,
            usage={
                "cas_read_bytes": 20,
                "registry_pull_bytes": 40,
                "registry_pull_bytes_by_region": {"europe-west1": 40},
                "net_rx_bytes": 60,
                "net_tx_bytes": 80,
            },
        )

    assert closed is True
    writer.assert_not_awaited()
    session.get.assert_not_awaited()
    _, params = _compiled_measurement(session)
    assert _byte_params(params) == {
        "cas_read_bytes": 20,
        "registry_pull_bytes": 40,
        "net_rx_bytes": 60,
        "net_tx_bytes": 80,
    }


async def test_duplicate_close_uses_on_conflict_do_nothing_and_skips_transfer() -> None:
    """A duplicate close keeps idempotent measurement insert with no transfer call."""
    when = datetime(2026, 12, 21, tzinfo=UTC)
    attempt = _batch_attempt()
    session = AsyncMock()
    session.scalar.side_effect = [attempt, None, None]
    writer = AsyncMock()

    with transfer_accounting_scope(writer):
        closed = await metering.record_close(
            session,
            attempt.attempt_key,
            running_at=when,
            ended_at=when,
            outcome=AttemptOutcome.COMPLETED,
            usage={
                "cas_read_bytes": 123,
                "registry_pull_bytes": 456,
                "registry_pull_bytes_by_region": {"europe-west1": 456},
                "net_rx_bytes": 789,
                "net_tx_bytes": 12,
            },
        )

    assert closed is True
    writer.assert_not_awaited()
    session.get.assert_not_awaited()
    sql, params = _compiled_measurement(session)
    assert "ON CONFLICT (attempt_id) DO NOTHING" in sql
    assert _byte_params(params) == {
        "cas_read_bytes": 123,
        "registry_pull_bytes": 456,
        "net_rx_bytes": 789,
        "net_tx_bytes": 12,
    }


async def test_terminal_recovery_stores_phase_observations_without_transfer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Terminal sweep closes the Batch attempt with its four totals and no transfer."""
    when = datetime(2026, 12, 21, tzinfo=UTC)
    job_id = uuid4()
    attempt_key = f"ge-{job_id}-agent"
    attempt = _batch_attempt(
        attempt_key=attempt_key, subject_kind="job", subject_id=str(job_id)
    )
    job = JobSubmission(
        job_id=job_id,
        kind="harbor_run",
        status=RunStatus.SUCCEEDED,
        environment="gcpbatch",
        submitted_by="user-1",
        harbor_job_config={},
        usage_close_pending=True,
    )

    @asynccontextmanager
    async def _nested():
        """Simulate a SQLAlchemy savepoint without a database."""
        yield

    session = AsyncMock()
    session.begin_nested = MagicMock(side_effect=_nested)
    session.scalars.return_value = [attempt]
    session.scalar.side_effect = [attempt, attempt.attempt_id, attempt.attempt_id]
    session.get.return_value = job
    monkeypatch.setattr(metering, "_record_estimate", AsyncMock())
    monkeypatch.setattr(metering, "_record_charge", AsyncMock())
    writer = AsyncMock()

    async def _metadata() -> dict[str, Any]:
        """Return a Batch phase report carrying the VM transfer counters."""
        return {
            "phases": {
                "agent": {
                    "job_name": f"projects/p/locations/us-east1/jobs/{attempt_key}",
                    "state": "SUCCEEDED",
                    "running_at": when.isoformat(),
                    "ended_at": (when + timedelta(seconds=10)).isoformat(),
                    "machine_type": "n2-standard-4",
                    "usage": {
                        "cas_read_bytes": 123,
                        "registry_pull_bytes": 456,
                        "registry_pull_bytes_by_region": {"europe-west1": 456},
                        "net_rx_bytes": 789,
                        "net_tx_bytes": 12,
                    },
                }
            }
        }

    with transfer_accounting_scope(writer):
        await metering.close_job_attempts(
            session,
            job,
            RunStatus.SUCCEEDED,
            _metadata,
            when + timedelta(seconds=15),
            final=True,
            closed_months=set(),
        )

    assert job.usage_close_pending is False
    writer.assert_not_awaited()
    _, params = _compiled_measurement(session)
    assert _byte_params(params) == {
        "cas_read_bytes": 123,
        "registry_pull_bytes": 456,
        "net_rx_bytes": 789,
        "net_tx_bytes": 12,
    }


async def test_measurement_preserves_measured_zero_distinct_from_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit zeros stay 0 while omitted, negative, or conflicting stay None."""
    when = datetime(2026, 12, 21, tzinfo=UTC)
    monkeypatch.setattr(metering, "_record_estimate", AsyncMock())
    monkeypatch.setattr(metering, "_record_charge", AsyncMock())

    attempt_zero = _batch_attempt()
    session_zero = AsyncMock()
    session_zero.scalar.side_effect = [
        attempt_zero,
        attempt_zero.attempt_id,
        attempt_zero.attempt_id,
    ]
    await metering.record_close(
        session_zero,
        attempt_zero.attempt_key,
        running_at=when,
        ended_at=when,
        outcome=AttemptOutcome.COMPLETED,
        usage={
            "cas_read_bytes": 0,
            "registry_pull_bytes": 0,
            "registry_pull_bytes_by_region": {},
            "net_rx_bytes": 0,
            "net_tx_bytes": 0,
        },
    )
    _, zero_params = _compiled_measurement(session_zero)
    assert _byte_params(zero_params) == {
        "cas_read_bytes": 0,
        "registry_pull_bytes": 0,
        "net_rx_bytes": 0,
        "net_tx_bytes": 0,
    }

    attempt_unknown = _batch_attempt()
    session_unknown = AsyncMock()
    session_unknown.scalar.side_effect = [
        attempt_unknown,
        attempt_unknown.attempt_id,
        attempt_unknown.attempt_id,
    ]
    await metering.record_close(
        session_unknown,
        attempt_unknown.attempt_key,
        running_at=when,
        ended_at=when,
        outcome=AttemptOutcome.COMPLETED,
        usage={
            "cas_read_bytes": -1,
            "registry_pull_bytes": 500,
            "registry_pull_bytes_by_region": {"europe-west1": 100},
            "net_rx_bytes": 0,
        },
    )
    _, unknown_params = _compiled_measurement(session_unknown)
    assert _byte_params(unknown_params) == {
        "cas_read_bytes": None,
        "registry_pull_bytes": None,
        "net_rx_bytes": 0,
        "net_tx_bytes": None,
    }


async def test_bigint_overflow_normalizes_to_null_without_failing_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Counts past signed 64-bit BIGINT become None while valid values survive."""
    when = datetime(2026, 12, 21, tzinfo=UTC)
    max_bigint = (1 << 63) - 1
    attempt = _batch_attempt()
    session = AsyncMock()
    session.scalar.side_effect = [attempt, attempt.attempt_id, attempt.attempt_id]
    monkeypatch.setattr(metering, "_record_estimate", AsyncMock())
    monkeypatch.setattr(metering, "_record_charge", AsyncMock())
    writer = AsyncMock()

    with transfer_accounting_scope(writer):
        await metering.record_close(
            session,
            attempt.attempt_key,
            running_at=when,
            ended_at=when,
            outcome=AttemptOutcome.COMPLETED,
            usage={
                "samples": 5,
                "cas_read_bytes": max_bigint + 1,
                "registry_pull_bytes": max_bigint + 1,
                "registry_pull_bytes_by_region": {"europe-west1": max_bigint + 1},
                "net_rx_bytes": max_bigint,
                "net_tx_bytes": 0,
            },
        )

    writer.assert_not_awaited()
    _, params = _compiled_measurement(session)
    assert params["samples"] == 5
    assert _byte_params(params) == {
        "cas_read_bytes": None,
        "registry_pull_bytes": None,
        "net_rx_bytes": max_bigint,
        "net_tx_bytes": 0,
    }
