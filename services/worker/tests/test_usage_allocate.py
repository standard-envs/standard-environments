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


async def test_an_exact_batch_job_line_bills_its_one_attempt(sessions) -> None:
    """One job, one agent attempt, one $0.42 line with its `batch-job-id`."""
    attempt = await _attempt(sessions, f"ge-{JOB}-agent", 30)
    await _bill(sessions, 42, batch_job_id=f"ge-{JOB}-agent")

    await allocate_usage(sessions, now=NOW)

    (billed,) = (await _amounts(sessions, AmountKind.BILLED))[attempt]
    assert (billed.cents, billed.account, billed.split_ratio) == (
        42,
        "user:alice",
        None,
    )


async def test_each_placement_retry_bills_its_own_line(sessions) -> None:
    """Attempts `-r1` and `-r2` each get their own line, with no split."""
    first = await _attempt(sessions, f"ge-{JOB}-agent-r1", 5)
    second = await _attempt(sessions, f"ge-{JOB}-agent-r2", 25)
    await _bill(sessions, 7, batch_job_id=f"ge-{JOB}-agent-r1")
    await _bill(sessions, 31, batch_job_id=f"ge-{JOB}-agent-r2")

    await allocate_usage(sessions, now=NOW)

    billed = await _amounts(sessions, AmountKind.BILLED)
    assert [a.cents for a in billed[first]] == [7]
    assert [a.cents for a in billed[second]] == [31]


async def test_a_label_only_line_splits_by_tracked_time(sessions) -> None:
    """KTD9: 6 and 10 minutes share $1.60 as 60 and 100 cents, ratio stored."""
    short = await _attempt(sessions, f"ge-{JOB}-agent-a", 6)
    long = await _attempt(sessions, f"ge-{JOB}-agent-b", 10)
    await _bill(sessions, 160)

    await allocate_usage(sessions, now=NOW)

    billed = await _amounts(sessions, AmountKind.BILLED)
    assert (billed[short][0].cents, billed[long][0].cents) == (60, 100)
    assert billed[short][0].split_ratio == Decimal("0.375")


async def test_a_restatement_line_is_an_adjustment(sessions) -> None:
    """KTD12: a later line for a billed key lands as an adjustment, negative allowed."""
    attempt = await _attempt(sessions, f"ge-{JOB}-agent", 30)
    await _bill(sessions, 42, batch_job_id=f"ge-{JOB}-agent", key="k")
    await _bill(sessions, -5, batch_job_id=f"ge-{JOB}-agent", key="k", restatement=True)

    await allocate_usage(sessions, now=NOW)

    assert [
        a.cents for a in (await _amounts(sessions, AmountKind.BILLED))[attempt]
    ] == [42]
    adjustments = await _amounts(sessions, AmountKind.ADJUSTMENT)
    assert [a.cents for a in adjustments[attempt]] == [-5]


async def test_a_line_waits_for_its_open_attempt_and_one_with_no_attempt_stays_unbilled(
    sessions,
) -> None:
    """Nothing is billed to an open attempt; a labelled line with no attempt is left."""
    await _attempt(sessions, f"ge-{JOB}-agent", None)
    await _bill(sessions, 42, batch_job_id=f"ge-{JOB}-agent")
    await _bill(sessions, 9, batch_job_id="ge-other-agent", labelled=False)

    await allocate_usage(sessions, now=NOW)

    assert await _amounts(sessions, AmountKind.BILLED) == {}


async def test_an_exact_line_with_no_attempt_never_falls_back_to_its_siblings(
    sessions,
) -> None:
    """PR 1049 review: a `batch-job-id` line whose attempt was never recorded (a failed
    meter write) stays unbilled rather than landing on another retry of the phase."""
    sibling = await _attempt(sessions, f"ge-{JOB}-agent", 30)
    await _bill(sessions, 42, batch_job_id=f"ge-{JOB}-agent-r1")

    await allocate_usage(sessions, now=NOW)

    assert sibling not in await _amounts(sessions, AmountKind.BILLED)


async def test_the_daily_pool_gives_each_batch_attempt_an_allocated_share(
    sessions,
) -> None:
    """Covers R8: the day's Compute Engine pool is split by size-weighted seconds."""
    small = await _attempt(sessions, "ge-a-agent", 60, vcpus=2, memory_mib=8192)
    big = await _attempt(sessions, "ge-b-agent", 60, vcpus=4, memory_mib=16384)
    await _bill(sessions, 90, batch_job_id="ge-a-agent")

    await allocate_usage(sessions, now=NOW)

    allocated = await _amounts(sessions, AmountKind.ALLOCATED)
    assert (allocated[small][0].cents, allocated[big][0].cents) == (30, 60)
    assert allocated[small][0].allocation_date == DAY


