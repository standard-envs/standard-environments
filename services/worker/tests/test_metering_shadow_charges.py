"""Unit tests for launch-time rates and close-time shadow estimates (STA-66 PR 1)."""

from __future__ import annotations

import re
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import (
    ComputeMarkup,
    ComputePrice,
    ComputeUsageAttempt,
    ComputeUsageClose,
    JobSubmission,
)
from ge_api.services.compute_accounting import (
    PayerDecision,
    compute_accounting_scope,
)
from ge_core.metering.payer import PAYER_RULE_VERSION, AttemptOutcome, Payer
from ge_core.metering.usage import AmountKind, PriceSource, UsageSource
from ge_core.ports.runner import RunStatus
from ge_worker.metering import (
    Launch,
    close_job_attempts,
    close_terminal_attempts,
    record_close,
    record_launch,
)
from ge_worker.usage_allocate import write_estimates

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
    markup: ComputeMarkup | None = None
    markups: list[ComputeMarkup] = field(default_factory=list)
    closed_months: list[str] = field(default_factory=list)
    attempts: dict[str, ComputeUsageAttempt] = field(default_factory=dict)
    jobs: list[JobSubmission] = field(default_factory=list)
    open_attempts_by_job: dict[str, list[ComputeUsageAttempt]] = field(
        default_factory=dict
    )
    pending_rows: list[tuple[ComputeUsageAttempt, ComputeUsageClose]] = field(
        default_factory=list
    )
    closed_ids: set[UUID] = field(default_factory=set)
    inserts: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)
    bulk_inserts: list[tuple[str, str, list[dict[str, Any]]]] = field(
        default_factory=list
    )
    selects: list[str] = field(default_factory=list)
    select_params: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    @asynccontextmanager
    async def begin_nested(self):  # noqa: ANN201
        """No-op savepoint context manager matching `AsyncSession.begin_nested`."""
        yield

    def _compile(self, stmt: Any) -> tuple[str, dict[str, Any]]:
        """Compile *stmt* under the PostgreSQL dialect and return `(sql, params)`."""
        compiled = stmt.compile(dialect=PG)
        return str(compiled), dict(compiled.params)

    def _served_prices(self, sql: str, bound: dict[str, Any]) -> list[ComputePrice]:
        """The price rows in effect in the regions *sql* names, the newest per DISTINCT
        ON key, which Postgres makes ORDER BY lead with."""
        on = bound.get("effective_from_1")
        regions = [value for key, value in bound.items() if key.startswith("region_")]
        if "region IS NOT DISTINCT FROM NULL" in sql:
            regions.append(None)
        rows = [
            p
            for p in self.prices
            if (on is None or p.effective_from <= on)
            and (not regions or p.region in regions)
        ]
        distinct = re.search(r"DISTINCT ON \(([^)]+)\)", sql)
        if distinct is None:
            return rows
        assert f"ORDER BY {distinct[1]}, " in sql
        names = [column.rsplit(".", 1)[1] for column in distinct[1].split(", ")]
        rows.sort(key=lambda p: (p.effective_from, p.recorded_at))
        newest = {tuple(getattr(p, name) for name in names): p for p in rows}
        return list(newest.values())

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
        self.select_params.append((sql, bound))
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
        self.select_params.append((sql, bound))
        if "FROM compute_markups" in sql:
            if self.markups:
                on = bound.get("effective_from_1")
                eligible = [
                    m for m in self.markups if on is None or m.effective_from <= on
                ]
                if not eligible:
                    return None
                return max(eligible, key=lambda m: m.effective_from)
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
        self.select_params.append((sql, bound))
        if "FROM compute_prices" in sql:
            return _ScalarsResult(self._served_prices(sql, bound))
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
    """One recorded attempt ORM row ready for `record_close` or `write_estimates`."""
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
    # 4 * $0.36/h = 400 µ$/s; 16 * $0.036/h = 160 µ$/s; total = 560 µ$/s; 2x = 1120.
    assert params["cost_micros_per_second"] == Decimal("560")
    assert params["charge_micros_per_second"] == Decimal("1120")


