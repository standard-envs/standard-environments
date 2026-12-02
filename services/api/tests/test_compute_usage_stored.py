"""The owner's compute usage reads come from stored rows that books inserts ask for,
and read exactly what calculating them from the books reads."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    ComputeBillLine,
    ComputeUsageAmount,
    ComputeUsageAttempt,
    ComputeUsageAttemptNumbers,
    ComputeUsageClose,
    ComputeUsageDayAsk,
    ComputeUsageMonthAsk,
    ComputeUsageMonthLines,
    ComputeUsageNumberAsk,
)
from ge_api.routers import compute_usage as compute_usage_router
from ge_api.services import compute_usage_stored as stored
from ge_api.services.compute_usage import (
    LINES_VERSION,
    NUMBERS_VERSION,
    attempt_numbers,
    cloud_run_pools,
    month_lines,
    months,
    stored_month_lines,
)
from ge_api.services.worker_wakes import LIVE_CHANNEL, WorkerWakes
from ge_api.testing import as_user, drain_usage_asks, worker_sessions
from ge_core.metering.cost_classes import CostClass
from ge_core.metering.payer import PAYER_RULE_VERSION, AttemptOutcome, Payer
from ge_core.metering.usage import AmountKind, UsageSource

OWNER = "dev-admin"
OCT = "2026-10"
NOV = "2026-11"
DEC = "2026-12"
BASE = "/admin/compute-usage"
#: 2026-11-10 09:00 in Los Angeles, the bill's day.
T0 = datetime(2026, 11, 10, 17, tzinfo=UTC)
DAY = date(2026, 11, 10)
OCT_DAY = date(2026, 10, 15)
N2_CORE = "N2 Instance Core running in Americas"
N2_RAM = "N2 Instance Ram running in Americas"
L4 = "Nvidia L4 GPU running in Americas"
RUN_CPU = "Jobs CPU in us-east1"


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


async def _billed(
    session,  # noqa: ANN001
    attempt: ComputeUsageAttempt,
    sku: str,
    cents: int,
    *,
    restatement: bool = False,
) -> None:
    """A bill line for *attempt*'s Batch job and its billed (or adjustment) row."""
    line = _line(
        sku, cents * 10_000, batch_job_id=attempt.attempt_key, restatement=restatement
    )
    session.add(line)
    await session.flush()
    session.add(
        ComputeUsageAmount(
            attempt_id=attempt.attempt_id,
            kind=AmountKind.ADJUSTMENT if restatement else AmountKind.BILLED,
            account=_account(attempt),
            cents=cents,
            booked_month=NOV,
            bill_line_id=line.line_id,
        )
    )
    await session.flush()


async def _allocation_run(
    session,  # noqa: ANN001
    service: str,
    shares: list[tuple[ComputeUsageAttempt, str, int]],
    *,
    hour: int,
    day: date = DAY,
    booked_month: str = NOV,
) -> UUID:
    """One allocation run of *day*'s pool, as `allocate_day` appends it at *hour*
    on 2026-11-12 (a test transaction's `now()` would tie every run)."""
    run_id = uuid4()
    session.add_all(
        ComputeUsageAmount(
            attempt_id=attempt.attempt_id,
            kind=AmountKind.ALLOCATED,
            account=_account(attempt),
            cents=cents,
            booked_month=booked_month,
            split_ratio=Decimal("0.5"),
            allocation_run_id=run_id,
            allocation_service=service,
            allocation_date=day,
            part=part,
            recorded_at=datetime(2026, 11, 12, hour, tzinfo=UTC),
        )
        for attempt, part, cents in shares
    )
    await session.flush()
    return run_id


