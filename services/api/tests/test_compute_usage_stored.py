"""The owner's compute usage reads come from stored rows that books inserts ask for,
and read exactly what calculating them from the books reads."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import event

from ge_api.db.tables import (
    ComputeBillLine,
    ComputeUsageAmount,
    ComputeUsageAttempt,
    ComputeUsageClose,
)
from ge_api.services import compute_usage_stored as stored
from ge_api.services.worker_wakes import LIVE_CHANNEL, WorkerWakes
from ge_core.metering.cost_classes import CostClass
from ge_core.metering.payer import PAYER_RULE_VERSION, AttemptOutcome, Payer
from ge_core.metering.usage import AmountKind, UsageSource

OWNER = "dev-admin"
OCT = "2026-10"
NOV = "2026-11"
BASE = "/admin/compute-usage"
#: 2026-11-10 09:00 in Los Angeles, the bill's day.
T0 = datetime(2026, 11, 10, 17, tzinfo=UTC)
DAY = date(2026, 11, 10)
L4 = "Nvidia L4 GPU running in Americas"


def _line(
    sku: str,
    micros: int,
    *,
    service: str = "Compute Engine",
    cost_class: CostClass = CostClass.RUN_COMPUTE,
    usage_date: date = DAY,
    batch_job_id: str | None = None,
    booked_month: str = NOV,
    restatement: bool = False,
) -> ComputeBillLine:
    """One imported export line, as `billing_sync` writes it."""
    return ComputeBillLine(
        line_key=uuid4().hex,
        usage_date=usage_date,
        invoice_month=NOV,
        booked_month=booked_month,
        service=service,
        sku=sku,
        sku_id=uuid4().hex[:14].upper(),
        region="us-east1",
        batch_job_id=batch_job_id,
        usage_amount=Decimal("3.5"),
        usage_unit="hour",
        cost_micros=micros,
        credits_micros=0,
        cost_class=cost_class,
        cost_class_row="run" if cost_class is CostClass.RUN_COMPUTE else "other",
        cost_class_version="2026-10-18.1",
        is_restatement=restatement,
        exported_at=datetime(2026, 11, 12, tzinfo=UTC),
        import_run_id=uuid4(),
    )


async def _attempt(
    session,  # noqa: ANN001
    *,
    user: str | None = "dev-contributor",
    lane: str = "gcpbatch",
    feature: str = "harbor_run",
    started: datetime = T0,
    minutes: float | None = 45,
    payer: Payer = Payer.USER,
    gpu: bool = False,
) -> ComputeUsageAttempt:
    """An attempt and its close, as the runner's meter records them."""
    key = f"plugin_run:{uuid4()}" if lane == "cloudrun" else f"ge-{uuid4()}-agent"
    attempt = ComputeUsageAttempt(
        attempt_key=key,
        source=UsageSource.LIVE,
        user_id=user,
        feature=feature,
        lane=lane,
        subject_kind="job" if lane != "cloudrun" else "analysis",
        subject_id=str(uuid4()),
        phase="agent" if lane != "cloudrun" else None,
        machine_type="g2-standard-8" if gpu else "n2-standard-4",
        vcpus=Decimal(8 if gpu else 4),
        memory_mib=32768 if gpu else 16384,
        gpu_type="L4" if gpu else None,
        gpu_count=1 if gpu else 0,
        boot_disk_gib=100,
        region="us-east1",
        provisioning_model="SPOT",
        started_at=started,
    )
    session.add(attempt)
    await session.flush()
    if minutes is not None:
        session.add(
            ComputeUsageClose(
                attempt_id=attempt.attempt_id,
                running_at=started + timedelta(minutes=1),
                ended_at=started + timedelta(minutes=minutes),
                outcome=AttemptOutcome.COMPLETED,
                payer=payer,
                payer_rule_version=PAYER_RULE_VERSION,
            )
        )
        await session.flush()
    return attempt


def _account(attempt: ComputeUsageAttempt) -> str:
    """The ledger account its amounts post to."""
    return f"user:{attempt.user_id}" if attempt.user_id else "platform:compute"


async def _estimate(session, attempt: ComputeUsageAttempt, cents: int) -> None:  # noqa: ANN001
    """The pass's estimate for *attempt*."""
    session.add(
        ComputeUsageAmount(
            attempt_id=attempt.attempt_id,
            kind=AmountKind.ESTIMATE,
            account=_account(attempt),
            cents=cents,
            booked_month=NOV,
            price_ids=[uuid4()],
        )
    )
    await session.flush()


@contextmanager
def _statements(session) -> Iterator[list[str]]:  # noqa: ANN001
    """Every statement the session's engine sends inside the block."""
    sent: list[str] = []
    engine = session.bind.sync_engine

    def _record(_conn, _cursor, statement, *_args) -> None:  # noqa: ANN001
        """Keep the statement's text."""
        sent.append(statement)

    event.listen(engine, "before_cursor_execute", _record)
    try:
        yield sent
    finally:
        event.remove(engine, "before_cursor_execute", _record)


@pytest.fixture
def wakes(monkeypatch) -> WorkerWakes:
    """A listener that is up, with worker start's own ask stubbed out."""
    wakes = WorkerWakes()
    wakes.resync()
    monkeypatch.setattr(stored, "worker_wakes", wakes)
    monkeypatch.setattr(stored, "ask_for_stale_rows", AsyncMock())
    monkeypatch.setattr(stored, "FIRST_BACKOFF_SECONDS", 0.05)
    return wakes


async def test_a_failing_pass_keeps_doubling_its_wait_with_no_ceiling(
    monkeypatch, wakes
) -> None:
    """A pass that keeps failing waits 1, 2, 4 ... s with no ceiling (Code rule 12); the
    next ask's own notice ends a long wait."""
    monkeypatch.setattr(stored, "FIRST_BACKOFF_SECONDS", 1.0)
    monkeypatch.setattr(stored, "drain_asks", AsyncMock(return_value=True))
    stop = asyncio.Event()
    waited: list[float | None] = []

    async def _wait(_changed, _stop, delay) -> None:  # noqa: ANN001
        """Record the wait instead of sleeping it; stop after seven."""
        waited.append(delay)
        if len(waited) == 7:
            stop.set()

    monkeypatch.setattr(stored, "wait_for_change", _wait)
    await asyncio.wait_for(stored.compute_usage_stored(object(), stop), 2)

    assert waited == [1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 64.0]


async def test_the_consumer_passes_on_a_notice_and_retries_only_a_failure(
    monkeypatch, wakes
) -> None:
    """One pass at start, one per notice, a retry after a failed pass, and none idle."""
    passes: list[bool] = []
    ran = asyncio.Event()
    outcomes = iter([False, True, False])

    async def _drain(_factory, *, spend_alert_threshold_cents) -> bool:  # noqa: ANN001
        """Record the pass and report the next scripted outcome."""
        assert spend_alert_threshold_cents is None
        failed = next(outcomes, False)
        passes.append(failed)
        ran.set()
        return failed

    monkeypatch.setattr(stored, "drain_asks", _drain)
    stop = asyncio.Event()
    running = asyncio.create_task(stored.compute_usage_stored(object(), stop))
    try:
        await asyncio.wait_for(ran.wait(), 2)
        ran.clear()
        wakes.receive(None, 0, LIVE_CHANNEL, stored.SUBJECT)
        while len(passes) < 3:
            await asyncio.wait_for(ran.wait(), 2)
            ran.clear()
        await asyncio.sleep(0.3)
        assert passes == [False, True, False]
    finally:
        stop.set()
        await asyncio.wait_for(running, 2)
