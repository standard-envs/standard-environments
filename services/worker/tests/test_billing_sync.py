"""Unit tests for billing-export window import classification."""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy.dialects import postgresql

from ge_core.adapters.billing_export import ExportLine
from ge_core.metering.cost_classes import CostClass
from ge_core.metering.usage import PriceSource
from ge_worker.billing_sync import import_window, line_key

PG = postgresql.dialect()


@dataclass
class _FakeSession:
    """In-memory mock `AsyncSession` capturing inserts during `import_window`."""

    closed_months: list[str] = field(default_factory=list)
    seen_keys: list[str] = field(default_factory=list)
    bulk_inserts: list[tuple[str, list[dict[str, Any]]]] = field(default_factory=list)
    added: list[Any] = field(default_factory=list)
    other_statements: list[str] = field(default_factory=list)
    price_lookups: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    async def scalars(self, stmt: Any) -> list[Any]:
        """Return closed months or already-imported keys based on the queried table."""
        sql = str(stmt.compile(dialect=PG))
        if "compute_month_closes" in sql:
            return list(self.closed_months)
        return list(self.seen_keys)

    async def scalar(self, stmt: Any) -> Any:
        """Record the latest-price lookup's SQL and binds; no prior row is held."""
        compiled = stmt.compile(dialect=PG)
        self.price_lookups.append((str(compiled), dict(compiled.params)))
        return None

    async def flush(self) -> None:
        """No-op flush for `_refresh_prices`."""

    def add(self, obj: Any) -> None:
        """Capture ORM objects added by `_refresh_prices`."""
        self.added.append(obj)

    async def execute(
        self,
        stmt: Any,
        params: Any = None,
        execution_options: Any = None,
    ) -> None:
        """Record bulk inserts into `compute_bill_lines`."""
        del execution_options
        sql = str(stmt.compile(dialect=PG))
        if sql.startswith("INSERT INTO "):
            table = sql.split()[2]
            rows = list(params) if isinstance(params, list) else []
            self.bulk_inserts.append((table, rows))
        else:
            self.other_statements.append(sql)


def _export_line(
    *,
    resource_name: str | None,
    batch_job_id: str | None,
    ge_job_id: str | None = None,
    ge_phase: str | None = None,
) -> ExportLine:
    """Build one External IP `ExportLine` matching GCP detailed billing export shape."""
    return ExportLine(
        usage_date=date(2026, 12, 11),
        invoice_month="2026-12",
        service="Compute Engine",
        sku="External IP Charge on a Standard VM",
        sku_id="C054-7F72-A02E",
        region="us-east1",
        resource_name=resource_name,
        batch_job_id=batch_job_id,
        ge_job_id=ge_job_id,
        ge_phase=ge_phase,
        usage_unit="hour",
        usage_amount=Decimal("0.1"),
        cost_micros=500,
        credits_micros=0,
        exported_at=datetime(2026, 12, 11, 20, 0, tzinfo=UTC),
    )


async def test_import_window_classes_review_runner_external_ip_as_platform() -> None:
    """`import_window` passes `batch_job_id` so review-runner External IP lines are
    platform cost while customer Batch External IP lines stay run compute."""
    session = _FakeSession()
    lines = [
        _export_line(resource_name=None, batch_job_id="review-runner-1381"),
        _export_line(
            resource_name=None,
            batch_job_id="ge-1d3c-agent",
            ge_job_id="1d3c",
            ge_phase="agent",
        ),
    ]

    written = await import_window(session, lines)  # type: ignore[arg-type]

    assert written == 2
    assert len(session.bulk_inserts) == 1
    table, rows = session.bulk_inserts[0]
    assert table == "compute_bill_lines"
    by_job = {row["batch_job_id"]: row for row in rows}
    assert (
        by_job["review-runner-1381"]["cost_class"],
        by_job["review-runner-1381"]["cost_class_row"],
        by_job["review-runner-1381"]["cost_class_version"],
    ) == (CostClass.PLATFORM, "review-runners", "2026-12-15.1")
    assert (
        by_job["ge-1d3c-agent"]["cost_class"],
        by_job["ge-1d3c-agent"]["cost_class_row"],
        by_job["ge-1d3c-agent"]["cost_class_version"],
    ) == (CostClass.RUN_COMPUTE, "batch-vm", "2026-12-15.1")


