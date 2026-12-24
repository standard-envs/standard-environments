"""Unit tests for what the launch and close recorders store, with and without policy."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import (
    ComputePrice,
    ComputeUsageAttempt,
    JobSubmission,
)
from ge_api.services.compute_accounting import (
    PayerDecision,
    compute_accounting_scope,
)
from ge_api.services.pass_timing import timed_row
from ge_core.metering.payer import AttemptOutcome, Payer
from ge_core.metering.usage import PriceSource, UsageSource
from ge_core.ports.runner import RunStatus
from ge_worker.metering import (
    Launch,
    close_job_attempts,
    close_terminal_attempts,
    record_close,
    record_launch,
)
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings

PG = postgresql.dialect()
AUG = date(2026, 8, 1)
LAUNCH_AT = datetime(2026, 10, 15, 18, 0, tzinfo=UTC)


def _price_orm(
    sku: str,
    unit: str,
    price: str,
    region: str | None = "us-east1",
    source: PriceSource = PriceSource.BILL_EXPORT,
    *,
    effective_from: date = AUG,
) -> ComputePrice:
    """One `ComputePrice` ORM row for a mock session."""
    return ComputePrice(
        price_id=uuid4(),
        source=source,
        sku=sku,
        sku_id="SKU-ID",
        region=region,
        unit=unit,
        unit_price=Decimal(price),
        effective_from=effective_from,
        recorded_at=datetime(
            effective_from.year, effective_from.month, effective_from.day, tzinfo=UTC
        ),
    )


#: Exact prices for hand-computed assertions: diskless n2-standard-4 = 560 µ$/s,
#: and with a $36/h L4 GPU = 10,560 µ$/s (10,000 µ$/s GPU + 560 µ$/s host).
BASE_PRICES = [
    _price_orm("N2 Instance Core running in Americas", "hour", "0.36"),
    _price_orm("N2 Instance Ram running in Americas", "gibibyte hour", "0.036"),
    _price_orm("Balanced PD Capacity", "gibibyte month", "7.30"),
    _price_orm("Nvidia L4 GPU running in Americas", "hour", "36"),
    _price_orm("Jobs CPU in us-east1", "second", "0.000018"),
    _price_orm("Jobs Memory in us-east1", "gibibyte second", "0.000002"),
]


class _ScalarsResult:
    """Minimal stand-in for `sqlalchemy.ScalarResult`."""

    def __init__(self, items: list[Any]) -> None:
        """Store *items* to yield or return from `.all()`."""
        self._items = items

    def __iter__(self):  # noqa: ANN204
        """Iterate over *items*."""
        return iter(self._items)

    def all(self) -> list[Any]:
        """Return all items as a list."""
        return list(self._items)


class _ExecuteResult:
    """Minimal stand-in for `sqlalchemy.Result` supporting `.tuples()`."""

    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        """Store *rows* returned by a tuple select."""
        self._rows = rows

    def tuples(self) -> list[tuple[Any, ...]]:
        """Return stored row tuples."""
        return list(self._rows)


@dataclass
class _FakeSession:
    """In-memory mock `AsyncSession` capturing Postgres-compiled SQL and inserts."""

    prices: list[ComputePrice] = field(default_factory=list)
    closed_months: list[str] = field(default_factory=list)
    attempts: dict[str, ComputeUsageAttempt] = field(default_factory=dict)
    jobs: list[JobSubmission] = field(default_factory=list)
    open_attempts_by_job: dict[str, list[ComputeUsageAttempt]] = field(
        default_factory=dict
    )
    closed_ids: set[UUID] = field(default_factory=set)
    inserts: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)
    bulk_inserts: list[tuple[str, str, list[dict[str, Any]]]] = field(
        default_factory=list
    )
    selects: list[str] = field(default_factory=list)
    select_params: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    commit: AsyncMock = field(default_factory=AsyncMock)

    @asynccontextmanager
    async def begin_nested(self):  # noqa: ANN201
        """No-op savepoint context manager matching `AsyncSession.begin_nested`."""
        yield

    def _compile(self, stmt: Any) -> tuple[str, dict[str, Any]]:
        """Compile *stmt* under the PostgreSQL dialect and return `(sql, params)`."""
        compiled = stmt.compile(dialect=PG)
        return str(compiled), dict(compiled.params)

    async def execute(
        self,
        stmt: Any,
        params: Any = None,
        execution_options: Any = None,
    ) -> Any:
        """Capture inserts, and answer every select with no rows."""
        del execution_options
        sql, bound = self._compile(stmt)
        if sql.startswith("INSERT INTO "):
            table = sql.split()[2]
            if isinstance(params, list):
                self.bulk_inserts.append((table, sql, list(params)))
            else:
                self.inserts.append((table, sql, bound))
            return _ExecuteResult([])
        self.selects.append(sql)
        self.select_params.append((sql, bound))
        return _ExecuteResult([])

    async def scalar(self, stmt: Any) -> Any:
        """Serve single-row selects and `INSERT ... RETURNING` for closes."""
        sql, bound = self._compile(stmt)
        if sql.startswith("INSERT INTO compute_usage_closes"):
            self.inserts.append(("compute_usage_closes", sql, bound))
            attempt_id = bound["attempt_id"]
            if attempt_id in self.closed_ids:
                return None
            self.closed_ids.add(attempt_id)
            return attempt_id
        self.selects.append(sql)
        self.select_params.append((sql, bound))
        if "FROM compute_usage_attempts" in sql:
            key = bound.get("attempt_key_1")
            return self.attempts.get(str(key))
        return None

    async def scalars(
        self,
        stmt: Any,
        params: Any = None,
        execution_options: Any = None,
    ) -> _ScalarsResult:
        """Serve multi-row selects and bulk `INSERT ... RETURNING`."""
        del execution_options
        sql, bound = self._compile(stmt)
        if sql.startswith("INSERT INTO "):
            table = sql.split()[2]
            rows = list(params) if isinstance(params, list) else [bound]
            self.bulk_inserts.append((table, sql, rows))
            return _ScalarsResult([uuid4() for _ in rows])
        self.selects.append(sql)
        self.select_params.append((sql, bound))
        if "FROM compute_prices" in sql:
            return _ScalarsResult(self.prices)
        if "FROM compute_month_closes" in sql:
            return _ScalarsResult(self.closed_months)
        if "FROM job_submissions" in sql:
            return _ScalarsResult(self.jobs)
        if "FROM compute_usage_attempts" in sql:
            subject_id = str(bound.get("subject_id_1", ""))
            return _ScalarsResult(self.open_attempts_by_job.get(subject_id, []))
        return _ScalarsResult([])


def _batch_launch(**overrides: Any) -> Launch:
    """An n2-standard-4 STANDARD launch in us-east1 with no boot disk by default."""
    data: dict[str, Any] = {
        "attempt_key": "ge-job-agent",
        "user_id": "alice",
        "feature": "harbor_run",
        "lane": "gcpbatch",
        "subject_kind": "job",
        "subject_id": str(uuid4()),
        "machine_type": "n2-standard-4",
        "region": "projects/p/locations/us-east1",
        "provisioning_model": "STANDARD",
        "boot_disk_gib": None,
        "started_at": LAUNCH_AT,
    } | overrides
    return Launch(**data)


def _attempt_orm(
    *,
    attempt_key: str = "ge-job-agent",
    subject_id: str | None = None,
    lane: str = "gcpbatch",
    cost_rate: Decimal | None = None,
    charge_rate: Decimal | None = None,
    user_id: str | None = "alice",
    gpu_type: str | None = None,
    gpu_count: int = 0,
) -> ComputeUsageAttempt:
    """One recorded attempt ORM row ready for `record_close`."""
    return ComputeUsageAttempt(
        attempt_id=uuid4(),
        attempt_key=attempt_key,
        source=UsageSource.LIVE,
        user_id=user_id,
        feature="harbor_run",
        lane=lane,
        subject_kind="job" if lane != "cloudrun" else "analysis",
        subject_id=subject_id or str(uuid4()),
        machine_type="n2-standard-4" if lane != "cloudrun" else None,
        vcpus=Decimal(4) if lane != "cloudrun" else Decimal(2),
        memory_mib=16384 if lane != "cloudrun" else 8192,
        boot_disk_gib=None,
        gpu_type=gpu_type,
        gpu_count=gpu_count,
        region="us-east1",
        provisioning_model="STANDARD",
        cost_micros_per_second=cost_rate,
        charge_micros_per_second=charge_rate,
        started_at=LAUNCH_AT,
    )


def _estimate_rows(session: _FakeSession) -> list[tuple[str, list[dict[str, Any]]]]:
    """Every bulk insert targeting `compute_usage_amounts` on *session*."""
    return [
        (sql, rows)
        for table, sql, rows in session.bulk_inserts
        if table == "compute_usage_amounts"
    ]


async def test_record_launch_skips_an_existing_key() -> None:
    """A repeated launch asks for no rates and writes nothing."""
    existing = _attempt_orm(cost_rate=Decimal("560"))
    session = _FakeSession(attempts={existing.attempt_key: existing})
    policy = Mock(launch_rates=AsyncMock(return_value=(None, None)))
    with compute_accounting_scope(policy):
        await record_launch(session, _batch_launch())  # type: ignore[arg-type]
    assert session.inserts == []
    policy.launch_rates.assert_not_awaited()


async def test_an_unbound_recorder_stores_the_facts_and_no_money() -> None:
    """With no policy a launch keeps NULL rates and a close writes no amount."""
    launched = _FakeSession(prices=BASE_PRICES)
    await record_launch(launched, _batch_launch())  # type: ignore[arg-type]
    ((table, sql, params),) = launched.inserts
    assert table == "compute_usage_attempts"
    assert "ON CONFLICT (attempt_key) DO NOTHING" in sql
    assert (params["machine_type"], params["started_at"]) == (
        "n2-standard-4",
        LAUNCH_AT,
    )
    assert params["cost_micros_per_second"] is None
    assert params["charge_micros_per_second"] is None
    assert not any("compute_prices" in s for s in launched.selects)

    attempt = _attempt_orm(cost_rate=Decimal("10000"), charge_rate=Decimal("12500"))
    closed = _FakeSession(attempts={attempt.attempt_key: attempt})
    assert await record_close(
        closed,  # type: ignore[arg-type]
        attempt.attempt_key,
        running_at=LAUNCH_AT,
        ended_at=LAUNCH_AT + timedelta(seconds=120),
        outcome=AttemptOutcome.COMPLETED,
    )
    ((table, _, params),) = closed.inserts
    assert table == "compute_usage_closes"
    assert params["payer"] is Payer.USER
    assert closed.bulk_inserts == []


async def test_close_sweep_queries_closed_months_once() -> None:
    """A sweep and a job close each read closed months once, for every attempt."""
    policy = Mock(
        payer_for=Mock(return_value=PayerDecision(Payer.USER, "test-version")),
        record_close_accounting=AsyncMock(),
    )

    def months_given() -> list[Any]:
        """The closed months each recorded close was handed, then start over."""
        calls = policy.record_close_accounting.await_args_list
        months = [call.kwargs["closed_months"] for call in calls]
        policy.record_close_accounting.reset_mock()
        return months

    end = LAUNCH_AT + timedelta(seconds=120)
    job_a = JobSubmission(
        job_id=uuid4(), status=RunStatus.SUCCEEDED, finished_at=end, failure_reason=None
    )
    job_b = JobSubmission(
        job_id=uuid4(), status=RunStatus.SUCCEEDED, finished_at=end, failure_reason=None
    )
    attempts = [
        _attempt_orm(
            attempt_key=f"ge-{label}",
            subject_id=str(job.job_id),
            cost_rate=Decimal("10000"),
        )
        for job, label in ((job_a, "a1"), (job_a, "a2"), (job_b, "b1"), (job_b, "b2"))
    ]

    async def no_report(_job: JobSubmission | None = None) -> None:
        """Return no provider report so launch-to-terminal timing applies."""
        return None

    sweep_session = _FakeSession(
        jobs=[job_a, job_b],
        attempts={a.attempt_key: a for a in attempts},
        open_attempts_by_job={
            str(job_a.job_id): attempts[:2],
            str(job_b.job_id): attempts[2:],
        },
        closed_months=["2026-10"],
    )
    with compute_accounting_scope(policy):
        assert await close_terminal_attempts(
            sweep_session,  # type: ignore[arg-type]
            no_report,
            end,
        ) == (2, 4)
    assert sum("compute_month_closes" in s for s in sweep_session.selects) == 1
    assert months_given() == [frozenset({"2026-10"})] * 4

    job_session = _FakeSession(
        attempts={a.attempt_key: a for a in attempts[:2]},
        open_attempts_by_job={str(job_a.job_id): attempts[:2]},
        closed_months=["2026-10"],
    )
    with compute_accounting_scope(policy):
        await close_job_attempts(
            job_session,  # type: ignore[arg-type]
            job_a,
            RunStatus.SUCCEEDED,
            no_report,
            end,
        )
    assert sum("compute_month_closes" in s for s in job_session.selects) == 1
    assert months_given() == [frozenset({"2026-10"})] * 2


async def test_usage_close_retries_a_failed_job_without_losing_its_mark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed final close retains its mark, and the next successful pass clears it."""
    end = LAUNCH_AT + timedelta(seconds=120)
    job = JobSubmission(
        job_id=uuid4(),
        status=RunStatus.SUCCEEDED,
        finished_at=end,
        usage_close_pending=True,
    )
    stale = JobSubmission(
        job_id=uuid4(),
        status=RunStatus.SUCCEEDED,
        finished_at=end,
        usage_close_pending=True,
    )
    attempt = _attempt_orm(subject_id=str(job.job_id))
    session = _FakeSession(
        jobs=[job, stale],
        attempts={attempt.attempt_key: attempt},
        open_attempts_by_job={str(job.job_id): [attempt]},
    )
    no_report = AsyncMock(return_value=None)
    with monkeypatch.context() as patches:
        close = AsyncMock(side_effect=RuntimeError("storage failed"))
        patches.setattr("ge_worker.metering.record_close", close)
        assert await close_terminal_attempts(session, no_report, end) == (2, 0)  # type: ignore[arg-type]

    close.assert_awaited_once()
    assert job.usage_close_pending is True
    assert stale.usage_close_pending is False
    session.jobs = [job]
    assert await close_terminal_attempts(session, no_report, end) == (1, 1)  # type: ignore[arg-type]
    assert session.closed_ids == {attempt.attempt_id}
    assert job.usage_close_pending is False


