"""Billed matching and the daily split give attempts their bill-backed numbers."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

from ge_api.db.tables import (
    ComputeUsageAttempt,
    ComputeUsageClose,
)
from ge_core.metering.payer import PAYER_RULE_VERSION, AttemptOutcome, Payer
from ge_core.metering.pricing import ADDRESS_SKU
from ge_core.metering.usage import UsageSource
from ge_worker import usage_allocate
from ge_worker.usage_allocate import (
    _Attempt,
    allocate_day,
    split_cents,
)

JOB = "c50ca9ba-6026-41cb-9d33-11a235d6316e"
#: 2026-08-01 10:00 in Los Angeles, the bill's day.
T0 = datetime(2026, 8, 1, 17, tzinfo=UTC)
DAY = date(2026, 8, 1)
NOW = datetime(2026, 8, 3, tzinfo=UTC)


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


def test_shares_sum_to_the_pool_with_remainders_to_the_largest() -> None:
    """Three equal weights over 100 cents: 34, 33, 33, the first taking the cent."""
    assert split_cents(100, [Decimal(1)] * 3) == [34, 33, 33]
    assert sum(split_cents(101, [Decimal(2), Decimal(3), Decimal(5)])) == 101
    assert split_cents(7, []) == []


def _vm(vcpus: int, memory_mib: int) -> _Attempt:
    """A Batch VM attempt that ran an hour from T0, as `record_launch` writes it."""
    row = ComputeUsageAttempt(
        attempt_id=uuid4(),
        attempt_key=str(uuid4()),
        source=UsageSource.LIVE,
        user_id="alice",
        feature="benchmark",
        lane="gcpbatch",
        subject_kind="job",
        subject_id=JOB,
        phase="agent",
        machine_type="n2-standard-4",
        vcpus=Decimal(vcpus),
        memory_mib=memory_mib,
        region="us-east1",
        provisioning_model="STANDARD",
        started_at=T0,
    )
    close = ComputeUsageClose(
        attempt_id=row.attempt_id,
        running_at=T0,
        ended_at=T0 + timedelta(hours=1),
        outcome=AttemptOutcome.COMPLETED,
        payer=Payer.USER,
        payer_rule_version=PAYER_RULE_VERSION,
    )
    return _Attempt(row, close)


async def test_an_address_line_splits_by_seconds_not_machine_size(monkeypatch) -> None:  # noqa: ANN001
    """VMs of any size that ran equally long get equal shares of an address line."""
    small, large = _vm(4, 16384), _vm(16, 65536)
    session = MagicMock()
    lines = MagicMock(tuples=lambda: [(ADDRESS_SKU, 1_000_000)])
    session.execute = AsyncMock(return_value=lines)
    monkeypatch.setattr(
        usage_allocate, "_attempts", AsyncMock(return_value=[small, large])
    )
    monkeypatch.setattr(usage_allocate, "_latest_split", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        usage_allocate, "load_closed_months", AsyncMock(return_value=frozenset())
    )
    assert await allocate_day(session, "Compute Engine", DAY, now=NOW)
    added = [call.args[0] for call in session.add.call_args_list]
    assert {(a.attempt_id, a.part, a.cents) for a in added} == {
        (small.row.attempt_id, "address", 50),
        (large.row.attempt_id, "address", 50),
    }
