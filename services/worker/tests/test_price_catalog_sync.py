"""Unit tests for the unit prices the bill import learns (`_refresh_prices`)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy.dialects import postgresql

from ge_api.db.tables import ComputePrice
from ge_core.metering.pricing import (
    ADDRESS_SKU,
    SPOT_ADDRESS_SKU,
    AttemptShape,
    PriceRow,
    rate_micros,
)
from ge_core.metering.usage import PriceSource
from ge_worker.billing_sync import _refresh_prices

PG = postgresql.dialect()
TODAY = date(2026, 12, 1)


@dataclass
class _FakeSession:
    """In-memory mock `AsyncSession` capturing Postgres SQL and added rows."""

    latest_bill_price: Decimal | None = None
    selects: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    added: list[Any] = field(default_factory=list)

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


async def test_refresh_prices_isolates_bill_export_from_catalog() -> None:
    """`_refresh_prices` compares only `bill_export` rows and tags `bill_export`."""
    session = _FakeSession(latest_bill_price=None)
    await _refresh_prices(
        session,  # type: ignore[arg-type]
        [
            {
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
