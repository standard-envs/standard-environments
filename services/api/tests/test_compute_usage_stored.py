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


async def test_stored_reads_equal_the_books_read_live(client, session, users) -> None:
    """Every route answers the same from stored rows as it did calculating from the
    books, for every person, the platform and each sort."""
    await _november(session)
    people = ["dev-contributor", "dev-reviewer", "platform"]
    live = await _every_read(client, people)

    await drain_usage_asks(session)
    numbers = await session.scalar(
        sa.select(sa.func.count()).select_from(ComputeUsageAttemptNumbers)
    )
    lines = await session.get(ComputeUsageMonthLines, NOV)

    assert numbers == 6
    assert lines is not None and lines.latest_usage_date == DAY + timedelta(days=1)
    assert await _every_read(client, people) == live
    assert live[f"/months/{NOV}/users"][0]["gpu_billed_cents"] == 205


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


async def test_a_stored_month_reads_no_amount_and_sums_no_bill_line(
    client, session, users
) -> None:
    """2026-11-14 19:10 UTC: the page's four month reads took 85 to 113 s, each summing
    every amount of the month; stored, they read neither amounts nor booked lines."""
    await _november(session)
    await drain_usage_asks(session)
    with _statements(session) as sent:
        for path in ("", "/users", "/accuracy", "/cloud-run-days"):
            response = await client.get(
                f"{BASE}/months/{NOV}{path}", headers=as_user(OWNER)
            )
            assert response.status_code == 200

    _assert_reads_only_the_newest_usage_day(sent)


async def test_a_month_read_while_its_ask_waits_still_reads_the_stored_row(
    client, session, users
) -> None:
    """A billing insert asks for its month again; until the worker answers, the month's
    reads stay on the stored row and sum no amount or bill line."""
    await _november(session)
    await drain_usage_asks(session)
    session.add(_line(N2_CORE, 1_000))
    await session.flush()
    assert await session.scalar(
        sa.select(sa.func.count()).where(ComputeUsageMonthAsk.month == NOV)
    )

    with _statements(session) as sent:
        for path in ("", "/users", "/accuracy", "/cloud-run-days"):
            response = await client.get(
                f"{BASE}/months/{NOV}{path}", headers=as_user(OWNER)
            )
            assert response.status_code == 200

    _assert_reads_only_the_newest_usage_day(sent)


async def test_the_month_and_its_list_read_the_newest_usage_day_from_one_place(
    client, session, users
) -> None:
    """The list and the month route give the stored row's one newest usage day, also for
    a row written when its JSON still carried that day and the month."""
    await _november(session)
    await drain_usage_asks(session)
    moved = DAY + timedelta(days=5)
    await session.execute(
        sa.update(ComputeUsageMonthLines).values(latest_usage_date=moved)
    )
    await session.flush()

    async def newest() -> tuple[str, str]:
        """The newest usage day the list and the month route give for November."""
        owner = as_user(OWNER)
        listed = (await client.get(f"{BASE}/months", headers=owner)).json()["months"]
        month = (await client.get(f"{BASE}/months/{NOV}", headers=owner)).json()
        return (
            next(m["latest_usage_date"] for m in listed if m["month"] == NOV),
            month["lines"]["latest_usage_date"],
        )

    assert await newest() == (moved.isoformat(), moved.isoformat())
    old_shape = sa.func.jsonb_build_object(
        "month", "2026-10", "latest_usage_date", "2026-11-01"
    )
    await session.execute(
        sa.update(ComputeUsageMonthLines).values(
            lines=ComputeUsageMonthLines.lines.op("||")(old_shape)
        )
    )
    await session.flush()
    assert await newest() == (moved.isoformat(), moved.isoformat())
    month = await client.get(f"{BASE}/months/{NOV}", headers=as_user(OWNER))
    assert month.json()["lines"]["month"] == NOV