async def test_record_launch_prices_at_rates_at_and_keeps_started_at() -> None:
    """Rates come from `rates_at` when given, else `started_at`; the window starts at
    `started_at`."""
    later = date(2026, 11, 1)
    markups = [
        ComputeMarkup(markup_id=uuid4(), multiplier=Decimal("2.0"), effective_from=AUG),
        ComputeMarkup(
            markup_id=uuid4(), multiplier=Decimal("3.0"), effective_from=later
        ),
    ]
    prices = [
        *BASE_PRICES,
        _price_orm(
            "N2 Instance Core running in Americas", "hour", "0.72", effective_from=later
        ),
        _price_orm(
            "N2 Instance Ram running in Americas",
            "gibibyte hour",
            "0.072",
            effective_from=later,
        ),
    ]
    started = datetime(2026, 11, 20, 18, 0, tzinfo=UTC)
    session = _FakeSession(prices=prices, markups=markups)
    await record_launch(
        session,  # type: ignore[arg-type]
        _batch_launch(started_at=started, rates_at=LAUNCH_AT),
    )
    await record_launch(
        session,  # type: ignore[arg-type]
        _batch_launch(attempt_key="ge-job-default", started_at=started),
    )
    await record_launch(
        session,  # type: ignore[arg-type]
        _batch_launch(
            attempt_key="ge-job-forward", started_at=LAUNCH_AT, rates_at=started
        ),
    )

    old, default, forward = (params for _, _, params in session.inserts)
    # 4 * $0.36/h + 16 * $0.036/h = 560 µ$/s; 2x = 1120.
    assert old["cost_micros_per_second"] == Decimal("560")
    assert old["charge_micros_per_second"] == Decimal("1120")
    assert old["started_at"] == started
    # 4 * $0.72/h + 16 * $0.072/h = 1120 µ$/s; the later markup is 3x = 3360.
    assert default["cost_micros_per_second"] == Decimal("1120")
    assert default["charge_micros_per_second"] == Decimal("3360")
    assert forward["cost_micros_per_second"] == Decimal("1120")
    assert forward["charge_micros_per_second"] == Decimal("3360")
    assert forward["started_at"] == LAUNCH_AT


async def test_record_launch_fixes_a_public_address_into_both_rates() -> None:
    """An address adds its global price, $0.005/h, to the cost and the charge."""
    markup = ComputeMarkup(
        markup_id=uuid4(), multiplier=Decimal("2.0"), effective_from=AUG
    )
    address = _price_orm(
        "External IP Charge on a Standard VM",
        "hour",
        "0.005",
        "global",
        PriceSource.CATALOG,
    )
    session = _FakeSession(prices=[*BASE_PRICES, address], markup=markup)
    await record_launch(session, _batch_launch(external_ip=True))  # type: ignore[arg-type]
    await record_launch(session, _batch_launch(attempt_key="ge-job-plain"))  # type: ignore[arg-type]

    (_, _, held), (_, _, plain) = session.inserts
    assert abs(held["cost_micros_per_second"] - Decimal(560) - Decimal(5000) / 3600) < (
        Decimal("1e-20")
    )
    assert held["charge_micros_per_second"] == held["cost_micros_per_second"] * 2
    assert plain["cost_micros_per_second"] == Decimal("560")


@pytest.mark.parametrize("region", ["us-east1", None])
async def test_record_launch_keeps_each_regions_price_of_one_sku(
    region: str | None,
) -> None:
    """With an address, neither region's newer price of a SKU replaces the other's."""
    core, address = (
        "N2 Instance Core running in Americas",
        "External IP Charge on a Standard VM",
    )
    sept = date(2026, 9, 1)
    prices = [
        _price_orm(core, "hour", "0.36", region),
        _price_orm(
            "N2 Instance Ram running in Americas", "gibibyte hour", "0.036", region
        ),
        _price_orm(address, "hour", "0.005", "global"),
        _price_orm(core, "hour", "99", "global", effective_from=sept),
        _price_orm(address, "hour", "99", region, effective_from=sept),
    ]
    session = _FakeSession(prices=prices)
    await record_launch(session, _batch_launch(region=region, external_ip=True))  # type: ignore[arg-type]
    await record_launch(
        session,  # type: ignore[arg-type]
        _batch_launch(region=region, attempt_key="ge-job-plain"),
    )

    (_, _, held), (_, _, plain) = session.inserts
    assert abs(held["cost_micros_per_second"] - Decimal(560) - Decimal(5000) / 3600) < (
        Decimal("1e-20")
    )
    assert plain["cost_micros_per_second"] == Decimal("560")


