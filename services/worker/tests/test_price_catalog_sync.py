"""Unit tests for Catalog API price sync and source isolation (STA-66 PR 2)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy.dialects import postgresql

from ge_api.db.tables import ComputePrice
from ge_core.adapters.price_catalog import CatalogPrice
from ge_core.metering.pricing import (
    ADDRESS_SKU,
    SPOT_ADDRESS_SKU,
    AttemptShape,
    PriceRow,
    rate_micros,
)
from ge_core.metering.usage import PriceSource
from ge_worker import billing_job
from ge_worker.billing_sync import _refresh_prices
from ge_worker.price_catalog import import_catalog_prices, sync_catalog_prices

PG = postgresql.dialect()
TODAY = date(2026, 12, 1)


class _ExecuteResult:
    """Minimal stand-in for `sqlalchemy.Result` supporting `.tuples()`."""

    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        """Store *rows* returned by a tuple query."""
        self._rows = rows

    def tuples(self) -> list[tuple[Any, ...]]:
        """Return stored row tuples."""
        return list(self._rows)


@dataclass
class _FakeSession:
    """In-memory mock `AsyncSession` capturing Postgres SQL, inserts and adds."""

    existing_catalog: list[tuple[str, str | None, str, Decimal]] = field(
        default_factory=list
    )
    latest_bill_price: Decimal | None = None
    selects: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    bulk_inserts: list[tuple[str, str, list[dict[str, Any]]]] = field(
        default_factory=list
    )
    added: list[Any] = field(default_factory=list)
    locked: bool = False

    def _compile(self, stmt: Any) -> tuple[str, dict[str, Any]]:
        """Compile *stmt* under the PostgreSQL dialect and return `(sql, params)`."""
        compiled = stmt.compile(dialect=PG)
        return str(compiled), dict(compiled.params)

    async def flush(self) -> None:
        """No-op flush for `_refresh_prices`."""

    def add(self, obj: Any) -> None:
        """Record an ORM row added via `session.add`."""
        self.added.append(obj)

    async def scalar(self, stmt: Any) -> Any:
        """Serve latest bill-export unit price lookups."""
        sql, bound = self._compile(stmt)
        self.selects.append((sql, bound))
        return self.latest_bill_price

    async def execute(
        self,
        stmt: Any,
        params: Any = None,
        execution_options: Any = None,
    ) -> _ExecuteResult:
        """Capture locks, inserts and catalog distinct-on lookups."""
        del execution_options
        sql, bound = self._compile(stmt)
        if "pg_advisory_xact_lock" in sql:
            self.locked = True
            return _ExecuteResult([])
        if sql.startswith("INSERT INTO "):
            table = sql.split()[2]
            rows = list(params) if isinstance(params, list) else [bound]
            self.bulk_inserts.append((table, sql, rows))
            return _ExecuteResult([])
        self.selects.append((sql, bound))
        return _ExecuteResult(self.existing_catalog)

    @asynccontextmanager
    async def begin(self):  # noqa: ANN201
        """No-op async transaction context manager."""
        yield


def _sessions(session: _FakeSession) -> Any:
    """Session factory yielding *session*."""

    @asynccontextmanager
    async def _open():  # noqa: ANN202
        """Yield the fake async session."""
        yield session

    return _open


async def test_import_catalog_prices_writes_only_new_or_moved_catalog_rows() -> None:
    """Catalog sync diffs only against `source='catalog'` and writes on price moves."""
    session = _FakeSession(
        existing_catalog=[
            # Held catalog price within PRICE_TOLERANCE (0.03160 vs 0.03161): skipped.
            (
                "N2 Instance Core running in Americas",
                "us-east1",
                "hour",
                Decimal("0.03160"),
            ),
            # Held catalog price moved by >0.1% (0.50 -> 0.56): writes a new row.
            ("Nvidia L4 GPU running in Americas", "us-east1", "hour", Decimal("0.50")),
        ]
    )
    items = [
        CatalogPrice(
            sku="N2 Instance Core running in Americas",
            sku_id="BB77",
            region="us-east1",
            unit="hour",
            unit_price=Decimal("0.03161"),
        ),
        CatalogPrice(
            sku="Nvidia L4 GPU running in Americas",
            sku_id="A88A",
            region="us-east1",
            unit="hour",
            unit_price=Decimal("0.56"),
        ),
        CatalogPrice(
            sku="Jobs CPU in us-east1",
            sku_id="05C9",
            region="us-east1",
            unit="second",
            unit_price=Decimal("0.000018"),
        ),
        CatalogPrice(
            sku="Network Internet Egress",
            sku_id="NET1",
            region="us-east1",
            unit="gibibyte",
            unit_price=Decimal("0.12"),
        ),
    ]

    written = await import_catalog_prices(session, items, today=TODAY)  # type: ignore[arg-type]

    assert written == 2
    sql, bound = session.selects[0]
    assert "SELECT DISTINCT ON" in sql
    assert bound["source_1"] is PriceSource.CATALOG
    table, _, rows = session.bulk_inserts[0]
    assert table == "compute_prices"
    assert [
        (r["source"], r["sku"], r["unit_price"], r["effective_from"]) for r in rows
    ] == [
        (PriceSource.CATALOG, "Jobs CPU in us-east1", Decimal("0.000018"), TODAY),
        (
            PriceSource.CATALOG,
            "Nvidia L4 GPU running in Americas",
            Decimal("0.56"),
            TODAY,
        ),
    ]


async def test_sync_catalog_prices_fetches_before_locking_books() -> None:
    """Catalog fetch runs before taking `IMPORT_LOCK` and writing rows."""
    order: list[str] = []
    session = _FakeSession()

    class _Catalog:
        """Fake catalog recording call order."""

        async def prices(self) -> list[CatalogPrice]:
            """Return one priced SKU after recording fetch timing."""
            assert not session.locked
            order.append("fetch")
            return [
                CatalogPrice(
                    sku="Jobs CPU in us-east1",
                    sku_id="05C9",
                    region="us-east1",
                    unit="second",
                    unit_price=Decimal("0.000018"),
                )
            ]

    written = await sync_catalog_prices(_sessions(session), _Catalog(), today=TODAY)

    assert written == 1
    assert order == ["fetch"]
    assert session.locked is True


async def test_refresh_prices_isolates_bill_export_from_catalog() -> None:
    """`_refresh_prices` compares only `bill_export` rows and tags `bill_export`."""
    session = _FakeSession(latest_bill_price=None)
    await _refresh_prices(
        session,  # type: ignore[arg-type]
        [
            {
                "service": "Compute Engine",
                "sku": "N2 Instance Core running in Americas",
                "sku_id": "BB77",
                "region": "us-east1",
                "usage_unit": "hour",
                "usage_date": TODAY,
                "cost_micros": 31_610,
                "usage_amount": Decimal(1),
            }
        ],
    )

    sql, bound = session.selects[0]
    assert "compute_prices.source =" in sql
    assert bound["source_1"] is PriceSource.BILL_EXPORT
    assert len(session.added) == 1
    row = session.added[0]
    assert isinstance(row, ComputePrice)
    assert row.source is PriceSource.BILL_EXPORT


def _bill_row(
    sku: str,
    region: str | None,
    micros: int,
    used: str,
    unit: str = "hour",
    sku_id: str = "IP1",
) -> dict[str, Any]:
    """One non-restatement bill line as `_refresh_prices` reads it."""
    return {
        "service": "Compute Engine",
        "sku": sku,
        "sku_id": sku_id,
        "region": region,
        "usage_unit": unit,
        "usage_date": TODAY,
        "cost_micros": micros,
        "usage_amount": Decimal(used),
    }


async def test_refresh_prices_stores_an_address_sku_as_global() -> None:
    """With no Catalog row, an External IP line from any region is stored as
    `global`, and that one row prices the address."""
    session = _FakeSession(latest_bill_price=None)
    await _refresh_prices(
        session,  # type: ignore[arg-type]
        [
            _bill_row(ADDRESS_SKU, "us-east1", 5_000, "1"),
            _bill_row(SPOT_ADDRESS_SKU, "us-east1", 2_500, "1"),
            _bill_row("N2 Instance Core running in Americas", "us-east1", 31_610, "1"),
            _bill_row(
                "N2 Instance Ram running in Americas",
                "us-east1",
                4_237,
                "1",
                "gibibyte hour",
            ),
        ],
    )

    by_sku = {row.sku: row for row in session.added}
    address, spot, cores, ram = (
        by_sku[ADDRESS_SKU],
        by_sku[SPOT_ADDRESS_SKU],
        by_sku["N2 Instance Core running in Americas"],
        by_sku["N2 Instance Ram running in Americas"],
    )
    assert (address.region, address.source, address.unit_price) == (
        "global",
        PriceSource.BILL_EXPORT,
        Decimal("0.005"),
    )
    assert (spot.region, spot.unit_price) == ("global", Decimal("0.0025"))
    assert cores.region == "us-east1"
    shape = AttemptShape(
        lane="gcpbatch",
        machine_type="n2-standard-4",
        region="us-east1",
        provisioning_model="STANDARD",
        vcpus=Decimal(4),
        memory_mib=16384,
        external_ip=True,
    )
    memory = PriceRow(
        ram.price_id,
        ram.sku,
        ram.region,
        ram.unit,
        ram.unit_price,
        ram.effective_from,
        ram.source,
    )
    host = PriceRow(
        cores.price_id,
        cores.sku,
        cores.region,
        cores.unit,
        cores.unit_price,
        cores.effective_from,
        cores.source,
    )
    held = PriceRow(
        address.price_id,
        address.sku,
        address.region,
        address.unit,
        address.unit_price,
        address.effective_from,
        address.source,
    )
    priced = rate_micros(shape, [host, memory, held], TODAY)
    without = rate_micros(shape, [host, memory], TODAY)
    # 4 cores at $0.03161 and 16 GiB at $0.004237 an hour, plus the address's
    # 5,000 micro-dollars, each divided by 3,600 seconds.
    host_only = (Decimal(126_440) + Decimal(67_792)) / Decimal(3600)
    assert without == host_only
    assert priced == host_only + Decimal(5_000) / Decimal(3600)


async def test_refresh_prices_combines_an_address_across_regions() -> None:
    """One day's address lines from every region become one global price,
    their combined cost over their combined usage."""
    session = _FakeSession(latest_bill_price=None)
    await _refresh_prices(
        session,  # type: ignore[arg-type]
        [
            _bill_row(ADDRESS_SKU, "us-east1", 10_000, "2", sku_id="IP-EAST"),
            _bill_row(ADDRESS_SKU, "europe-west1", 5_000, "1", sku_id="IP-WEST"),
        ],
    )

    assert len(session.added) == 1
    row = session.added[0]
    assert row.region == "global"
    assert row.sku_id == "IP-EAST"  # the smaller of the day's sku ids
    assert row.unit_price == Decimal("0.005")


async def test_run_pass_syncs_catalog_before_bill_import_and_allocation(
    monkeypatch,  # noqa: ANN001
) -> None:
    """`run_pass` runs Catalog sync first when given, then bill import and allocate."""
    order: list[str] = []

    async def _sync_catalog(_sessions, _catalog, *, today: date) -> int:  # noqa: ANN001
        """Record catalog sync step and date."""
        order.append(f"catalog:{today.isoformat()}")
        return 3

    async def _sync_billing(_sessions, _export, *, now: datetime) -> int:  # noqa: ANN001
        """Record bill import step."""
        del now
        order.append("billing")
        return 2

    async def _allocate(_sessions, *, now: datetime) -> int:  # noqa: ANN001
        """Record allocation step."""
        del now
        order.append("allocate")
        return 1

    monkeypatch.setattr(billing_job, "sync_catalog_prices", _sync_catalog)
    monkeypatch.setattr(billing_job, "sync_billing", _sync_billing)
    monkeypatch.setattr(billing_job, "allocate_usage", _allocate)

    # 00:30 UTC on Dec 2 (scheduled cadence) is 16:30 PST on Dec 1 in BILL_DAY.
    now = datetime(2026, 12, 2, 0, 30, tzinfo=UTC)
    got = await billing_job.run_pass(
        object(),  # type: ignore[arg-type]
        object(),  # type: ignore[arg-type]
        now=now,
        catalog=object(),  # type: ignore[arg-type]
    )

    assert got == (2, 1)
    assert order == ["catalog:2026-12-01", "billing", "allocate"]


async def test_run_pass_continues_bill_import_when_catalog_fails(
    monkeypatch,
    caplog,  # noqa: ANN001
) -> None:
    """A `PriceCatalogError` logs and continues; unexpected DB errors propagate."""
    import pytest

    from ge_core.adapters.price_catalog import PriceCatalogError

    order: list[str] = []

    async def _fail_catalog(_sessions, _catalog, *, today: date) -> int:  # noqa: ANN001
        """Simulate a Catalog API outage."""
        del today
        raise PriceCatalogError("catalog unavailable")

    async def _sync_billing(_sessions, _export, *, now: datetime) -> int:  # noqa: ANN001
        """Record bill import still running."""
        del now
        order.append("billing")
        return 4

    async def _allocate(_sessions, *, now: datetime) -> int:  # noqa: ANN001
        """Record allocation still running."""
        del now
        order.append("allocate")
        return 2

    monkeypatch.setattr(billing_job, "sync_catalog_prices", _fail_catalog)
    monkeypatch.setattr(billing_job, "sync_billing", _sync_billing)
    monkeypatch.setattr(billing_job, "allocate_usage", _allocate)

    got = await billing_job.run_pass(
        object(),  # type: ignore[arg-type]
        object(),  # type: ignore[arg-type]
        now=datetime(2026, 12, 1, 10, 0, tzinfo=UTC),
        catalog=object(),  # type: ignore[arg-type]
    )

    assert got == (4, 2)
    assert order == ["billing", "allocate"]
    assert "catalog price sync failed" in caplog.text

    async def _db_bug(_sessions, _catalog, *, today: date) -> int:  # noqa: ANN001
        """Simulate an unexpected persistence error during catalog sync."""
        del today
        raise RuntimeError("db write failed")

    monkeypatch.setattr(billing_job, "sync_catalog_prices", _db_bug)
    with pytest.raises(RuntimeError, match="db write failed"):
        await billing_job.run_pass(
            object(),  # type: ignore[arg-type]
            object(),  # type: ignore[arg-type]
            now=datetime(2026, 12, 1, 10, 0, tzinfo=UTC),
            catalog=object(),  # type: ignore[arg-type]
        )


async def test_billing_job_main_wires_price_catalog_with_export_project(
    monkeypatch,  # noqa: ANN001
) -> None:
    """`billing_job._main` passes a `PriceCatalog` scoped to the export project."""
    from types import SimpleNamespace

    from ge_api.db import session as db_session
    from ge_core.adapters.price_catalog import PriceCatalog
    from ge_worker import schema_gate
    from ge_worker import settings as worker_settings

    seen: dict[str, Any] = {}

    class _Settings:
        """Minimal settings carrying an export table and jump thresholds."""

        billing_export_table = "ge-billing-proj.billing_export.gcp_billing_v1"
        cost_jump_floor_usd = Decimal(1)
        cost_jump_multiple = Decimal(3)

    async def _noop(*_args: Any, **_kw: Any) -> None:
        """No-op schema gate and engine disposal."""

    async def _capture(sessions, export, **kw: Any) -> tuple[int, int]:  # noqa: ANN001
        """Record arguments passed to `run_and_report`."""
        seen["sessions"] = sessions
        seen["export"] = export
        seen.update(kw)
        return 0, 0

    monkeypatch.setattr(worker_settings, "WorkerSettings", _Settings)
    monkeypatch.setattr(billing_job, "billing_sessions", lambda: SimpleNamespace())
    monkeypatch.setattr(schema_gate, "assert_database_schema_current", _noop)
    monkeypatch.setattr(db_session, "dispose_engine", _noop)
    monkeypatch.setattr(billing_job, "run_and_report", _capture)

    await billing_job._main()

    catalog = seen.get("catalog")
    assert isinstance(catalog, PriceCatalog)
    assert catalog._quota_project == "ge-billing-proj"


async def test_import_catalog_prices_uses_catalog_effective_date_capped_at_today() -> (
    None
):
    """Past Catalog effective dates are preserved; future dates are capped at today."""
    session = _FakeSession()
    items = [
        CatalogPrice(
            sku="Jobs CPU in us-east1",
            sku_id="CPU-1",
            region="us-east1",
            unit="second",
            unit_price=Decimal("0.000020"),
            effective_date=date(2026, 11, 30),
        ),
        CatalogPrice(
            sku="Jobs Memory in us-east1",
            sku_id="MEM-1",
            region="us-east1",
            unit="gibibyte second",
            unit_price=Decimal("0.000003"),
            effective_date=date(2026, 12, 5),
        ),
    ]

    inserted = await import_catalog_prices(
        session,  # type: ignore[arg-type]
        items,
        today=date(2026, 12, 1),
    )

    assert inserted == 2
    by_sku = {row["sku"]: row["effective_from"] for row in session.bulk_inserts[0][2]}
    assert by_sku == {
        "Jobs CPU in us-east1": date(2026, 11, 30),
        "Jobs Memory in us-east1": date(2026, 12, 1),
    }


async def test_import_catalog_prices_dedupes_global_collisions_deterministically() -> (
    None
):
    """Colliding global SKUs pick highest price then smallest sku_id in any order."""
    sku = "Download Worldwide Destinations (excluding Asia & Australia)"
    low = CatalogPrice(
        sku=sku,
        sku_id="SKU-A",
        region="global",
        unit="gibibyte",
        unit_price=Decimal("0.08"),
    )
    high_b = CatalogPrice(
        sku=sku,
        sku_id="SKU-B",
        region="global",
        unit="gibibyte",
        unit_price=Decimal("0.12"),
    )
    high_a = CatalogPrice(
        sku=sku,
        sku_id="SKU-A2",
        region="global",
        unit="gibibyte",
        unit_price=Decimal("0.12"),
    )
    for ordered in ([low, high_b, high_a], [high_a, high_b, low]):
        session = _FakeSession()
        inserted = await import_catalog_prices(
            session,  # type: ignore[arg-type]
            ordered,
            today=TODAY,
        )
        assert inserted == 1
        [row] = session.bulk_inserts[0][2]
        assert (row["sku_id"], row["unit_price"]) == ("SKU-A2", Decimal("0.12"))