async def test_a_stored_row_of_an_older_version_is_recalculated_not_served(
    client, session, users
) -> None:
    """Rows an older calculation wrote, holding wrong values, never reach a read: every
    route answers what the books give."""
    await _november(session)
    people = ["dev-contributor", "dev-reviewer", "platform"]
    live = await _every_read(client, people)
    await drain_usage_asks(session)
    wrong = 999_999
    await session.execute(
        sa.update(ComputeUsageAttemptNumbers).values(
            version=NUMBERS_VERSION - 1,
            estimate_cents=wrong,
            billed_cents=wrong,
            allocated_cents=wrong,
            parts={},
        )
    )
    await session.execute(
        sa.update(ComputeUsageMonthLines).values(
            version=LINES_VERSION - 1,
            latest_usage_date=date(2026, 11, 1),
            lines=sa.func.jsonb_set(
                ComputeUsageMonthLines.lines,
                sa.cast(["latest_usage_date"], ARRAY(sa.Text)),
                sa.func.to_jsonb(sa.cast("2026-11-01", sa.Text)),
            ),
        )
    )
    await session.flush()

    assert await _every_read(client, people) == live


async def test_a_new_allocation_run_restores_numbers_its_attempts_lost(
    session,
) -> None:
    """A run that supersedes the day's split asks for its day; the pass rewrites earlier
    runs' attempts too, so one dropped from the new run loses its share."""
    kept = await _attempt(session)
    dropped = await _attempt(session, started=T0 + timedelta(minutes=5))
    await _allocation_run(
        session, "Compute Engine", [(kept, "cpu", 6), (dropped, "cpu", 4)], hour=1
    )
    await drain_usage_asks(session)

    await _allocation_run(session, "Compute Engine", [(kept, "cpu", 10)], hour=2)
    asked = set(await session.scalars(sa.select(ComputeUsageNumberAsk.attempt_id)))
    days = (await session.execute(_DAYS)).all()
    await drain_usage_asks(session)

    assert asked == {kept.attempt_id}
    assert days == [("Compute Engine", DAY)]
    rows = {
        row.attempt_id: row.allocated_cents
        for row in await session.scalars(
            sa.select(ComputeUsageAttemptNumbers).execution_options(
                populate_existing=True
            )
        )
    }
    assert rows == {kept.attempt_id: 10, dropped.attempt_id: None}


_DAYS = sa.select(
    ComputeUsageDayAsk.allocation_service, ComputeUsageDayAsk.allocation_date
)


async def test_a_run_inserted_row_by_row_asks_only_for_its_own_rows(session) -> None:
    """`allocate_day` inserts a row per statement; on a day whose earlier runs shared
    with 30 attempts, a 2-row run asks 2 numbers and 2 days, not the day's history."""
    earlier = [
        await _attempt(session, started=T0 + timedelta(minutes=i)) for i in range(30)
    ]
    for hour in (1, 2, 3):
        await _allocation_run(
            session, "Compute Engine", [(a, "cpu", 1) for a in earlier], hour=hour
        )
    await drain_usage_asks(session)

    for attempt in earlier[:2]:
        await _allocation_run(session, "Compute Engine", [(attempt, "cpu", 15)], hour=4)

    numbers = await session.scalar(
        sa.select(sa.func.count()).select_from(ComputeUsageNumberAsk)
    )
    assert numbers == 2
    assert (await session.execute(_DAYS)).all() == [("Compute Engine", DAY)] * 2


async def test_a_month_closed_between_two_runs_of_one_day_keeps_live_lines(
    session,
) -> None:
    """A day's later run books into the next month once its own month closed; both
    months' stored lines and the attempt's numbers still equal the books read live."""
    oct_day = date(2026, 10, 31)
    attempt = await _attempt(session, started=datetime(2026, 10, 31, 17, tzinfo=UTC))
    session.add(_line(N2_CORE, 500_000, usage_date=oct_day, booked_month="2026-10"))
    await _allocation_run(
        session,
        "Compute Engine",
        [(attempt, "cpu", 40)],
        hour=1,
        day=oct_day,
        booked_month="2026-10",
    )
    await drain_usage_asks(session)

    await _allocation_run(
        session, "Compute Engine", [(attempt, "cpu", 45)], hour=2, day=oct_day
    )
    await drain_usage_asks(session)

    for month in ("2026-10", NOV):
        assert await stored_month_lines(session, month) == (
            await month_lines(session, month),
            await cloud_run_pools(session, month),
        )
    row = await session.get(
        ComputeUsageAttemptNumbers, attempt.attempt_id, populate_existing=True
    )
    live = await attempt_numbers(session, [attempt.attempt_id])
    assert row is not None and row.allocated_cents == 45
    expected = stored._row(attempt.attempt_id, live[attempt.attempt_id])
    assert {name: getattr(row, name) for name in expected} == expected


