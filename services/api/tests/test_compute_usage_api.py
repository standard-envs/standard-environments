"""The owner reads per-user months, lines, accuracy and attempts (R15-R18)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest

from ge_api.db.tables import (
    ComputeBillLine,
    ComputeUsageAmount,
    ComputeUsageAttempt,
    ComputeUsageClose,
)
from ge_api.testing import as_user
from ge_core.metering.cost_classes import CostClass
from ge_core.metering.payer import PAYER_RULE_VERSION, AttemptOutcome, Payer
from ge_core.metering.usage import AmountKind, UsageSource

OWNER = "dev-admin"
SEPT = "2026-09"
#: 2026-09-14 10:00 in Los Angeles, the bill's day.
T0 = datetime(2026, 9, 14, 17, tzinfo=UTC)
BASE = "/admin/compute-usage"


async def _attempt(
    session,  # noqa: ANN001
    *,
    user: str | None = "dev-contributor",
    lane: str = "gcpbatch",
    feature: str = "harbor_run",
    started: datetime = T0,
    minutes: float | None = 30,
    estimate: int | None = None,
    billed: int | None = None,
    allocated: int | None = None,
    payer: Payer = Payer.USER,
) -> UUID:
    """An attempt with whichever of its numbers are given (None minutes: open)."""
    attempt = ComputeUsageAttempt(
        attempt_key=f"ge-{uuid4()}-agent",
        source=UsageSource.LIVE,
        user_id=user,
        feature=feature,
        lane=lane,
        subject_kind="job",
        subject_id=str(uuid4()),
        phase="agent",
        machine_type="n2-standard-4",
        vcpus=Decimal(4),
        memory_mib=16384,
        provisioning_model="STANDARD",
        started_at=started,
    )
    session.add(attempt)
    await session.flush()
    if minutes is not None:
        session.add(
            ComputeUsageClose(
                attempt_id=attempt.attempt_id,
                running_at=started,
                ended_at=started + timedelta(minutes=minutes),
                outcome=AttemptOutcome.COMPLETED,
                payer=payer,
                payer_rule_version=PAYER_RULE_VERSION,
            )
        )
    account = f"user:{user}" if user else "platform:compute"
    for kind, cents in (
        (AmountKind.ESTIMATE, estimate),
        (AmountKind.ALLOCATED, allocated),
    ):
        if cents is not None:
            session.add(
                ComputeUsageAmount(
                    attempt_id=attempt.attempt_id,
                    kind=kind,
                    account=account,
                    cents=cents,
                    booked_month=SEPT,
                    **(
                        _run(lane, started.date())
                        if kind is AmountKind.ALLOCATED
                        else {}
                    ),
                )
            )
    if billed is not None:
        line = _line(billed * 10_000, CostClass.RUN_COMPUTE)
        session.add(line)
        await session.flush()
        session.add(
            ComputeUsageAmount(
                attempt_id=attempt.attempt_id,
                kind=AmountKind.BILLED,
                account=account,
                cents=billed,
                booked_month=SEPT,
                bill_line_id=line.line_id,
            )
        )
    await session.flush()
    return attempt.attempt_id


#: One allocation run per (service, day), as `allocate_day` writes it.
_RUNS: dict[tuple[str, date], UUID] = {}


def _run(lane: str, day: date) -> dict[str, object]:
    """The allocation fields of *lane*'s service's run for *day*."""
    service = "Cloud Run" if lane == "cloudrun" else "Compute Engine"
    return {
        "allocation_run_id": _RUNS.setdefault((service, day), uuid4()),
        "allocation_service": service,
        "allocation_date": day,
    }


def _line(
    micros: int,
    cost_class: CostClass,
    *,
    service: str = "Compute Engine",
    usage_date: date = date(2026, 9, 14),
) -> ComputeBillLine:
    """One September bill line."""
    return ComputeBillLine(
        line_key=uuid4().hex,
        usage_date=usage_date,
        invoice_month=SEPT,
        booked_month=SEPT,
        service=service,
        sku="sku",
        sku_id="id",
        usage_amount=Decimal(1),
        usage_unit="hour",
        cost_micros=micros,
        credits_micros=0,
        cost_class=cost_class,
        cost_class_version="v",
        exported_at=datetime(2026, 9, 30, tzinfo=UTC),
        import_run_id=uuid4(),
    )






















def test_a_real_zero_sorts_above_a_missing_number() -> None:
    """PR 1053 review: an attempt priced at 0 cents ranks above one with no estimate."""
    from types import SimpleNamespace

    from ge_api.services.compute_usage import _SORTS

    priced = SimpleNamespace(
        estimate=SimpleNamespace(cents=0), billed=SimpleNamespace(cents=0)
    )
    missing = SimpleNamespace(
        estimate=SimpleNamespace(cents=None), billed=SimpleNamespace(cents=None)
    )
    for sort in ("estimate", "billed"):
        assert _SORTS[sort](priced) > _SORTS[sort](missing)


def test_a_group_counts_its_unmatched_attempts_beside_its_sums() -> None:
    """PR 1053 review: an attempt whose bill never matched adds 0 to the billed sum, so
    the group counts it, and the page never shows that 0 as a known amount."""
    from types import SimpleNamespace

    from ge_api.services.compute_usage import Number, NumberState, Totals

    view = SimpleNamespace(
        close=object(),
        estimate=Number(40, NumberState.VALUE),
        billed=Number(None, NumberState.UNMATCHED),
        allocated=Number(45, NumberState.VALUE),
        parts={},
    )
    totals = Totals()
    totals.add(view)  # type: ignore[arg-type]

    assert (totals.billed_cents, totals.unmatched) == (0, 1)


def test_a_negative_billed_adjustment_sorts_above_a_missing_number() -> None:
    """PR 1053 review: a restatement can leave an attempt billed below zero, and that
    known amount still ranks above one with no billed number."""
    from types import SimpleNamespace

    from ge_api.services.compute_usage import _SORTS

    negative = SimpleNamespace(billed=SimpleNamespace(cents=-500))
    missing = SimpleNamespace(billed=SimpleNamespace(cents=None))
    assert _SORTS["billed"](negative) > _SORTS["billed"](missing)