def _sweeper(session: _FakeSession) -> JobService:
    """A `JobService` whose usage sweep reads *session* and finds no phase report."""

    @asynccontextmanager
    async def sessions():  # noqa: ANN202
        """Hand the sweep the fake session."""
        yield session

    service = JobService.__new__(JobService)
    service._settings = WorkerSettings(usage_close_enabled=True)
    service._sessionmaker = sessions  # type: ignore[assignment]
    service._phase_report = AsyncMock(return_value=None)  # type: ignore[method-assign]
    return service


def _marked_job(open_count: int) -> tuple[JobSubmission, _FakeSession]:
    """A finished job marked for recovery with *open_count* open attempts."""
    job = JobSubmission(
        job_id=uuid4(),
        status=RunStatus.SUCCEEDED,
        finished_at=LAUNCH_AT + timedelta(seconds=120),
        usage_close_pending=True,
    )
    attempts = [
        _attempt_orm(attempt_key=f"ge-{n}", subject_id=str(job.job_id))
        for n in range(open_count)
    ]
    return job, _FakeSession(
        jobs=[job],
        attempts={a.attempt_key: a for a in attempts},
        open_attempts_by_job={str(job.job_id): attempts},
    )


@pytest.mark.parametrize("still_open", [2, 0])
async def test_the_reconcile_line_counts_the_attempts_the_sweep_closed(
    still_open: int,
) -> None:
    """The field counts closes, not jobs looked at; the row's result stays jobs."""
    _job, session = _marked_job(still_open)
    with timed_row("reconcile_remote_lanes") as fields:
        assert await _sweeper(session).close_usage_attempts() == 1
        assert f" usage_closed={still_open} " in fields()