async def test_a_cloud_run_pool_splits_by_execution_time(sessions) -> None:
    """Covers AE4: $0.30 over 2-vCPU executions of 10 and 20 minutes is 10 and 20."""
    ten = await _attempt(
        sessions,
        "plugin_run:1",
        10,
        lane="cloudrun",
        phase=None,
        vcpus=2,
        memory_mib=8192,
    )
    twenty = await _attempt(
        sessions,
        "plugin_run:2",
        20,
        lane="cloudrun",
        phase=None,
        vcpus=2,
        memory_mib=8192,
    )
    await _bill(
        sessions, 30, service="Cloud Run", sku="Jobs CPU in us-east1", labelled=False
    )

    await allocate_usage(sessions, now=NOW)

    allocated = await _amounts(sessions, AmountKind.ALLOCATED)
    assert (allocated[ten][0].cents, allocated[twenty][0].cents) == (10, 20)


async def test_a_rerun_adds_no_superseding_run_when_nothing_changed(sessions) -> None:
    """Idempotent per day: the same inputs write no second allocation run; a new
    line for the day writes one superseding run whose shares sum to the new pool."""
    attempt = await _attempt(sessions, "ge-a-agent", 60)
    await _bill(sessions, 90, batch_job_id="ge-a-agent")
    await allocate_usage(sessions, now=NOW)
    await allocate_usage(sessions, now=NOW)
    assert len((await _amounts(sessions, AmountKind.ALLOCATED))[attempt]) == 1

    await _bill(sessions, 10, labelled=False)
    await allocate_usage(sessions, now=NOW)

    runs = (await _amounts(sessions, AmountKind.ALLOCATED))[attempt]
    assert [a.cents for a in runs] == [90, 100]
    assert runs[0].allocation_run_id != runs[1].allocation_run_id


async def test_a_closed_attempt_gets_its_estimate_once(sessions) -> None:
    """Priced from the bill's rows: 4 vCPU and 16 GiB for an hour."""
    attempt = await _attempt(sessions, "ge-a-agent", 60)
    async with sessions() as session, session.begin():
        for sku, unit, price in (
            ("N2 Instance Core running in Americas", "hour", "0.03161"),
            ("N2 Instance Ram running in Americas", "gibibyte hour", "0.004237"),
        ):
            session.add(
                ComputePrice(
                    sku=sku,
                    sku_id="x",
                    region="us-east1",
                    unit=unit,
                    unit_price=Decimal(price),
                    effective_from=date(2026, 7, 1),
                )
            )

    await allocate_usage(sessions, now=NOW)
    await allocate_usage(sessions, now=NOW)

    (estimate,) = (await _amounts(sessions, AmountKind.ESTIMATE))[attempt]
    assert estimate.cents == 19  # 4 x 0.03161 + 16 x 0.004237 = $0.194
    assert len(estimate.price_ids or []) == 2


def test_shares_sum_to_the_pool_with_remainders_to_the_largest() -> None:
    """Three equal weights over 100 cents: 34, 33, 33, the first taking the cent."""
    assert split_cents(100, [Decimal(1)] * 3) == [34, 33, 33]
    assert sum(split_cents(101, [Decimal(2), Decimal(3), Decimal(5)])) == 101
    assert split_cents(7, []) == []


async def test_allocation_waits_for_a_month_close_holding_the_import_lock(
    sessions, isolated_engine
) -> None:
    """PR 1053 review: a close sums the month under the import lock, so the allocator
    takes it too and never writes a split between the close's read and its row."""
    import asyncio

    import pytest

    from ge_core.metering.usage import IMPORT_LOCK

    await _attempt(sessions, f"ge-{JOB}-agent", 30)
    await _bill(sessions, 42, batch_job_id=f"ge-{JOB}-agent")
    async with isolated_engine.connect() as holder:
        await holder.execute(
            sa.select(sa.func.pg_advisory_lock(sa.func.hashtext(IMPORT_LOCK)))
        )
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(allocate_usage(sessions, now=NOW), timeout=1)
        await holder.execute(
            sa.select(sa.func.pg_advisory_unlock(sa.func.hashtext(IMPORT_LOCK)))
        )


async def test_a_days_gpu_dollars_go_to_the_attempts_that_used_that_gpu(
    sessions,
) -> None:
    """Q12 (principal, 2026-10-18): the $0.60 L4 line goes to the attempt that used the
    L4, the $0.40 of cores splits evenly, and each share names its part."""
    plain = await _attempt(sessions, "ge-p-agent", 60, machine_type="g2-standard-4")
    gpu = await _attempt(
        sessions,
        "ge-g-agent",
        60,
        machine_type="g2-standard-4",
        gpu_type="L4",
        gpu_count=1,
    )
    await _bill(
        sessions, 40, sku="G2 Instance Core running in Americas", labelled=False
    )
    await _bill(sessions, 60, sku="Nvidia L4 GPU running in Americas", labelled=False)

    await allocate_usage(sessions, now=NOW)

    allocated = await _amounts(sessions, AmountKind.ALLOCATED)
    assert {(row.part, row.cents) for row in allocated[gpu]} == {
        ("gpu:Nvidia L4 GPU", 60),
        ("cpu", 20),
    }
    assert {(row.part, row.cents) for row in allocated[plain]} == {("cpu", 20)}


