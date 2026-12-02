"""Billed matching and the daily split give attempts their bill-backed numbers."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import (
    ComputeBillLine,
    ComputePrice,
    ComputeUsageAmount,
    ComputeUsageAttempt,
    ComputeUsageClose,
)
from ge_core.metering.cost_classes import CostClass
from ge_core.metering.payer import PAYER_RULE_VERSION, AttemptOutcome, Payer
from ge_core.metering.usage import AmountKind, UsageSource
from ge_worker.usage_allocate import (
    allocate_usage,
    split_cents,
    write_billed,
    write_estimates,
)

JOB = "c50ca9ba-6026-41cb-9d33-11a235d6316e"
#: 2026-08-01 10:00 in Los Angeles, the bill's day.
T0 = datetime(2026, 8, 1, 17, tzinfo=UTC)
DAY = date(2026, 8, 1)
NOW = datetime(2026, 8, 3, tzinfo=UTC)


@pytest.fixture
def sessions(isolated_engine):
    """Sessions on the isolated test database."""
    return async_sessionmaker(isolated_engine, expire_on_commit=False)


async def _attempt(
    sessions,  # noqa: ANN001
    key: str,
    minutes: float | None,
    *,
    lane: str = "gcpbatch",
    phase: str | None = "agent",
    vcpus: int | None = 4,
    memory_mib: int | None = 16384,
    payer: Payer = Payer.USER,
    machine_type: str = "n2-standard-4",
    gpu_type: str | None = None,
    gpu_count: int = 0,
) -> UUID:
    """A launched attempt that ran *minutes* from T0 and closed (None: still open)."""
    attempt_id = uuid4()
    async with sessions() as session, session.begin():
        session.add(
            ComputeUsageAttempt(
                attempt_id=attempt_id,
                attempt_key=key,
                source=UsageSource.LIVE,
                user_id="alice",
                feature="benchmark",
                lane=lane,
                subject_kind="job" if lane != "cloudrun" else "analysis",
                subject_id=JOB if lane != "cloudrun" else key,
                phase=phase,
                machine_type=machine_type if lane != "cloudrun" else None,
                vcpus=None if vcpus is None else Decimal(vcpus),
                memory_mib=memory_mib,
                region="us-east1",
                provisioning_model="STANDARD",
                gpu_type=gpu_type,
                gpu_count=gpu_count,
                started_at=T0,
            )
        )
        if minutes is not None:
            await session.flush()
            session.add(
                ComputeUsageClose(
                    attempt_id=attempt_id,
                    running_at=T0,
                    ended_at=T0 + timedelta(minutes=minutes),
                    outcome=AttemptOutcome.COMPLETED,
                    payer=payer,
                    payer_rule_version=PAYER_RULE_VERSION,
                )
            )
    return attempt_id


async def _bill(
    sessions,  # noqa: ANN001
    cents: int,
    *,
    batch_job_id: str | None = None,
    service: str = "Compute Engine",
    sku: str = "N2 Instance Core running in Americas",
    restatement: bool = False,
    key: str | None = None,
    labelled: bool = True,
) -> None:
    """One run-compute bill line of *cents* for the job's agent phase on DAY."""
    async with sessions() as session, session.begin():
        session.add(
            ComputeBillLine(
                line_key=key or uuid4().hex,
                usage_date=DAY,
                invoice_month="2026-08",
                booked_month="2026-08",
                service=service,
                sku=sku,
                sku_id="BB77-5FDA-69D9",
                region="us-east1",
                resource_name="vm",
                batch_job_id=batch_job_id,
                ge_job_id=JOB if labelled else None,
                ge_phase="agent" if labelled else None,
                usage_amount=Decimal(1),
                usage_unit="hour",
                cost_micros=cents * 10_000,
                credits_micros=0,
                cost_class=CostClass.RUN_COMPUTE,
                cost_class_version="v",
                is_restatement=restatement,
                exported_at=T0 + timedelta(hours=len(key or "") + 1),
                import_run_id=uuid4(),
            )
        )


async def _amounts(sessions, kind: AmountKind) -> dict[UUID, list[ComputeUsageAmount]]:  # noqa: ANN001
    """Each attempt's amounts of *kind*, oldest first."""
    async with sessions() as session:
        rows = await session.scalars(
            sa.select(ComputeUsageAmount)
            .where(ComputeUsageAmount.kind == kind)
            .order_by(ComputeUsageAmount.recorded_at)
        )
        found: dict[UUID, list[ComputeUsageAmount]] = {}
        for row in rows:
            found.setdefault(row.attempt_id, []).append(row)
        return found






















def test_shares_sum_to_the_pool_with_remainders_to_the_largest() -> None:
    """Three equal weights over 100 cents: 34, 33, 33, the first taking the cent."""
    assert split_cents(100, [Decimal(1)] * 3) == [34, 33, 33]
    assert sum(split_cents(101, [Decimal(2), Decimal(3), Decimal(5)])) == 101
    assert split_cents(7, []) == []


