async def test_a_close_rolled_back_with_its_job_counts_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The second close fails, so the job's savepoint drops the first one too."""
    _job, session = _marked_job(2)
    closes = iter([record_close, AsyncMock(side_effect=RuntimeError("storage failed"))])

    async def second_fails(*args: Any, **kwargs: Any) -> bool:
        """Close the first attempt for real, then fail."""
        return await next(closes)(*args, **kwargs)

    monkeypatch.setattr("ge_worker.metering.record_close", second_fails)
    with timed_row("reconcile_remote_lanes") as fields:
        await _sweeper(session).close_usage_attempts()
        assert " usage_closed=0 " in fields()
    assert len(session.closed_ids) == 1


async def test_a_close_another_writer_made_first_is_not_counted() -> None:
    """The sweep read both attempts as open, but one row is there when it inserts."""
    job, session = _marked_job(2)
    session.closed_ids.add(session.open_attempts_by_job[str(job.job_id)][0].attempt_id)
    with timed_row("reconcile_remote_lanes") as fields:
        await _sweeper(session).close_usage_attempts()
        assert " usage_closed=1 " in fields()


async def test_a_sweep_whose_commit_fails_counts_nothing() -> None:
    """Closes that were never committed are not reported as recovered."""
    _job, session = _marked_job(2)
    session.commit.side_effect = ConnectionError("commit lost")
    with timed_row("reconcile_remote_lanes") as fields:
        with pytest.raises(ConnectionError):
            await _sweeper(session).close_usage_attempts()
        assert " usage_closed=0 " in fields()