async def test_import_window_classes_zero_pilot_address_lines_as_always_on() -> None:
    """The Zero VM's External IP line is always-on under the current version; a
    lookalike name stays unattributed."""
    session = _FakeSession()
    lines = [
        _export_line(resource_name="ge-dev-zero", batch_job_id=None),
        _export_line(resource_name="ge-dev-zero-scratch", batch_job_id=None),
    ]

    written = await import_window(session, lines)  # type: ignore[arg-type]

    assert written == 2
    _, rows = session.bulk_inserts[0]
    by_name = {row["resource_name"]: row for row in rows}
    assert (
        by_name["ge-dev-zero"]["cost_class"],
        by_name["ge-dev-zero"]["cost_class_row"],
        by_name["ge-dev-zero"]["cost_class_version"],
    ) == (CostClass.ALWAYS_ON, "zero-pilot", "2026-12-15.1")
    assert (
        by_name["ge-dev-zero-scratch"]["cost_class"],
        by_name["ge-dev-zero-scratch"]["cost_class_row"],
        by_name["ge-dev-zero-scratch"]["cost_class_version"],
    ) == (CostClass.UNATTRIBUTED, None, "2026-12-15.1")


async def test_import_window_restates_a_held_zero_pilot_key_under_the_new_row() -> None:
    """A later line for a held key is classed by the current row and the import
    writes no statement but the insert, so stored rows keep their class."""
    line = _export_line(resource_name="ge-dev-zero", batch_job_id=None)
    session = _FakeSession(seen_keys=[line_key(line)])

    await import_window(session, [line])  # type: ignore[arg-type]

    _, rows = session.bulk_inserts[0]
    assert rows[0]["is_restatement"] is True
    assert (
        rows[0]["cost_class"],
        rows[0]["cost_class_row"],
        rows[0]["cost_class_version"],
    ) == (CostClass.ALWAYS_ON, "zero-pilot", "2026-12-15.1")
    assert session.other_statements == []


async def test_import_window_learns_transfer_sku_prices_as_bill_export_fallback() -> (
    None
):
    """Transfer SKUs on `compute_bill_lines` populate `compute_prices` fallback rows."""
    session = _FakeSession()
    lines = [
        ExportLine(
            usage_date=date(2026, 12, 13),
            invoice_month="2026-12",
            service="Artifact Registry",
            sku="Artifact Registry Inter-Region Data Transfer Out",
            sku_id="AR-XFER-1",
            region="us-central1",
            resource_name=None,
            batch_job_id=None,
            ge_job_id=None,
            ge_phase=None,
            usage_unit="gibibyte",
            usage_amount=Decimal("10"),
            cost_micros=100_000,
            credits_micros=0,
            exported_at=datetime(2026, 12, 13, 20, 0, tzinfo=UTC),
        ),
        ExportLine(
            usage_date=date(2026, 12, 13),
            invoice_month="2026-12",
            service="Compute Engine",
            sku="Network Internet Data Transfer Out from Americas to Americas",
            sku_id="CE-EGRESS-1",
            region="us-east1",
            resource_name="ge-dev-main",
            batch_job_id=None,
            ge_job_id=None,
            ge_phase=None,
            usage_unit="gibibyte",
            usage_amount=Decimal("5"),
            cost_micros=600_000,
            credits_micros=0,
            exported_at=datetime(2026, 12, 13, 20, 0, tzinfo=UTC),
        ),
    ]

    await import_window(session, lines)  # type: ignore[arg-type]

    by_sku = {row.sku: row for row in session.added}
    ar = by_sku["Artifact Registry Inter-Region Data Transfer Out"]
    assert ar.region == "global"
    assert ar.unit_price == Decimal("0.01000")
    ce = by_sku["Network Internet Data Transfer Out from Americas to Americas"]
    assert ce.region == "us-east1"
    assert ce.unit_price == Decimal("0.1200")


def _americas_egress_line(
    *, service: str, sku_id: str, usage_gib: str, cost_micros: int
) -> ExportLine:
    """One export line under the Americas egress name both Cloud SQL and Compute
    Engine bill (STA-994: `238B-D94B-7243` and `F274-1692-F213`)."""
    return ExportLine(
        usage_date=date(2026, 12, 14),
        invoice_month="2026-12",
        service=service,
        sku="Network Internet Data Transfer Out from Americas to Americas",
        sku_id=sku_id,
        region="us-east1",
        resource_name="ge-dev-main" if service == "Compute Engine" else None,
        batch_job_id=None,
        ge_job_id=None,
        ge_phase=None,
        usage_unit="gibibyte",
        usage_amount=Decimal(usage_gib),
        cost_micros=cost_micros,
        credits_micros=0,
        exported_at=datetime(2026, 12, 14, 20, 0, tzinfo=UTC),
    )


async def test_import_window_learns_transfer_price_only_from_its_kinds_service() -> (
    None
):
    """A Cloud SQL line under the API egress name learns no price; Compute Engine's
    same-named line still does."""
    session = _FakeSession()
    lines = [
        _americas_egress_line(
            service="Cloud SQL",
            sku_id="238B-D94B-7243",
            usage_gib="1",
            cost_micros=190_000,
        ),
        _americas_egress_line(
            service="Compute Engine",
            sku_id="F274-1692-F213",
            usage_gib="5",
            cost_micros=600_000,
        ),
    ]

    await import_window(session, lines)  # type: ignore[arg-type]

    assert [(row.sku_id, row.unit_price) for row in session.added] == [
        ("F274-1692-F213", Decimal("0.1200"))
    ]


