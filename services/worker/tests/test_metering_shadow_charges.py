"""Unit tests for launch-time rates and close-time shadow estimates (STA-66 PR 1)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy.dialects import postgresql

from ge_api.db.tables import (
    ComputeMarkup,
    ComputePrice,
    ComputeUsageAttempt,
    ComputeUsageClose,
)
from ge_core.metering.payer import PAYER_RULE_VERSION, AttemptOutcome, Payer
from ge_core.metering.pricing import (
    AttemptShape,
    PriceRow,
    estimate,
    rate_micros,
)
from ge_core.metering.usage import AmountKind, UsageSource
from ge_worker.metering import Launch, record_close, record_launch
from ge_worker.usage_allocate import write_estimates

PG = postgresql.dialect()
AUG = date(2026, 8, 1)
LAUNCH_AT = datetime(2026, 10, 15, 18, 0, tzinfo=UTC)


def _price_orm(
    sku: str, unit: str, price: str, region: str = "us-east1"
) -> ComputePrice:
    """One `ComputePrice` ORM row for a mock session."""
    return ComputePrice(
        price_id=uuid4(),
        sku=sku,
        sku_id="SKU-ID",
        region=region,
        unit=unit,
        unit_price=Decimal(price),
        effective_from=AUG,
        recorded_at=datetime(2026, 8, 1, tzinfo=UTC),
    )


def _price_rows(orms: list[ComputePrice]) -> list[PriceRow]:
    """Convert ORM price rows to `PriceRow` values for `pricing` checks."""
    return [
        PriceRow(p.price_id, p.sku, p.region, p.unit, p.unit_price, p.effective_from)
        for p in orms
    ]


BASE_PRICES = [
    _price_orm("N2 Instance Core running in Americas", "hour", "0.03161"),
    _price_orm("N2 Instance Ram running in Americas", "gibibyte hour", "0.004237"),
    _price_orm("Balanced PD Capacity", "gibibyte month", "0.09999"),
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
    markup: ComputeMarkup | None = None
    closed_months: list[str] = field(default_factory=list)
    attempts: dict[str, ComputeUsageAttempt] = field(default_factory=dict)
    pending_rows: list[tuple[ComputeUsageAttempt, ComputeUsageClose]] = field(
        default_factory=list
    )
    closed_ids: set[UUID] = field(default_factory=set)
    inserts: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)
    bulk_inserts: list[tuple[str, str, list[dict[str, Any]]]] = field(
        default_factory=list
    )
    selects: list[str] = field(default_factory=list)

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
        """Capture inserts and serve pending attempt/close tuples for selects."""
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
        if "FROM compute_usage_attempts" in sql:
            return _ExecuteResult(self.pending_rows)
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
        if "FROM compute_markups" in sql:
            return self.markup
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
        if "FROM compute_prices" in sql:
            return _ScalarsResult(self.prices)
        if "FROM compute_month_closes" in sql:
            return _ScalarsResult(self.closed_months)
        return _ScalarsResult([])


def _batch_launch(**overrides: Any) -> Launch:
    """An n2-standard-4 STANDARD launch in us-east1 with a 50 GiB boot disk."""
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
        "boot_disk_gib": 50,
        "started_at": LAUNCH_AT,
    } | overrides
    return Launch(**data)


def _attempt_orm(
    *,
    lane: str = "gcpbatch",
    cost_rate: Decimal | None = None,
    charge_rate: Decimal | None = None,
    user_id: str | None = "alice",
) -> ComputeUsageAttempt:
    """One recorded attempt ORM row ready for `record_close` or `write_estimates`."""
    return ComputeUsageAttempt(
        attempt_id=uuid4(),
        attempt_key="ge-job-agent",
        source=UsageSource.LIVE,
        user_id=user_id,
        feature="harbor_run",
        lane=lane,
        subject_kind="job" if lane != "cloudrun" else "analysis",
        subject_id=str(uuid4()),
        machine_type="n2-standard-4" if lane != "cloudrun" else None,
        vcpus=Decimal(4) if lane != "cloudrun" else Decimal(2),
        memory_mib=16384 if lane != "cloudrun" else 8192,
        boot_disk_gib=50 if lane != "cloudrun" else None,
        gpu_count=0,
        region="us-east1",
        provisioning_model="STANDARD",
        cost_micros_per_second=cost_rate,
        charge_micros_per_second=charge_rate,
        started_at=LAUNCH_AT,
    )


async def test_record_launch_stores_fixed_cost_and_charge_rates() -> None:
    """Launch writes exact cost and marked-up charge micro-dollars per second."""
    markup = ComputeMarkup(
        markup_id=uuid4(), multiplier=Decimal("2.0"), effective_from=AUG
    )
    session = _FakeSession(prices=BASE_PRICES, markup=markup)
    await record_launch(session, _batch_launch())  # type: ignore[arg-type]

    assert len(session.inserts) == 1
    table, sql, params = session.inserts[0]
    assert table == "compute_usage_attempts"
    assert "ON CONFLICT (attempt_key) DO NOTHING" in sql
    expected_cost = rate_micros(
        AttemptShape(
            lane="gcpbatch",
            machine_type="n2-standard-4",
            region="us-east1",
            provisioning_model="STANDARD",
            vcpus=Decimal(4),
            memory_mib=16384,
            boot_disk_gib=50,
        ),
        _price_rows(BASE_PRICES),
        LAUNCH_AT.date(),
    )
    assert expected_cost is not None
    assert params["cost_micros_per_second"] == expected_cost
    assert params["charge_micros_per_second"] == expected_cost * Decimal("2.0")


async def test_record_launch_leaves_rates_null_when_unpriced_or_unknown() -> None:
    """An unpriced shape keeps both rates NULL; an unknown family skips price reads."""
    missing_region = _FakeSession(prices=BASE_PRICES)
    await record_launch(
        missing_region,  # type: ignore[arg-type]
        _batch_launch(region="europe-west1"),
    )
    _, _, params = missing_region.inserts[0]
    assert params["cost_micros_per_second"] is None
    assert params["charge_micros_per_second"] is None
    assert not any("compute_markups" in s for s in missing_region.selects)

    unknown = _FakeSession(prices=BASE_PRICES)
    await record_launch(
        unknown,  # type: ignore[arg-type]
        _batch_launch(machine_type="z9-standard-4", vcpus=Decimal(4), memory_mib=16384),
    )
    _, _, params = unknown.inserts[0]
    assert params["cost_micros_per_second"] is None
    assert params["charge_micros_per_second"] is None
    assert unknown.selects == []


async def test_record_close_writes_pre_markup_estimate_with_60s_minimum() -> None:
    """Close writes cost estimate without reading prices; 59 s bills 60 s on CE."""
    shape = AttemptShape(
        lane="gcpbatch",
        machine_type="n2-standard-4",
        region="us-east1",
        provisioning_model="STANDARD",
        vcpus=Decimal(4),
        memory_mib=16384,
        boot_disk_gib=50,
    )
    rate = rate_micros(shape, _price_rows(BASE_PRICES), LAUNCH_AT.date())
    assert rate is not None
    attempt = _attempt_orm(cost_rate=rate, charge_rate=rate * Decimal("2.0"))
    # Even if prices double mid-run, close reads no compute_prices rows.
    newer_prices = [
        _price_orm("N2 Instance Core running in Americas", "hour", "9.99"),
        *BASE_PRICES,
    ]
    session = _FakeSession(prices=newer_prices, attempts={attempt.attempt_key: attempt})

    ok = await record_close(
        session,  # type: ignore[arg-type]
        attempt.attempt_key,
        running_at=LAUNCH_AT,
        ended_at=LAUNCH_AT + timedelta(seconds=59),
        outcome=AttemptOutcome.COMPLETED,
    )

    assert ok is True
    assert not any("compute_prices" in s for s in session.selects)
    amounts = [row for row in session.inserts if row[0] == "compute_usage_amounts"]
    assert len(amounts) == 1
    _, sql, params = amounts[0]
    assert "ON CONFLICT (attempt_id) WHERE kind = 'estimate' DO NOTHING" in sql
    expected = estimate(shape, Decimal(60), _price_rows(BASE_PRICES), LAUNCH_AT.date())
    assert expected is not None
    assert params["kind"] is AmountKind.ESTIMATE
    assert params["account"] == "user:alice"
    assert params["cents"] == expected.cents
    assert params["booked_month"] == "2026-10"


async def test_record_close_never_started_and_cloudrun_exact_seconds() -> None:
    """0 s never_started stays 0 on Compute Engine; Cloud Run bills 59 s, not 60 s."""
    ce_attempt = _attempt_orm(cost_rate=Decimal("1000"))
    ce_session = _FakeSession(attempts={ce_attempt.attempt_key: ce_attempt})
    await record_close(
        ce_session,  # type: ignore[arg-type]
        ce_attempt.attempt_key,
        running_at=None,
        ended_at=LAUNCH_AT + timedelta(seconds=10),
        outcome=AttemptOutcome.NEVER_STARTED,
    )
    (_, _, ce_params) = [
        row for row in ce_session.inserts if row[0] == "compute_usage_amounts"
    ][0]
    assert ce_params["cents"] == 0
    assert ce_params["account"] == "platform:compute"

    # Rate 1000 µ$/s: 59 s = 5.9 cents -> 6 cents; 60 s would be 6.0 cents.
    # Use 100 µ$/s * 59 s = 0.59 cents -> 1 cent vs 10000 µ$/s * 59 s = 59 cents vs 60.
    cr_attempt = _attempt_orm(lane="cloudrun", cost_rate=Decimal("10000"))
    cr_session = _FakeSession(attempts={cr_attempt.attempt_key: cr_attempt})
    await record_close(
        cr_session,  # type: ignore[arg-type]
        cr_attempt.attempt_key,
        running_at=LAUNCH_AT,
        ended_at=LAUNCH_AT + timedelta(seconds=59),
        outcome=AttemptOutcome.COMPLETED,
    )
    (_, _, cr_params) = [
        row for row in cr_session.inserts if row[0] == "compute_usage_amounts"
    ][0]
    assert cr_params["cents"] == 59


async def test_record_close_skips_estimate_when_unpriced_or_already_closed() -> None:
    """Unpriced attempts write no amount; a duplicate close skips estimate writes."""
    unpriced = _attempt_orm(cost_rate=None)
    session = _FakeSession(attempts={unpriced.attempt_key: unpriced})
    await record_close(
        session,  # type: ignore[arg-type]
        unpriced.attempt_key,
        running_at=LAUNCH_AT,
        ended_at=LAUNCH_AT + timedelta(seconds=120),
        outcome=AttemptOutcome.COMPLETED,
    )
    assert not any(row[0] == "compute_usage_amounts" for row in session.inserts)

    priced = _attempt_orm(cost_rate=Decimal("1000"))
    dup_session = _FakeSession(
        attempts={priced.attempt_key: priced}, closed_ids={priced.attempt_id}
    )
    await record_close(
        dup_session,  # type: ignore[arg-type]
        priced.attempt_key,
        running_at=LAUNCH_AT,
        ended_at=LAUNCH_AT + timedelta(seconds=120),
        outcome=AttemptOutcome.COMPLETED,
    )
    assert not any(row[0] == "compute_usage_amounts" for row in dup_session.inserts)
    assert not any("compute_month_closes" in s for s in dup_session.selects)


async def test_record_close_books_into_next_open_month_when_closed() -> None:
    """A late close after month close books its estimate into the next open month."""
    attempt = _attempt_orm(cost_rate=Decimal("10000"))
    session = _FakeSession(
        attempts={attempt.attempt_key: attempt}, closed_months=["2026-10"]
    )
    await record_close(
        session,  # type: ignore[arg-type]
        attempt.attempt_key,
        running_at=LAUNCH_AT,
        ended_at=LAUNCH_AT + timedelta(seconds=120),
        outcome=AttemptOutcome.COMPLETED,
    )
    (_, _, params) = [
        row for row in session.inserts if row[0] == "compute_usage_amounts"
    ][0]
    assert params["booked_month"] == "2026-11"
    assert params["cents"] == 120


async def test_write_estimates_prefers_stored_rate_and_backfills_legacy_attempts() -> (
    None
):
    """Backfill uses a stored rate without reading prices, or prices legacy rows."""
    rated = _attempt_orm(cost_rate=Decimal("10000"))
    rated_close = ComputeUsageClose(
        attempt_id=rated.attempt_id,
        running_at=LAUNCH_AT,
        ended_at=LAUNCH_AT + timedelta(seconds=30),
        outcome=AttemptOutcome.COMPLETED,
        payer=Payer.USER,
        payer_rule_version=PAYER_RULE_VERSION,
    )
    rated_session = _FakeSession(pending_rows=[(rated, rated_close)])
    assert await write_estimates(rated_session) == 1  # type: ignore[arg-type]
    assert not any("compute_prices" in s for s in rated_session.selects)
    _, sql, rows = rated_session.bulk_inserts[0]
    assert "ON CONFLICT (attempt_id) WHERE kind = 'estimate' DO NOTHING" in sql
    assert rows[0]["cents"] == 60  # 30 s on Compute Engine -> 60 s minimum
    assert rows[0]["price_ids"] is None

    legacy = _attempt_orm(cost_rate=None)
    legacy_close = ComputeUsageClose(
        attempt_id=legacy.attempt_id,
        running_at=LAUNCH_AT,
        ended_at=LAUNCH_AT + timedelta(seconds=30),
        outcome=AttemptOutcome.COMPLETED,
        payer=Payer.USER,
        payer_rule_version=PAYER_RULE_VERSION,
    )
    legacy_session = _FakeSession(
        prices=BASE_PRICES, pending_rows=[(legacy, legacy_close)]
    )
    assert await write_estimates(legacy_session) == 1  # type: ignore[arg-type]
    _, _, legacy_rows = legacy_session.bulk_inserts[0]
    expected = estimate(
        AttemptShape(
            lane="gcpbatch",
            machine_type="n2-standard-4",
            region="us-east1",
            provisioning_model="STANDARD",
            vcpus=Decimal(4),
            memory_mib=16384,
            boot_disk_gib=50,
        ),
        Decimal(60),
        _price_rows(BASE_PRICES),
        LAUNCH_AT.date(),
    )
    assert expected is not None
    assert legacy_rows[0]["cents"] == expected.cents
    assert legacy_rows[0]["price_ids"] == list(expected.price_ids)