async def test_the_routine_close_is_not_counted_as_a_recovery() -> None:
    """A close made by the terminal ack leaves the field at 0."""
    job, session = _marked_job(2)
    with timed_row("reconcile_remote_lanes") as fields:
        await close_job_attempts(
            session,  # type: ignore[arg-type]
            job,
            RunStatus.SUCCEEDED,
            AsyncMock(return_value=None),
            LAUNCH_AT + timedelta(seconds=120),
        )
        assert " usage_closed=0 " in fields()
    assert len(session.closed_ids) == 2


async def test_bound_accounting_policy_drives_launch_and_close_and_unwinds() -> None:
    """A bound policy supplies rates, payer and close accounting, then unwinds."""

    class _Policy:
        """Fixed policy used to observe recorder dispatch."""

        def __init__(self) -> None:
            """Set the fixed launch rates and counted hooks."""
            self.launch = AsyncMock(return_value=(Decimal("100"), Decimal("125")))
            self.close = AsyncMock(return_value=None)
            self.payers: list[AttemptOutcome] = []

        async def launch_rates(self, session, shape, started_at):
            """Return the fixed launch rates."""
            return await self.launch(session, shape, started_at)

        async def current_markup(self, session, today):
            """Return no markup in this test."""
            return None

        def payer_for(
            self, outcome: AttemptOutcome, failure_reason: str | None = None
        ) -> PayerDecision:
            """Return the fixed payer decision and record the outcome asked."""
            self.payers.append(outcome)
            return PayerDecision(Payer.PLATFORM, "test-version")

        async def record_close_accounting(self, *args, **kwargs) -> None:
            """Record the call on the counted stub."""
            await self.close(*args, **kwargs)

    policy = _Policy()
    launch_session = _FakeSession(prices=BASE_PRICES)
    with compute_accounting_scope(policy):
        await record_launch(launch_session, _batch_launch())  # type: ignore[arg-type]

    _, _, params = launch_session.inserts[0]
    assert params["cost_micros_per_second"] == Decimal("100")
    assert params["charge_micros_per_second"] == Decimal("125")
    assert policy.launch.await_count == 1
    assert policy.launch.await_args.args[0] is launch_session
    assert policy.launch.await_args.args[2] == LAUNCH_AT

    attempt = _attempt_orm(cost_rate=Decimal("100"), charge_rate=Decimal("125"))
    close_session = _FakeSession(attempts={attempt.attempt_key: attempt})
    with compute_accounting_scope(policy):
        first = await record_close(
            close_session,  # type: ignore[arg-type]
            attempt.attempt_key,
            running_at=LAUNCH_AT,
            ended_at=LAUNCH_AT + timedelta(seconds=60),
            outcome=AttemptOutcome.COMPLETED,
        )
        second = await record_close(
            close_session,  # type: ignore[arg-type]
            attempt.attempt_key,
            running_at=LAUNCH_AT,
            ended_at=LAUNCH_AT + timedelta(seconds=60),
            outcome=AttemptOutcome.COMPLETED,
        )
    assert first is True and second is True
    close_insert = next(
        params
        for table, _, params in close_session.inserts
        if table == "compute_usage_closes"
    )
    assert close_insert["payer"] is Payer.PLATFORM
    assert close_insert["payer_rule_version"] == "test-version"
    assert policy.close.await_count == 1
    kwargs = policy.close.await_args.kwargs
    assert kwargs["payer"] is Payer.PLATFORM
    assert kwargs["running_at"] == LAUNCH_AT
    assert kwargs["ended_at"] == LAUNCH_AT + timedelta(seconds=60)
    assert _estimate_rows(close_session) == []

    never = _attempt_orm(
        attempt_key="ge-job-never",
        user_id=None,
        cost_rate=Decimal("100"),
        charge_rate=Decimal("125"),
    )
    never_session = _FakeSession(attempts={never.attempt_key: never})
    with compute_accounting_scope(policy):
        await record_close(
            never_session,  # type: ignore[arg-type]
            never.attempt_key,
            running_at=None,
            ended_at=LAUNCH_AT,
            outcome=AttemptOutcome.FAILED,
            failure_reason="platform_failure",
        )
    assert policy.payers == [
        AttemptOutcome.COMPLETED,
        AttemptOutcome.COMPLETED,
        AttemptOutcome.NEVER_STARTED,
    ]

    unbound = _FakeSession(prices=BASE_PRICES)
    await record_launch(unbound, _batch_launch())  # type: ignore[arg-type]
    assert unbound.inserts[0][2]["cost_micros_per_second"] is None
    assert policy.launch.await_count == 1