async def _november(session) -> dict[str, ComputeUsageAttempt]:  # noqa: ANN001
    """November shaped like production: two people, the platform, GPU, restatements,
    Cloud Run, an open attempt, a superseded run, and every line's cost class."""
    a = await _attempt(session)
    b = await _attempt(
        session, user="dev-reviewer", gpu=True, started=T0 + timedelta(hours=1)
    )
    c = await _attempt(
        session, user=None, feature="dataset_images", payer=Payer.PLATFORM
    )
    d = await _attempt(session, lane="cloudrun", feature="run-analysis", minutes=12)
    e = await _attempt(session, minutes=None, started=T0 + timedelta(hours=2))
    f = await _attempt(session, started=T0 - timedelta(days=6), minutes=30)
    for attempt, cents in ((a, 40), (b, 310), (c, 25), (d, 3), (f, 11)):
        await _estimate(session, attempt, cents)
    await _billed(session, a, N2_CORE, 30)
    await _billed(session, a, N2_RAM, 12)
    await _billed(session, b, L4, 220)
    await _billed(session, b, N2_CORE, 70)
    await _billed(session, b, L4, -15, restatement=True)
    await _billed(session, c, N2_CORE, 20)
    await _allocation_run(
        session, "Compute Engine", [(a, "cpu", 31), (f, "cpu", 9)], hour=1
    )
    await _allocation_run(
        session,
        "Compute Engine",
        [
            (a, "cpu", 28),
            (a, "memory", 11),
            (b, "gpu:Nvidia L4 GPU", 200),
            (e, "cpu", 4),
        ],
        hour=2,
    )
    await _allocation_run(session, "Cloud Run", [(d, "cpu", 2)], hour=1)
    session.add_all(
        [
            _line(
                "Cloud SQL for PostgreSQL",
                3_000_000,
                service="Cloud SQL",
                cost_class=CostClass.ALWAYS_ON,
            ),
            _line("Artifact Registry Storage", 400_000, cost_class=CostClass.PLATFORM),
            _line("Network egress", 90_000, cost_class=CostClass.UNATTRIBUTED),
            _line(RUN_CPU, 50_000, service="Cloud Run"),
            _line(
                RUN_CPU, 70_000, service="Cloud Run", usage_date=DAY + timedelta(days=1)
            ),
            _line(N2_CORE, 610_000),
        ]
    )
    await session.flush()
    return {"a": a, "b": b, "c": c, "d": d, "e": e, "f": f}


async def _every_read(client, users_: list[str]) -> dict[str, object]:  # noqa: ANN001
    """Every read route the page sends for November, by path."""
    owner = as_user(OWNER)
    paths = [
        "/months",
        f"/months/{NOV}",
        f"/months/{NOV}/users",
        f"/months/{NOV}/accuracy",
        f"/months/{NOV}/cloud-run-days",
    ]
    for user in users_:
        paths.append(f"/months/{NOV}/users/{user}/features")
        for sort in ("started", "estimate", "billed", "outcome"):
            paths.append(f"/months/{NOV}/users/{user}/attempts?sort={sort}")
    found = {}
    for path in paths:
        response = await client.get(BASE + path, headers=owner)
        assert response.status_code == 200, (path, response.text)
        found[path] = response.json()
    return found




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


_NEWEST_DAY = "max(compute_bill_lines.usage_date)"
_AGGREGATE = re.compile(
    r"\b(sum|count|avg|min|max|array_agg|string_agg|jsonb?_agg|jsonb?_object_agg|"
    r"bool_and|bool_or|every)\s*\(|\bgroup\s+by\b",
    re.IGNORECASE,
)


def _assert_reads_only_the_newest_usage_day(sent: list[str]) -> None:
    """No statement reads an amount, and every statement over bill lines aggregates
    nothing but their newest usage day."""
    assert not [s for s in sent if "compute_usage_amounts" in s]
    lines = [s for s in sent if "compute_bill_lines" in s]
    assert lines
    for statement in lines:
        assert _NEWEST_DAY in statement, statement
        assert not _AGGREGATE.search(statement.replace(_NEWEST_DAY, "")), statement












_DAYS = sa.select(
    ComputeUsageDayAsk.allocation_service, ComputeUsageDayAsk.allocation_date
)










async def _cloud_run_line_dated_in_october(session) -> str:  # noqa: ANN001
    """A Cloud Run line dated in October and booked into November, with nothing else
    booked into October: its pool exists, and the month it names is returned."""
    session.add(
        _line(
            RUN_CPU,
            8_000,
            service="Cloud Run",
            usage_date=OCT_DAY,
            booked_month=NOV,
        )
    )
    await session.flush()
    return OCT


async def _allocation_booked_into_december(session) -> str:  # noqa: ANN001
    """An allocation run of a November day booked into December, with no line or
    attempt in December: the month it names is returned."""
    attempt = await _attempt(session)
    await _allocation_run(
        session, "Compute Engine", [(attempt, "cpu", 5)], hour=1, booked_month=DEC
    )
    return DEC


_ONLY_FIGURES = {
    "cloud-run-line": _cloud_run_line_dated_in_october,
    "allocation": _allocation_booked_into_december,
}






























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

    async def _drain(_factory) -> bool:  # noqa: ANN001
        """Record the pass and report the next scripted outcome."""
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