async def test_record_launch_skips_existing_key_and_uses_distinct_on_sku() -> None:
    """Duplicate launches skip price reads; new launches select DISTINCT ON sku."""
    existing = _attempt_orm(cost_rate=Decimal("560"))
    dup_session = _FakeSession(
        prices=BASE_PRICES, attempts={existing.attempt_key: existing}
    )
    await record_launch(dup_session, _batch_launch())  # type: ignore[arg-type]
    assert dup_session.inserts == []
    assert not any("compute_prices" in s for s in dup_session.selects)
    assert not any("compute_markups" in s for s in dup_session.selects)

    fresh = _FakeSession(prices=BASE_PRICES)
    await record_launch(fresh, _batch_launch())  # type: ignore[arg-type]
    price_sqls = [s for s in fresh.selects if "FROM compute_prices" in s]
    assert len(price_sqls) == 1
    assert (
        "SELECT DISTINCT ON (compute_prices.sku, compute_prices.source)"
        in (price_sqls[0])
    )
    assert (
        "ORDER BY compute_prices.sku, compute_prices.source, "
        "compute_prices.effective_from DESC, compute_prices.recorded_at DESC, "
        "compute_prices.price_id DESC"
    ) in price_sqls[0]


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
    assert not any(
        "compute_prices" in s or "compute_markups" in s for s in unknown.selects
    )