async def test_record_launch_passes_rates_at_to_bound_policy() -> None:
    """A bound policy receives `rates_at` when given and `started_at` otherwise."""

    class _Policy:
        """Policy recording each launch instant asked for."""

        def __init__(self) -> None:
            """Start with no recorded launch instants."""
            self.asked: list[datetime] = []

        async def launch_rates(self, session, shape, started_at):
            """Record the instant and return fixed rates."""
            del session, shape
            self.asked.append(started_at)
            return Decimal("100"), Decimal("125")

        async def current_markup(self, session, today):
            """Return no markup in this test."""
            return None

        def payer_for(
            self, outcome: AttemptOutcome, failure_reason: str | None = None
        ) -> PayerDecision:
            """Return the public payer decision."""
            return PayerDecision(Payer.USER, "test-version")

        async def record_close_accounting(self, *args, **kwargs) -> None:
            """Do nothing; this test never closes."""
            return None

    policy = _Policy()
    rates_at = LAUNCH_AT - timedelta(days=30)
    session = _FakeSession(prices=BASE_PRICES)
    with compute_accounting_scope(policy):
        await record_launch(
            session,  # type: ignore[arg-type]
            _batch_launch(rates_at=rates_at),
        )
        await record_launch(
            session,  # type: ignore[arg-type]
            _batch_launch(attempt_key="ge-job-default"),
        )

    assert policy.asked == [rates_at, LAUNCH_AT]
    with_rates_at, plain = (params for _, _, params in session.inserts)
    assert with_rates_at["started_at"] == LAUNCH_AT
    assert plain["started_at"] == LAUNCH_AT