async def test_a_day_whose_attempts_have_no_size_still_splits_its_pool(
    sessions,
) -> None:
    """Backfilled attempts can lack vCPUs and RAM: the pool then splits evenly, as
    before the per-part split, instead of going to nobody."""
    one = await _attempt(sessions, "ge-a-agent", 60, vcpus=None, memory_mib=None)
    two = await _attempt(sessions, "ge-b-agent", 60, vcpus=None, memory_mib=None)
    await _bill(sessions, 40, labelled=False)

    await allocate_usage(sessions, now=NOW)

    allocated = await _amounts(sessions, AmountKind.ALLOCATED)
    assert (allocated[one][0].cents, allocated[two][0].cents) == (20, 20)


async def test_an_attempt_that_used_no_billed_part_still_gets_a_zero_share(
    sessions,
) -> None:
    """A sizeless (backfilled) attempt beside a sized one gets a $0.00 allocation, so
    the page shows it as allocated rather than pending export or unmatched."""
    sized = await _attempt(sessions, "ge-a-agent", 60)
    sizeless = await _attempt(sessions, "ge-b-agent", 60, vcpus=None, memory_mib=None)
    await _bill(sessions, 40, labelled=False)

    await allocate_usage(sessions, now=NOW)

    allocated = await _amounts(sessions, AmountKind.ALLOCATED)
    assert [row.cents for row in allocated[sized]] == [40]
    assert [row.cents for row in allocated[sizeless]] == [0]


async def test_a_negative_part_nets_against_the_day_instead_of_failing(
    sessions,
) -> None:
    """A restatement that leaves the day's L4 pool at -$0.10 beside $0.40 of cores nets
    to $0.30 of cores: no negative allocated row, which the books' check refuses."""
    plain = await _attempt(sessions, "ge-p-agent", 60, machine_type="g2-standard-4")
    gpu = await _attempt(
        sessions,
        "ge-g-agent",
        60,
        machine_type="g2-standard-4",
        gpu_type="L4",
        gpu_count=1,
    )
    await _bill(
        sessions, 40, sku="G2 Instance Core running in Americas", labelled=False
    )
    await _bill(
        sessions,
        -10,
        sku="Nvidia L4 GPU running in Americas",
        labelled=False,
        restatement=True,
    )

    await allocate_usage(sessions, now=NOW)

    allocated = await _amounts(sessions, AmountKind.ALLOCATED)
    assert {(row.part, row.cents) for row in allocated[gpu]} == {("cpu", 15)}
    assert {(row.part, row.cents) for row in allocated[plain]} == {("cpu", 15)}


async def test_a_label_only_gpu_line_bills_the_attempt_that_ran_that_gpu(
    sessions,
) -> None:
    """A phase retried from a T4 onto an L4: its label-only L4 line bills the L4
    attempt only, so the L4 dollars never show under the T4 attempt."""
    t4 = await _attempt(
        sessions,
        "ge-t-agent",
        30,
        machine_type="n1-standard-4",
        gpu_type="T4",
        gpu_count=1,
    )
    l4 = await _attempt(
        sessions,
        "ge-l-agent",
        30,
        machine_type="g2-standard-4",
        gpu_type="L4",
        gpu_count=1,
    )
    await _bill(sessions, 50, sku="Nvidia L4 GPU running in Americas")

    await allocate_usage(sessions, now=NOW)

    billed = await _amounts(sessions, AmountKind.BILLED)
    assert [row.cents for row in billed[l4]] == [50]
    assert t4 not in billed


async def test_a_pass_reads_every_lines_attempts_at_once(
    sessions, isolated_engine
) -> None:
    """Lines waiting on an attempt cost one read, however many a pass walks."""
    await _attempt(sessions, "ge-one-agent", 10)
    for key in ("ge-one-agent", "ge-two-agent", "ge-three-agent"):
        await _bill(sessions, 100, batch_job_id=key)
    reads: list[str] = []

    def record(conn, cursor, statement, *_) -> None:  # noqa: ANN001, ANN002
        """Keep each read of the attempts table."""
        if (
            statement.startswith("SELECT")
            and "FROM compute_usage_attempts" in statement
        ):
            reads.append(statement)

    sa.event.listen(isolated_engine.sync_engine, "before_cursor_execute", record)
    try:
        async with sessions() as session, session.begin():
            await write_billed(session)
    finally:
        sa.event.remove(isolated_engine.sync_engine, "before_cursor_execute", record)

    assert len(reads) == 1