async def test_record_close_writes_pre_markup_estimate_with_60s_minimum() -> None:
    """Close writes cost estimate without reading prices; 59 s bills 60 s on CE."""
    # Launch rate 10,560 µ$/s (2x charge 21,120 µ$/s): 59 s -> 60 s = 63.36 c -> 63.
    attempt = _attempt_orm(cost_rate=Decimal("10560"), charge_rate=Decimal("21120"))
    # Even if prices jump mid-run, close reads no compute_prices rows.
    newer_prices = [
        _price_orm("N2 Instance Core running in Americas", "hour", "99.99"),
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
    amounts = _estimate_rows(session)
    assert len(amounts) == 1
    sql, rows = amounts[0]
    assert "ON CONFLICT (attempt_id) WHERE kind = 'estimate' DO NOTHING" in sql
    assert rows[0]["kind"] is AmountKind.ESTIMATE
    assert rows[0]["account"] == "user:alice"
    # Pre-markup cost (not 127 c at 2x charge) and 60 s minimum (59 s would be 62 c).
    assert rows[0]["cents"] == 63
    assert rows[0]["booked_month"] == "2026-10"
    assert rows[0]["price_ids"] is None


async def test_record_close_never_started_and_cloudrun_exact_seconds() -> None:
    """0 s never_started stays 0 on Compute Engine; Cloud Run bills 59 s, not 60 s."""
    ce_attempt = _attempt_orm(cost_rate=Decimal("10000"))
    ce_session = _FakeSession(attempts={ce_attempt.attempt_key: ce_attempt})
    await record_close(
        ce_session,  # type: ignore[arg-type]
        ce_attempt.attempt_key,
        running_at=None,
        ended_at=LAUNCH_AT + timedelta(seconds=10),
        outcome=AttemptOutcome.NEVER_STARTED,
    )
    (_, ce_rows) = _estimate_rows(ce_session)[0]
    assert ce_rows[0]["cents"] == 0
    assert ce_rows[0]["account"] == "platform:compute"

    # 10,000 µ$/s * 59 s = 59 cents on Cloud Run (a 60 s minimum would give 60 cents).
    cr_attempt = _attempt_orm(lane="cloudrun", cost_rate=Decimal("10000"))
    cr_session = _FakeSession(attempts={cr_attempt.attempt_key: cr_attempt})
    await record_close(
        cr_session,  # type: ignore[arg-type]
        cr_attempt.attempt_key,
        running_at=LAUNCH_AT,
        ended_at=LAUNCH_AT + timedelta(seconds=59),
        outcome=AttemptOutcome.COMPLETED,
    )
    (_, cr_rows) = _estimate_rows(cr_session)[0]
    assert cr_rows[0]["cents"] == 59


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
    assert _estimate_rows(session) == []

    priced = _attempt_orm(cost_rate=Decimal("10000"))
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
    assert _estimate_rows(dup_session) == []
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
    (_, rows) = _estimate_rows(session)[0]
    assert rows[0]["booked_month"] == "2026-11"
    assert rows[0]["cents"] == 120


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
    sql, rows = _estimate_rows(rated_session)[0]
    assert "ON CONFLICT (attempt_id) WHERE kind = 'estimate' DO NOTHING" in sql
    assert rows[0]["cents"] == 60  # 30 s on Compute Engine -> 60 s minimum
    assert rows[0]["price_ids"] is None

    # Legacy attempt (no stored rate) with L4 GPU: 10,560 µ$/s * 60 s min = 63 cents.
    legacy = _attempt_orm(cost_rate=None, gpu_type="L4", gpu_count=1)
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
    _, legacy_rows = _estimate_rows(legacy_session)[0]
    assert legacy_rows[0]["cents"] == 63
    assert legacy_rows[0]["price_ids"] == [
        BASE_PRICES[0].price_id,
        BASE_PRICES[1].price_id,
        BASE_PRICES[3].price_id,
    ]


async def test_record_launch_uses_pacific_bill_day_across_utc_midnight() -> None:
    """A launch at 01:00 UTC uses the prior America/Los_Angeles date for rates."""
    oct_15 = date(2026, 10, 15)
    oct_16 = date(2026, 10, 16)
    prices = [
        _price_orm(
            "N2 Instance Core running in Americas",
            "hour",
            "0.36",
            effective_from=oct_15,
        ),
        _price_orm(
            "N2 Instance Ram running in Americas",
            "gibibyte hour",
            "0.036",
            effective_from=oct_15,
        ),
        _price_orm(
            "N2 Instance Core running in Americas",
            "hour",
            "0.72",
            effective_from=oct_16,
        ),
        _price_orm(
            "N2 Instance Ram running in Americas",
            "gibibyte hour",
            "0.072",
            effective_from=oct_16,
        ),
    ]
    markups = [
        ComputeMarkup(
            markup_id=uuid4(), multiplier=Decimal("2.0"), effective_from=oct_15
        ),
        ComputeMarkup(
            markup_id=uuid4(), multiplier=Decimal("3.0"), effective_from=oct_16
        ),
    ]
    session = _FakeSession(prices=prices, markups=markups)
    await record_launch(
        session,  # type: ignore[arg-type]
        _batch_launch(started_at=datetime(2026, 10, 16, 1, 0, tzinfo=UTC)),
    )

    _, _, params = session.inserts[0]
    assert params["cost_micros_per_second"] == Decimal("560")
    assert params["charge_micros_per_second"] == Decimal("1120")
    price_dates = [
        bound["effective_from_1"]
        for sql, bound in session.select_params
        if "FROM compute_prices" in sql
    ]
    markup_dates = [
        bound["effective_from_1"]
        for sql, bound in session.select_params
        if "FROM compute_markups" in sql
    ]
    assert price_dates == [oct_15]
    assert markup_dates == [oct_15]


async def test_record_launch_keeps_charge_rate_null_without_markup() -> None:
    """A priced launch with no markup row stores cost rate and leaves charge NULL."""
    session = _FakeSession(prices=BASE_PRICES, markup=None)
    await record_launch(session, _batch_launch())  # type: ignore[arg-type]

    _, _, params = session.inserts[0]
    assert params["cost_micros_per_second"] == Decimal("560")
    assert params["charge_micros_per_second"] is None
    assert any("FROM compute_markups" in s for s in session.selects)


async def test_close_sweep_queries_closed_months_once() -> None:
    """Multi-attempt job closes and terminal sweeps read closed months once."""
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
    assert (
        await close_terminal_attempts(
            sweep_session,  # type: ignore[arg-type]
            no_report,
            end,
        )
        == 2
    )
    assert sum("compute_month_closes" in s for s in sweep_session.selects) == 1
    assert len(_estimate_rows(sweep_session)) == 4
    assert all(
        rows[0]["booked_month"] == "2026-11"
        for _, rows in _estimate_rows(sweep_session)
    )

    job_session = _FakeSession(
        attempts={a.attempt_key: a for a in attempts[:2]},
        open_attempts_by_job={str(job_a.job_id): attempts[:2]},
        closed_months=["2026-10"],
    )
    await close_job_attempts(
        job_session,  # type: ignore[arg-type]
        job_a,
        RunStatus.SUCCEEDED,
        no_report,
        end,
    )
    assert sum("compute_month_closes" in s for s in job_session.selects) == 1
    assert len(_estimate_rows(job_session)) == 2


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
        assert await close_terminal_attempts(session, no_report, end) == 2  # type: ignore[arg-type]

    close.assert_awaited_once()
    assert job.usage_close_pending is True
    assert stale.usage_close_pending is False
    session.jobs = [job]
    assert await close_terminal_attempts(session, no_report, end) == 1  # type: ignore[arg-type]
    assert session.closed_ids == {attempt.attempt_id}
    assert job.usage_close_pending is False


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

    default_session = _FakeSession(
        prices=BASE_PRICES,
        markup=ComputeMarkup(
            markup_id=uuid4(), multiplier=Decimal("2.0"), effective_from=AUG
        ),
    )
    await record_launch(default_session, _batch_launch())  # type: ignore[arg-type]
    _, _, default_params = default_session.inserts[0]
    assert default_params["cost_micros_per_second"] == Decimal("560")
    assert default_params["charge_micros_per_second"] == Decimal("1120")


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


async def test_default_rates_survive_launch_unpriced_close_and_markup_boundary() -> (
    None
):
    """Unbound pricing keeps fixed launch, close, unpriced and boundary values."""
    before = ComputeMarkup(
        markup_id=uuid4(), multiplier=Decimal("2.0"), effective_from=AUG
    )
    after = ComputeMarkup(
        markup_id=uuid4(),
        multiplier=Decimal("3.0"),
        effective_from=date(2026, 10, 20),
    )
    launch_session = _FakeSession(prices=BASE_PRICES, markups=[before, after])
    await record_launch(launch_session, _batch_launch())  # type: ignore[arg-type]
    _, _, params = launch_session.inserts[0]
    assert params["cost_micros_per_second"] == Decimal("560")
    assert params["charge_micros_per_second"] == Decimal("1120")

    boundary_at = datetime(2026, 10, 21, 0, 0, tzinfo=UTC)
    attempt = _attempt_orm(
        cost_rate=params["cost_micros_per_second"],
        charge_rate=params["charge_micros_per_second"],
    )
    close_session = _FakeSession(
        markups=[before, after], attempts={attempt.attempt_key: attempt}
    )
    await record_close(
        close_session,  # type: ignore[arg-type]
        attempt.attempt_key,
        running_at=boundary_at - timedelta(seconds=60),
        ended_at=boundary_at,
        outcome=AttemptOutcome.COMPLETED,
    )
    assert not any("compute_markups" in s for s in close_session.selects)
    _, rows = _estimate_rows(close_session)[0]
    assert rows[0]["cents"] == 3

    unpriced = _FakeSession(prices=BASE_PRICES)
    await record_launch(
        unpriced,  # type: ignore[arg-type]
        _batch_launch(region="europe-west1"),
    )
    _, _, unpriced_params = unpriced.inserts[0]
    assert unpriced_params["cost_micros_per_second"] is None
    assert unpriced_params["charge_micros_per_second"] is None


async def test_worker_pricing_preserves_compute_price_source_precedence() -> None:
    """Both `record_launch` and `write_estimates` keep `p.source`: `catalog` wins over
    newer `bill_export` rows while `bill_export` fills SKUs absent from the list."""
    sep = date(2026, 9, 1)
    mixed_prices = [
        # Core & RAM in both sources: catalog ($0.72/$0.072 -> 1,120 µ$/s) must beat
        # newer bill_export rows ($0.36/$0.036 -> 560 µ$/s).
        _price_orm(
            "N2 Instance Core running in Americas", "hour", "0.36", effective_from=sep
        ),
        _price_orm(
            "N2 Instance Ram running in Americas",
            "gibibyte hour",
            "0.036",
            effective_from=sep,
        ),
        _price_orm(
            "N2 Instance Core running in Americas",
            "hour",
            "0.72",
            source=PriceSource.CATALOG,
        ),
        _price_orm(
            "N2 Instance Ram running in Americas",
            "gibibyte hour",
            "0.072",
            source=PriceSource.CATALOG,
        ),
        # L4 GPU exists only in the bill ($36/h -> 10,000 µ$/s): the bill fills it.
        _price_orm(
            "Nvidia L4 GPU running in Americas", "hour", "36", effective_from=sep
        ),
    ]
    launch_session = _FakeSession(prices=mixed_prices)
    await record_launch(
        launch_session,  # type: ignore[arg-type]
        _batch_launch(gpu_type="L4", gpu_count=1),
    )
    _, _, launch_params = launch_session.inserts[0]
    # 1,120 µ$/s (catalog host) + 10,000 µ$/s (bill_export GPU) = 11,120 µ$/s.
    assert launch_params["cost_micros_per_second"] == Decimal("11120")

    legacy = _attempt_orm(cost_rate=None, gpu_type="L4", gpu_count=1)
    legacy_close = ComputeUsageClose(
        attempt_id=legacy.attempt_id,
        running_at=LAUNCH_AT,
        ended_at=LAUNCH_AT + timedelta(seconds=60),
        outcome=AttemptOutcome.COMPLETED,
        payer=Payer.USER,
        payer_rule_version=PAYER_RULE_VERSION,
    )
    backfill_session = _FakeSession(
        prices=mixed_prices, pending_rows=[(legacy, legacy_close)]
    )
    assert await write_estimates(backfill_session) == 1  # type: ignore[arg-type]
    _, backfill_rows = _estimate_rows(backfill_session)[0]
    # 11,120 µ$/s * 60 s = 66.72 c -> 67 cents (10,560 µ$/s would give 63 cents).
    assert backfill_rows[0]["cents"] == 67