async def test_import_window_compares_transfer_prices_with_backed_rows_only() -> None:
    """The latest-price lookup for a transfer SKU requires a learnable Compute Engine
    bill line behind the held row; a machine SKU's lookup does not."""
    session = _FakeSession()
    core = replace(
        _americas_egress_line(
            service="Compute Engine", sku_id="CORE", usage_gib="1", cost_micros=1
        ),
        sku="N2 Instance Core running in Americas",
        usage_unit="hour",
        usage_amount=Decimal("2"),
        cost_micros=63_200,
    )
    lines = [
        _americas_egress_line(
            service="Compute Engine",
            sku_id="F274-1692-F213",
            usage_gib="5",
            cost_micros=600_000,
        ),
        core,
    ]

    await import_window(session, lines)  # type: ignore[arg-type]

    by_sku = {params["sku_1"]: (sql, params) for sql, params in session.price_lookups}
    egress_sql, egress_params = by_sku[
        "Network Internet Data Transfer Out from Americas to Americas"
    ]
    assert "EXISTS (SELECT" in egress_sql
    assert "FROM compute_bill_lines" in egress_sql
    for correlated in (
        "compute_bill_lines.usage_date = compute_prices.effective_from",
        "compute_bill_lines.sku = compute_prices.sku",
        "compute_bill_lines.sku_id = compute_prices.sku_id",
        "compute_bill_lines.usage_unit = compute_prices.unit",
        "compute_bill_lines.region IS NOT DISTINCT FROM compute_prices.region",
        "compute_bill_lines.is_restatement IS false",
    ):
        assert correlated in egress_sql
    assert _bound(egress_sql, egress_params, "compute_bill_lines.service =") == (
        "Compute Engine"
    )
    assert _bound(egress_sql, egress_params, "compute_bill_lines.sku_id !=") == ""
    assert _bound(egress_sql, egress_params, "compute_bill_lines.usage_amount >") == 0
    assert _bound(egress_sql, egress_params, "compute_bill_lines.cost_micros >") == 0
    core_sql, _ = by_sku["N2 Instance Core running in Americas"]
    assert "compute_bill_lines" not in core_sql


def _bound(sql: str, params: dict[str, Any], left: str) -> Any:
    """The value bound on the right of *left* (`<column> <op>`) in compiled *sql*."""
    match = re.search(re.escape(left) + r" %\((\w+)\)s", sql)
    assert match is not None, f"{left!r} not in the statement"
    return params[match.group(1)]


async def test_import_window_learns_cloud_nat_processing_global_price() -> None:
    """Export-shaped Networking lines learn 0.045 globally for processing only."""
    skus = [
        (
            "Networking Cloud Nat Data Processing",
            "015F-5732-FFF0",
            "gibibyte",
            Decimal("1852"),
            83_340_000,
        ),
        (
            "Networking Cloud Nat Gateway Uptime",
            "32E2-4EFC-EF9F",
            "hour",
            Decimal("100"),
            140_000,
        ),
        (
            "Networking Cloud NAT IP Usage",
            "8515-9425-D2CE",
            "hour",
            Decimal("10"),
            50_000,
        ),
        (
            "Networking Private Nat Data Processing",
            "6B7A-B4EC-BCA5",
            "gibibyte",
            Decimal("100"),
            4_500_000,
        ),
        (
            "Networking Private Nat Gateway Uptime",
            "AAF7-1D17-BFC4",
            "hour",
            Decimal("10"),
            450_000,
        ),
    ]
    lines = [
        ExportLine(
            usage_date=date(2026, 12, 14),
            invoice_month="2026-12",
            service="Networking",
            sku=sku,
            sku_id=sku_id,
            region="us-east1",
            resource_name=None,
            batch_job_id=None,
            ge_job_id=None,
            ge_phase=None,
            usage_unit=unit,
            usage_amount=amount,
            cost_micros=cost_micros,
            credits_micros=0,
            exported_at=datetime(2026, 12, 14, 20, 0, tzinfo=UTC),
        )
        for sku, sku_id, unit, amount, cost_micros in skus
    ]
    session = _FakeSession()
    written = await import_window(session, lines)  # type: ignore[arg-type]
    assert written == 5
    assert len(session.added) == 1
    row = session.added[0]
    assert row.sku == "Networking Cloud Nat Data Processing"
    assert row.sku_id == "015F-5732-FFF0"
    assert row.region == "global"
    assert row.unit == "gibibyte"
    assert row.unit_price == Decimal("0.045")
    assert row.source is PriceSource.BILL_EXPORT
    assert row.effective_from == date(2026, 12, 14)