async def test_a_pass_writes_exact_and_split_amounts_in_one_batch(
    sessions, isolated_engine
) -> None:
    """Amounts with and without a split ratio, interleaved, cost one bulk insert."""
    await _attempt(sessions, "ge-one-agent", 10)
    await _attempt(sessions, "ge-two-agent", 30)
    for i in range(10):
        await _bill(
            sessions, 100, key=f"{i:02}", batch_job_id="ge-one-agent" if i % 2 else None
        )
    inserts: list[str] = []

    def record(conn, cursor, statement, *_) -> None:  # noqa: ANN001, ANN002
        """Keep each insert into the amounts."""
        if statement.startswith("INSERT INTO compute_usage_amounts"):
            inserts.append(statement)

    sa.event.listen(isolated_engine.sync_engine, "before_cursor_execute", record)
    try:
        async with sessions() as session, session.begin():
            assert await write_billed(session) == 15
    finally:
        sa.event.remove(isolated_engine.sync_engine, "before_cursor_execute", record)

    assert len(inserts) == 1


async def test_a_pass_never_runs_a_subquery_once_per_row(
    sessions, isolated_engine
) -> None:
    """With lists too big for `work_mem` to hash, no read of a pass plans a subquery
    that Postgres runs again for each row."""
    count = 3000
    await _attempt(sessions, "ge-0-agent", 10)
    await _bill(sessions, 100, batch_job_id="ge-0-agent", key="first")
    async with sessions() as session, session.begin():
        for sku, unit in (
            ("N2 Instance Core running in Americas", "hour"),
            ("N2 Instance Ram running in Americas", "gibibyte hour"),
        ):
            session.add(
                ComputePrice(
                    sku=sku,
                    sku_id="x",
                    region="us-east1",
                    unit=unit,
                    unit_price=Decimal("0.01"),
                    effective_from=date(2026, 7, 1),
                )
            )
        # Closed attempts 1..count with a line each, and as many lines again that no
        # attempt answers.
        await session.execute(
            sa.text(
                "WITH copies AS (INSERT INTO compute_usage_attempts"
                " SELECT (jsonb_populate_record(t, jsonb_build_object("
                " 'attempt_id', gen_random_uuid(),"
                " 'attempt_key', 'ge-' || i || '-agent'))).*"
                " FROM compute_usage_attempts t, generate_series(1, :count) i"
                " RETURNING attempt_id)"
                " INSERT INTO compute_usage_closes SELECT (jsonb_populate_record(c,"
                " jsonb_build_object('attempt_id', copies.attempt_id))).*"
                " FROM compute_usage_closes c, copies"
            ),
            {"count": count},
        )
        await session.execute(
            sa.text(
                "INSERT INTO compute_bill_lines SELECT (jsonb_populate_record(t,"
                " jsonb_build_object('line_id', gen_random_uuid(),"
                " 'line_key', 'k' || i, 'batch_job_id', 'ge-' || i || '-agent'))).*"
                " FROM compute_bill_lines t, generate_series(1, 2 * :count) i"
            ),
            {"count": count},
        )
        # The pass itself writes every estimate and billed amount the plans then meet.
        assert await write_estimates(session) == count + 1
        assert await write_billed(session) == count + 1
        for table in (ComputeUsageAttempt, ComputeBillLine, ComputeUsageAmount):
            await session.execute(sa.text(f"ANALYZE {table.__tablename__}"))
    reads: list[tuple[str, object]] = []

    def record(conn, cursor, statement, parameters, *_) -> None:  # noqa: ANN001, ANN002
        """Keep each read and its values."""
        if statement.startswith("SELECT"):
            reads.append((statement, parameters))

    plans: list[str] = []
    sa.event.listen(isolated_engine.sync_engine, "before_cursor_execute", record)
    try:
        async with sessions() as session, session.begin():
            await session.execute(sa.text("SET LOCAL work_mem = '64kB'"))
            assert await write_estimates(session) == 0
            assert await write_billed(session) == 0
            connection = await session.connection()
            for statement, parameters in list(reads):
                plan = await connection.exec_driver_sql(
                    f"EXPLAIN {statement}", parameters
                )
                plans.append("\n".join(row[0] for row in plan))
    finally:
        sa.event.remove(isolated_engine.sync_engine, "before_cursor_execute", record)

    assert plans
    # A hashed subquery prints as `(hashed SubPlan 1)`, one run per row `(SubPlan 1)`.
    assert not [plan for plan in plans if re.search(r"\(SubPlan \d+\)", plan)]