async def test_months_lists_a_month_stored_between_its_reads(
    session, monkeypatch
) -> None:
    """A month written by the worker while the list is being read stays listed: the
    worker's pass commits between any two of the list's statements."""
    sept_day = date(2026, 9, 15)
    session.add(_line(N2_CORE, 20_000, usage_date=sept_day, booked_month="2026-09"))
    await session.flush()
    execute = session.execute
    passed: list[bool] = []

    async def pass_after_first(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        """Run the statement, then the worker's pass once, as if it committed then."""
        result = await execute(*args, **kwargs)
        if not passed:
            passed.append(True)
            await drain_usage_asks(session)
        return result

    monkeypatch.setattr(session, "execute", pass_after_first)
    listed = await months(session)

    assert passed
    assert ("2026-09", False, sept_day) in listed


async def test_months_lists_a_month_whose_first_booked_line_waits_for_its_pass(
    session,
) -> None:
    """A month stored with only allocations is listed with no newest usage day; its
    first booked line gives it one from the books while that line's ask waits."""
    attempt = await _attempt(session)
    await _allocation_run(
        session, "Compute Engine", [(attempt, "cpu", 5)], hour=1, booked_month=DEC
    )
    await drain_usage_asks(session)
    row = await session.get(ComputeUsageMonthLines, DEC)
    assert row is not None and row.latest_usage_date is None
    assert (DEC, False, None) in await months(session)

    session.add(_line(N2_CORE, 1_000, booked_month=DEC))
    await session.flush()

    assert (DEC, False, DAY) in await months(session)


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


@pytest.mark.parametrize("state", ["asked", "stored", "stale"])
@pytest.mark.parametrize("kind", _ONLY_FIGURES)
async def test_months_lists_a_month_holding_only_figures_its_page_sums(
    session, kind, state
) -> None:
    """A month holding only a Cloud Run line dated in it or an allocated amount booked
    into it is listed with no newest usage day, its row asked, stored or stale."""
    month = await _ONLY_FIGURES[kind](session)
    if state != "asked":
        await drain_usage_asks(session)
    if state == "stale":
        await session.execute(sa.update(ComputeUsageMonthLines).values(version=0))
        await session.flush()

    assert (month, False, None) in await months(session)


@pytest.mark.parametrize("drained", [False, True], ids=["asked", "stored"])
async def test_months_leaves_out_a_month_whose_page_would_show_nothing(
    session, drained
) -> None:
    """A Compute Engine line dated in October but booked into November adds nothing to
    October's page, which sums booked lines and Cloud Run pools, so it stays out."""
    session.add(_line(N2_CORE, 8_000, usage_date=OCT_DAY, booked_month=NOV))
    await session.flush()
    if drained:
        await drain_usage_asks(session)

    listed = [month for month, *_ in await months(session)]

    assert NOV in listed
    assert OCT not in listed


async def test_a_month_listed_for_its_cloud_run_pool_opens_to_that_pool(
    client, session, users
) -> None:
    """The list names October with no newest usage day, and its Cloud Run days route
    answers the pool that listed it."""
    await _cloud_run_line_dated_in_october(session)
    await drain_usage_asks(session)
    owner = as_user(OWNER)

    listed = (await client.get(f"{BASE}/months", headers=owner)).json()["months"]
    days = (
        await client.get(f"{BASE}/months/{OCT}/cloud-run-days", headers=owner)
    ).json()

    october = next(month for month in listed if month["month"] == OCT)
    assert october["latest_usage_date"] is None and not october["closed"]
    assert [(day["day"], day["pool_micros"]) for day in days] == [
        (OCT_DAY.isoformat(), 8_000)
    ]


async def test_the_worker_asks_again_for_a_month_row_of_an_older_version(
    session,
) -> None:
    """Worker start asks for a month whose stored row an older calculation wrote, and
    the pass rewrites it at the current version."""
    await _november(session)
    await drain_usage_asks(session)
    await session.execute(
        sa.update(ComputeUsageMonthLines).values(version=LINES_VERSION - 1)
    )
    await session.flush()

    await stored.ask_for_stale_rows(worker_sessions(session))

    assert NOV in set(await session.scalars(sa.select(ComputeUsageMonthAsk.month)))
    await drain_usage_asks(session)
    row = await session.get(ComputeUsageMonthLines, NOV)
    assert row is not None and row.version == LINES_VERSION


async def test_the_worker_asks_for_a_month_only_allocations_are_booked_into(
    session,
) -> None:
    """Worker start asks for a month holding only allocated amounts when no ask or row
    names it, as for a month of lines or attempts, and the list then shows it."""
    month = await _allocation_booked_into_december(session)
    await session.execute(sa.delete(ComputeUsageMonthAsk))
    await session.flush()

    await stored.ask_for_stale_rows(worker_sessions(session))

    assert month in set(await session.scalars(sa.select(ComputeUsageMonthAsk.month)))
    await drain_usage_asks(session)
    assert (month, False, None) in await months(session)


async def test_months_lists_a_stale_month_from_the_books(session) -> None:
    """A month row of an older calculation is read like a missing one: the list shows
    the books' newest usage day, not the stale row's."""
    session.add(_line(N2_CORE, 20_000))
    await drain_usage_asks(session)
    await session.execute(sa.update(ComputeUsageMonthLines).values(version=0))
    later = DAY + timedelta(days=3)
    session.add(_line(N2_CORE, 5_000, usage_date=later))
    await session.flush()

    assert (NOV, False, later) in await months(session)


async def test_an_attempt_closed_between_reads_shows_one_close(
    client, session, users, monkeypatch
) -> None:
    """A close committed after the page's views were read stays out of the page: the
    row's outcome, numbers and close fields come from one snapshot."""
    attempt = await _attempt(session, minutes=None)
    await drain_usage_asks(session)
    rows = compute_usage_router.attempt_rows

    async def close_then_read(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        """Commit the attempt's close, as the worker would, then read the rows."""
        session.add(
            ComputeUsageClose(
                attempt_id=attempt.attempt_id,
                running_at=T0 + timedelta(minutes=1),
                ended_at=T0 + timedelta(minutes=20),
                outcome=AttemptOutcome.COMPLETED,
                payer=Payer.USER,
                payer_rule_version=PAYER_RULE_VERSION,
            )
        )
        await session.flush()
        return await rows(*args, **kwargs)

    monkeypatch.setattr(compute_usage_router, "attempt_rows", close_then_read)
    response = await client.get(
        f"{BASE}/months/{NOV}/users/dev-contributor/attempts", headers=as_user(OWNER)
    )

    assert response.status_code == 200, response.text
    [row] = response.json()["attempts"]
    assert (row["outcome"], row["ended_at"], row["payer"]) == ("running", None, None)


async def test_a_stored_month_keeps_always_on_services_ranked_by_cost(
    client, session, users
) -> None:
    """The month lists always-on services by cost, highest first, once stored too:
    JSONB would put the shorter name first."""
    session.add_all(
        [
            _line(
                "Cloud SQL for PostgreSQL",
                1_000_000,
                service="Cloud SQL",
                cost_class=CostClass.ALWAYS_ON,
            ),
            _line("Compute Engine disk", 3_000_000, cost_class=CostClass.ALWAYS_ON),
        ]
    )
    await _attempt(session)
    await drain_usage_asks(session)

    response = await client.get(f"{BASE}/months/{NOV}", headers=as_user(OWNER))

    assert response.status_code == 200
    services = response.json()["lines"]["always_on_by_service"]
    assert list(services) == ["Compute Engine", "Cloud SQL"]


async def test_worker_start_does_not_ask_again_for_what_is_queued(session) -> None:
    """A second start before any pass adds no ask: one per attempt, one per month."""
    attempt = await _attempt(session)
    await session.execute(sa.delete(ComputeUsageNumberAsk))
    await session.execute(sa.delete(ComputeUsageMonthAsk))
    await session.flush()

    for _ in range(2):
        await stored.ask_for_stale_rows(worker_sessions(session))

    asked = list(await session.scalars(sa.select(ComputeUsageNumberAsk.attempt_id)))
    months = list(await session.scalars(sa.select(ComputeUsageMonthAsk.month)))
    assert asked == [attempt.attempt_id]
    assert months == [NOV]


async def test_each_books_insert_asks_for_what_it_changes(session) -> None:
    """Each insert asks for what it changes: an attempt its numbers and month (once the
    month is stored, not again), an estimate its attempt, a bill line two months."""
    attempt = await _attempt(session, minutes=None)
    assert set(await session.scalars(sa.select(ComputeUsageNumberAsk.attempt_id))) == {
        attempt.attempt_id
    }
    assert set(await session.scalars(sa.select(ComputeUsageMonthAsk.month))) == {NOV}
    await drain_usage_asks(session)

    await _attempt(session, minutes=None)
    await _estimate(session, attempt, 7)
    session.add(_line(N2_CORE, 1, usage_date=date(2026, 10, 31), booked_month=NOV))
    await session.flush()

    months = set(await session.scalars(sa.select(ComputeUsageMonthAsk.month)))
    assert months == {NOV, "2026-10"}
    assert attempt.attempt_id in set(
        await session.scalars(sa.select(ComputeUsageNumberAsk.attempt_id))
    )


async def test_the_worker_asks_for_rows_it_has_not_stored(session) -> None:
    """Worker start asks for an attempt or month whose row is missing or written by
    an older calculation."""
    attempt = await _attempt(session)
    await drain_usage_asks(session)
    await session.execute(sa.update(ComputeUsageAttemptNumbers).values(version=0))
    await session.flush()

    await stored.ask_for_stale_rows(worker_sessions(session))

    asked = set(await session.scalars(sa.select(ComputeUsageNumberAsk.attempt_id)))
    assert asked == {attempt.attempt_id}
    assert not set(await session.scalars(sa.select(ComputeUsageMonthAsk.month)))


async def test_a_drain_through_worker_sessions_stores_and_clears(session) -> None:
    """The consumer's pass writes every asked row and leaves no ask."""
    attempt = await _attempt(session)
    await _estimate(session, attempt, 13)

    assert await stored.drain_asks(worker_sessions(session)) is False

    row = await session.get(ComputeUsageAttemptNumbers, attempt.attempt_id)
    assert row is not None and row.estimate_cents == 13
    left = await session.scalar(
        sa.select(sa.func.count()).select_from(ComputeUsageNumberAsk)
    )
    assert left == 0
    assert await session.get(ComputeUsageMonthLines, NOV) is not None


async def test_a_failing_pass_keeps_its_asks_and_stores_every_other_month(
    session, monkeypatch
) -> None:
    """A failed numbers pass and one failed month leave their asks queued for the
    retry, while every other month is still stored."""
    attempt = await _attempt(session)
    await _estimate(session, attempt, 13)
    session.add(
        _line(N2_CORE, 1_000, usage_date=date(2026, 10, 30), booked_month="2026-10")
    )
    await session.flush()
    real_store_month = stored.store_month

    async def failing_numbers(_session) -> bool:  # noqa: ANN001
        """The numbers pass fails."""
        raise RuntimeError("numbers pass failed")

    async def failing_october(month_session, month: str) -> bool:  # noqa: ANN001
        """October's pass fails; every other month is stored as usual."""
        if month == "2026-10":
            raise RuntimeError("October pass failed")
        return await real_store_month(month_session, month)

    monkeypatch.setattr(stored, "store_numbers", failing_numbers)
    monkeypatch.setattr(stored, "store_month", failing_october)

    assert await stored.drain_asks(worker_sessions(session)) is True

    assert await session.get(ComputeUsageMonthLines, NOV) is not None
    assert await session.get(ComputeUsageMonthLines, "2026-10") is None
    assert await session.scalar(
        sa.select(sa.func.count()).where(ComputeUsageMonthAsk.month == "2026-10")
    )
    assert not await session.scalar(
        sa.select(sa.func.count()).where(ComputeUsageMonthAsk.month == NOV)
    )
    assert set(await session.scalars(sa.select(ComputeUsageNumberAsk.attempt_id))) == {
        attempt.attempt_id
    }
    assert await session.get(ComputeUsageAttemptNumbers, attempt.attempt_id) is None


@pytest.mark.parametrize("held", ["numbers", "month"])
async def test_a_pass_skipped_for_a_held_lock_is_left_for_the_retry(
    session, engine, held
) -> None:
    """A pass that finds another worker holding its lock keeps its asks and reports a
    retry: the holder can exit before its commit, and nothing then sends a notice."""
    attempt = await _attempt(session)
    await _estimate(session, attempt, 13)
    key = stored._NUMBERS_LOCK if held == "numbers" else NOV
    asked = {
        "numbers": sa.select(sa.func.count()).select_from(ComputeUsageNumberAsk),
        "month": sa.select(sa.func.count()).select_from(ComputeUsageMonthAsk),
    }
    async with AsyncSession(engine) as holder:
        assert await stored._locked(holder, key)

        assert await stored.drain_asks(worker_sessions(session)) is True

        assert await session.scalar(asked[held])
        await holder.rollback()

    assert await stored.drain_asks(worker_sessions(session)) is False
    assert not await session.scalar(asked["numbers"])
    assert not await session.scalar(asked["month"])
    row = await session.get(ComputeUsageAttemptNumbers, attempt.attempt_id)
    assert row is not None and row.estimate_cents == 13
    assert await session.get(ComputeUsageMonthLines, NOV) is not None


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


async def test_a_holder_that_exits_leaves_asks_the_skipping_worker_retries_itself(
    session, engine, monkeypatch, wakes
) -> None:
    """The lock holder exits before its commit and sends no notice: the worker that
    skipped its rewrite waits a timed retry, not a notice, and its next pass clears."""
    attempt = await _attempt(session)
    await _estimate(session, attempt, 13)
    stop = asyncio.Event()
    waited: list[float | None] = []
    async with AsyncSession(engine) as holder:
        assert await stored._locked(holder, stored._NUMBERS_LOCK)

        async def _wait(_changed, _stop, delay) -> None:  # noqa: ANN001
            """Record the wait; the holder exits in the first, the second ends it."""
            waited.append(delay)
            if len(waited) == 1:
                await holder.rollback()
            else:
                stop.set()

        monkeypatch.setattr(stored, "wait_for_change", _wait)
        await asyncio.wait_for(
            stored.compute_usage_stored(worker_sessions(session), stop), 5
        )

    assert waited == [stored.FIRST_BACKOFF_SECONDS, None]
    row = await session.get(ComputeUsageAttemptNumbers, attempt.attempt_id)
    assert row is not None and row.estimate_cents == 13
    assert not await session.scalar(
        sa.select(sa.func.count()).select_from(ComputeUsageNumberAsk)
    )


async def test_an_ask_of_each_kind_sends_the_notice_that_ends_a_failure_wait(
    isolated_engine, monkeypatch
) -> None:
    """No reconcile row remains, so each ask table's insert trigger is the only prompt
    wake: a committed ask of each kind ends a long failure wait through the database."""
    wakes = WorkerWakes()
    wakes.resync()
    monkeypatch.setattr(stored, "worker_wakes", wakes)
    monkeypatch.setattr(stored, "ask_for_stale_rows", AsyncMock())
    monkeypatch.setattr(stored, "FIRST_BACKOFF_SECONDS", 60.0)
    passes: asyncio.Queue[None] = asyncio.Queue()

    async def _failing(_factory) -> bool:  # noqa: ANN001
        """Count the pass and fail it, so the consumer waits out a long backoff."""
        passes.put_nowait(None)
        return True

    monkeypatch.setattr(stored, "drain_asks", _failing)
    asks = (
        "INSERT INTO compute_usage_number_asks (attempt_id) VALUES (gen_random_uuid())",
        "INSERT INTO compute_usage_day_asks (allocation_service, allocation_date) "
        "VALUES ('Compute Engine', '2026-11-10')",
        "INSERT INTO compute_usage_month_asks (month) VALUES ('2026-11')",
    )
    stop = asyncio.Event()
    async with isolated_engine.connect() as listening:
        raw = (await listening.get_raw_connection()).driver_connection
        await raw.add_listener(LIVE_CHANNEL, wakes.receive)
        running = asyncio.create_task(stored.compute_usage_stored(object(), stop))
        try:
            await asyncio.wait_for(passes.get(), 5)
            for ask in asks:
                async with isolated_engine.begin() as writer:
                    await writer.execute(sa.text(ask))
                await asyncio.wait_for(passes.get(), 5)
        finally:
            stop.set()
            await asyncio.wait_for(running, 5)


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
