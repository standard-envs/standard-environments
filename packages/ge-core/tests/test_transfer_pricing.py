"""Unit tests for per-user transfer pricing, SKU registry and sub-cent rounding."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest

from ge_core.adapters.price_catalog import CATALOG_SERVICES
from ge_core.metering.charges import transfer_charge_cents
from ge_core.metering.pricing import (
    BYTES_PER_GIB,
    GLOBAL_REGION,
    OTHER_PART,
    TRANSFER_SKU,
    PriceRow,
    TransferKind,
    TransferSku,
    is_transfer_bill_line,
    learns_price,
    part_of,
    price_region_for,
    prices_sku,
    transfer_kind_of,
    transfer_micros,
    transfer_rate_micros,
)
from ge_core.metering.usage import PriceSource

DEC = date(2026, 12, 13)
AMERICAS = "Network Internet Data Transfer Out from Americas to Americas"
NAT_PROCESSING = "Networking Cloud Nat Data Processing"
NAT_OLD = "NAT Gateway: Data processing charge"
OTHER_NAT_SKUS = (
    "Networking Cloud Nat Gateway Uptime",
    "Networking Cloud NAT IP Usage",
    "Networking Private Nat Data Processing",
    "Networking Private Nat Gateway Uptime",
)


@pytest.mark.parametrize(
    ("sku", "kind"),
    [
        (
            "GCP Storage Data Transfer between Northern America and Europe",
            "gcs_inter_na_eu",
        ),
        (
            "GCP Storage Data Transfer between North America and Africa",
            "gcs_inter_na_af",
        ),
        (
            "Artifact Registry Network Inter Region Egress AsiaPacfic to AsiaPacfic",
            "ar_inter_region_asia",
        ),
        (
            "Artifact Registry Network Inter Region Egress "
            "Intercontinental (Excl Oceania)",
            "ar_inter_continental",
        ),
        (
            "Artifact Registry Network Inter Region Egress "
            "Intercontinental to/from Oceania",
            "ar_inter_continental_oceania",
        ),
        (
            "Artifact Registry Network Inter Region Egress "
            "Intercontinental to/from Africa",
            "ar_inter_continental_africa",
        ),
        (
            "Artifact Registry Network Inter Region Egress Intercontinental "
            "to/from MiddleEast (Excl Oceania)",
            "ar_inter_continental_me",
        ),
    ],
)
def test_provider_transfer_descriptions_select_their_route(sku: str, kind: str) -> None:
    """Each documented provider description resolves to its own route."""
    assert transfer_kind_of(sku) == kind


def test_cloud_nat_processing_labels_use_global_scope_and_reject_other_nat_skus() -> (
    None
):
    """Observed label and legacy alias use global scope; four NAT negatives drop."""
    assert TRANSFER_SKU[TransferKind.CLOUD_NAT_PROCESSING].sku_prefixes == (
        NAT_PROCESSING,
        NAT_OLD,
    )
    for sku in (NAT_PROCESSING, NAT_OLD):
        assert transfer_kind_of(sku) == TransferKind.CLOUD_NAT_PROCESSING
        assert price_region_for(sku, "us-east1") == GLOBAL_REGION
        assert prices_sku(sku)
        assert part_of(sku) == OTHER_PART
    for sku in OTHER_NAT_SKUS:
        assert transfer_kind_of(sku) is None
        assert not prices_sku(sku)
        assert not is_transfer_bill_line("Networking", sku, None)


def test_cloud_nat_processing_global_precedence_and_missing_rate() -> None:
    """Global Catalog rate beats newer regional/export rows; 1,852 GiB = $83.34."""
    catalog = _row(
        NAT_PROCESSING,
        "gibibyte",
        "0.045",
        region=GLOBAL_REGION,
        on=date(2026, 12, 14),
        source=PriceSource.CATALOG,
    )
    learned_export = _row(
        NAT_PROCESSING,
        "gibibyte",
        "0.09",
        region=GLOBAL_REGION,
        on=date(2026, 12, 15),
        source=PriceSource.BILL_EXPORT,
    )
    regional_export = _row(
        NAT_PROCESSING,
        "gibibyte",
        "0.07",
        region="us-east1",
        on=date(2026, 12, 15),
        source=PriceSource.BILL_EXPORT,
    )
    legacy_export = _row(
        NAT_OLD,
        "gibibyte",
        "0.09",
        region=GLOBAL_REGION,
        on=date(2026, 12, 15),
        source=PriceSource.BILL_EXPORT,
    )
    old_catalog = _row(
        NAT_OLD,
        "gibibyte",
        "0.045",
        region=GLOBAL_REGION,
        on=date(2026, 12, 14),
        source=PriceSource.CATALOG,
    )
    on = date(2026, 12, 15)
    assert transfer_rate_micros(
        TransferKind.CLOUD_NAT_PROCESSING,
        "us-east1",
        [regional_export, learned_export, legacy_export, catalog],
        on,
    ) == Decimal("45000")
    assert transfer_rate_micros(
        TransferKind.CLOUD_NAT_PROCESSING,
        "us-east1",
        [regional_export, learned_export, legacy_export],
        on,
    ) == Decimal("90000")
    assert transfer_rate_micros(
        TransferKind.CLOUD_NAT_PROCESSING,
        "us-east1",
        [old_catalog],
        on,
    ) == Decimal("45000")
    assert (
        transfer_rate_micros(
            TransferKind.CLOUD_NAT_PROCESSING,
            "us-east1",
            [catalog],
            date(2026, 12, 13),
        )
        is None
    )
    assert (
        transfer_rate_micros(TransferKind.CLOUD_NAT_PROCESSING, "us-east1", [], on)
        is None
    )
    micros = transfer_micros(1852 * BYTES_PER_GIB, Decimal("45000"))
    assert micros == Decimal("83340000")
    assert transfer_charge_cents(micros) == 8334


def _row(
    sku: str,
    unit: str,
    price: str,
    *,
    region: str | None = "us-east1",
    on: date = DEC,
    source: PriceSource = PriceSource.CATALOG,
) -> PriceRow:
    """Build one `PriceRow` for transfer pricing tests."""
    return PriceRow(uuid4(), sku, region, unit, Decimal(price), on, source)


def test_transfer_rate_and_sub_cent_micros_accumulation() -> None:
    """Exact micro-dollar math prevents 100% revenue loss on sub-cent pulls."""
    prices = [
        _row(
            "Network Internet Data Transfer Out from Americas to Americas",
            "gibibyte",
            "0.12",
            region="us-east1",
        )
    ]
    cost_rate = transfer_rate_micros(TransferKind.API_EGRESS, "us-east1", prices, DEC)
    assert cost_rate == Decimal("120000")

    charge_rate = cost_rate * Decimal("1.25")
    assert charge_rate == Decimal("150000")

    ten_mib = 10 * 1024 * 1024
    one_pull_micros = transfer_micros(ten_mib, charge_rate)
    assert one_pull_micros == Decimal("150000") * Decimal(10) / Decimal(1024)
    # 1,000 x 10 MiB pulls = 10,000 / 1,024 GiB ~= 9.765625 GiB -> 146 cents.
    assert transfer_charge_cents(one_pull_micros * 1000) == 146
    # 1,024 x 10 MiB pulls = exact 10 GiB -> $1.50 -> 150 cents.
    assert transfer_charge_cents(one_pull_micros * 1024) == 150


def test_transfer_rate_converts_byte_and_gigabyte_units_and_prefers_catalog() -> None:
    """Both BigQuery `byte` and Catalog `gibibyte` rows resolve to micros/GiB."""
    byte_price = Decimal("0.12") / Decimal(BYTES_PER_GIB)
    bill_row = _row(
        "Network Internet Data Transfer Out from Americas to Americas",
        "byte",
        str(byte_price),
        region="us-east1",
        on=date(2026, 12, 14),
        source=PriceSource.BILL_EXPORT,
    )
    catalog_row = _row(
        "Network Internet Data Transfer Out from Americas to Americas",
        "gibibyte",
        "0.12",
        region="us-east1",
        on=date(2026, 12, 1),
        source=PriceSource.CATALOG,
    )
    # Catalog wins over newer bill_export row per PRICE_SOURCE_PRECEDENCE.
    assert transfer_rate_micros(
        TransferKind.API_EGRESS, "us-east1", [bill_row, catalog_row], date(2026, 12, 14)
    ) == Decimal("120000")
    # Bill export `byte` row works as fallback when catalog is absent.
    fallback = transfer_rate_micros(
        TransferKind.API_EGRESS, "us-east1", [bill_row], date(2026, 12, 14)
    )
    assert fallback is not None
    assert abs(fallback - Decimal("120000")) < Decimal("0.01")


def test_ingress_is_always_zero_without_price_rows() -> None:
    """GCP inbound ingress costs $0/GiB even when `compute_prices` is empty."""
    assert transfer_rate_micros(TransferKind.INGRESS, "us-east1", [], DEC) == Decimal(0)
    assert transfer_micros(50 * 1024 * 1024, Decimal(0)) == Decimal(0)
    assert transfer_micros(0, Decimal("120000")) == Decimal(0)
    assert transfer_micros(-5, Decimal("120000")) == Decimal(0)


def test_transfer_skus_are_priced_without_changing_compute_part_of() -> None:
    """`prices_sku` learns transfer SKUs while `part_of` keeps them `other`."""
    for kind, spec in TRANSFER_SKU.items():
        if not spec.sku_prefixes:
            continue
        for prefix in spec.sku_prefixes:
            sku = f"{prefix} (tier 1)"
            assert transfer_kind_of(sku) is kind
            assert prices_sku(sku)
            assert part_of(sku) == OTHER_PART


@pytest.mark.parametrize(
    ("sku", "service", "sku_id", "expected"),
    [
        (AMERICAS, "Compute Engine", "F274-1692-F213", True),
        # STA-994: Cloud SQL bills the same name at $0.19/GiB.
        (AMERICAS, "Cloud SQL", "238B-D94B-7243", False),
        (AMERICAS, "Networking", "NET-AMERICAS", False),
        (AMERICAS, "Compute Engine", "", False),
        (
            "GCP Storage Data Transfer between Northern America and Europe",
            "Cloud Storage",
            "C7FF-4F9E-C0DB",
            True,
        ),
        (
            "GCP Storage Data Transfer between Northern America and Europe",
            "Compute Engine",
            "C7FF-4F9E-C0DB",
            False,
        ),
        (
            "Network Data Transfer GCP Inter Region within Europe",
            "Cloud Storage",
            "68F8-91DC-CFA9",
            True,
        ),
        (
            "Artifact Registry Network Inter Region Egress Europe to Europe",
            "Artifact Registry",
            "EC12-0EE6-29FB",
            True,
        ),
        (
            "Artifact Registry Network Inter Region Egress Europe to Europe",
            "Cloud Storage",
            "EC12-0EE6-29FB",
            False,
        ),
        (NAT_PROCESSING, "Networking", "015F-5732-FFF0", True),
        (NAT_PROCESSING, "Compute Engine", "015F-5732-FFF0", False),
        # Machine SKUs keep `prices_sku`, whatever the service or id.
        ("N2 Instance Core running in Americas", "Cloud SQL", "", True),
        ("Storage PD Snapshot", "Compute Engine", "SNAP-1", False),
    ],
)
def test_learns_price_scopes_transfer_skus_to_their_kinds_service(
    sku: str, service: str, sku_id: str, expected: bool
) -> None:
    """A transfer SKU's price is learned only from its kind's service with an id."""
    assert learns_price(sku, service, sku_id) is expected


def test_every_priced_transfer_kind_names_a_catalog_service() -> None:
    """Each kind with prefixes names a service the Catalog sync reads."""
    for kind, spec in TRANSFER_SKU.items():
        if spec.sku_prefixes:
            assert spec.service in CATALOG_SERVICES, kind


def test_global_transfer_region_fallback_and_price_region_normalization() -> None:
    """Global-scoped transfer SKUs normalize to `global` and fall back cleanly."""
    gcs_sku = "Download Worldwide Destinations (excluding Asia & Australia)"
    assert price_region_for(gcs_sku, "us-east1") == GLOBAL_REGION
    rows = [_row(gcs_sku, "gibibyte", "0.12", region=GLOBAL_REGION)]
    assert transfer_rate_micros(
        TransferKind.GCS_INTERNET_EGRESS, "us-east1", rows, DEC
    ) == Decimal("120000")
    # Unknown kind or missing price returns None.
    assert transfer_rate_micros("unknown_kind", "us-east1", rows, DEC) is None
    assert (
        transfer_rate_micros(TransferKind.AR_INTER_REGION_US, "us-central1", rows, DEC)
        is None
    )


@pytest.mark.parametrize(
    ("service", "sku", "resource_name", "expected"),
    [
        (
            "Compute Engine",
            "Network Internet Data Transfer Out from Americas to Americas",
            "ge-dev-main",
            True,
        ),
        (
            "Compute Engine",
            "Network Data Transfer Out via Carrier Peering Network",
            "projects/p/zones/us-east1-b/instances/ge-dev-main",
            True,
        ),
        (
            "Cloud Storage",
            "Download Worldwide Destinations (excluding Asia & Australia)",
            None,
            True,
        ),
        (
            "Artifact Registry",
            "Artifact Registry Inter-Region Data Transfer Out",
            None,
            True,
        ),
        ("Networking", "NAT Gateway: Data processing charge", None, True),
        ("Networking", "Networking Cloud Nat Data Processing", None, True),
        (
            "Compute Engine",
            "N2 Instance Core running in Americas",
            "ge-dev-main",
            False,
        ),
        ("Cloud Storage", "Standard Storage US Regional", None, False),
        # Batch VM internet egress belongs to RUN_COMPUTE, not control-plane transfer.
        (
            "Compute Engine",
            "Network Internet Data Transfer Out from Americas to Americas",
            "ge-batch-vm-123",
            False,
        ),
    ],
)
def test_is_transfer_bill_line_classifies_egress_lines_for_reconciliation(
    service: str, sku: str, resource_name: str | None, expected: bool
) -> None:
    """Owner transfer reconciliation matches egress/NAT lines without RUN_COMPUTE."""
    assert is_transfer_bill_line(service, sku, resource_name) is expected


DOCUMENTED_SKUS = [
    (
        "Network Data Transfer GCP Inter Region within Northern America",
        "gcs_inter_region_na",
    ),
    (
        "Network Data Transfer GCP Multi-region within Northern America",
        "gcs_inter_region_na",
    ),
    ("Network Data Transfer GCP Inter Region within Europe", "gcs_inter_region_eu"),
    ("Network Data Transfer GCP Multi-region within Europe", "gcs_inter_region_eu"),
    ("Network Data Transfer GCP Inter Region within Asia", "gcs_inter_region_asia"),
    ("Network Data Transfer GCP Multi-region within Asia", "gcs_inter_region_asia"),
    (
        "Network Data Transfer GCP Inter Region within Oceania",
        "gcs_inter_region_oceania",
    ),
    (
        "Network Data Transfer GCP Inter Region within Latin America",
        "gcs_inter_region_latam",
    ),
    (
        "Network Data Transfer GCP Inter Region within Middle East",
        "gcs_inter_region_me",
    ),
    (
        "GCP Storage Data Transfer between Northern America and Europe",
        "gcs_inter_na_eu",
    ),
    (
        "GCP Storage Data Transfer between Northern America and Asia",
        "gcs_inter_na_asia",
    ),
    (
        "GCP Storage Data Transfer between Northern America and Indonesia",
        "gcs_inter_na_id",
    ),
    (
        "GCP Storage Data Transfer between Northern America and Oceania",
        "gcs_inter_na_oceania",
    ),
    (
        "GCP Storage Data Transfer between Northern America and Latin America",
        "gcs_inter_na_latam",
    ),
    (
        "GCP Storage Data Transfer between Northern America and Middle East",
        "gcs_inter_na_me",
    ),
    ("GCP Storage Data Transfer between North America and Africa", "gcs_inter_na_af"),
    ("GCP Storage Data Transfer between Europe and Asia", "gcs_inter_eu_asia"),
    ("GCP Storage Data Transfer between Europe and Indonesia", "gcs_inter_eu_id"),
    ("GCP Storage Data Transfer between Europe and Oceania", "gcs_inter_eu_oceania"),
    (
        "GCP Storage Data Transfer between Europe and Latin America",
        "gcs_inter_eu_latam",
    ),
    ("GCP Storage Data Transfer between Europe and Middle East", "gcs_inter_eu_me"),
    ("GCP Storage Data Transfer between Europe and Africa", "gcs_inter_eu_af"),
    ("GCP Storage Data Transfer between Asia and Indonesia", "gcs_inter_asia_id"),
    ("GCP Storage Data Transfer between Asia and Oceania", "gcs_inter_asia_oceania"),
    (
        "GCP Storage Data Transfer between Asia and Latin America",
        "gcs_inter_asia_latam",
    ),
    ("GCP Storage Data Transfer between Asia and Middle East", "gcs_inter_asia_me"),
    ("GCP Storage Data Transfer between Asia and Africa", "gcs_inter_asia_af"),
    ("GCP Storage Data Transfer between Indonesia and Oceania", "gcs_inter_id_oceania"),
    (
        "GCP Storage Data Transfer between Indonesia and Latin America",
        "gcs_inter_id_latam",
    ),
    ("GCP Storage Data Transfer between Indonesia and Middle East", "gcs_inter_id_me"),
    ("GCP Storage Data Transfer between Indonesia and Africa", "gcs_inter_id_af"),
    (
        "GCP Storage Data Transfer between Oceania and Latin America",
        "gcs_inter_oceania_latam",
    ),
    (
        "GCP Storage Data Transfer between Oceania and Middle East",
        "gcs_inter_oceania_me",
    ),
    ("GCP Storage Data Transfer between Oceania and Africa", "gcs_inter_oceania_af"),
    (
        "GCP Storage Data Transfer between Latin America and Middle East",
        "gcs_inter_latam_me",
    ),
    (
        "GCP Storage Data Transfer between Latin America and Africa",
        "gcs_inter_latam_af",
    ),
    ("GCP Storage Data Transfer between Middle East and Africa", "gcs_inter_me_af"),
    (
        "Artifact Registry Network Inter Region Egress North America to North America",
        "ar_inter_region_us",
    ),
    (
        "Artifact Registry Network Inter Region Egress Europe to Europe",
        "ar_inter_region_eu",
    ),
    (
        "Artifact Registry Network Inter Region Egress AsiaPacfic to AsiaPacfic",
        "ar_inter_region_asia",
    ),
    (
        "Artifact Registry Network Inter Region Egress MiddleEast to MiddleEast",
        "ar_inter_region_me",
    ),
    (
        "Artifact Registry Network Inter Region Egress Intercontinental (Excl Oceania)",
        "ar_inter_continental",
    ),
    (
        "Artifact Registry Network Inter Region Egress "
        "Intercontinental to/from Oceania",
        "ar_inter_continental_oceania",
    ),
    (
        "Artifact Registry Network Inter Region Egress Intercontinental to/from Africa",
        "ar_inter_continental_africa",
    ),
    (
        "Artifact Registry Network Inter Region Egress "
        "Intercontinental to/from MiddleEast (Excl Oceania)",
        "ar_inter_continental_me",
    ),
]


@pytest.mark.parametrize(("sku", "kind"), DOCUMENTED_SKUS)
def test_documented_transfer_routes(sku: str, kind: str) -> None:
    """Provider descriptions resolve to their independently documented route."""
    assert transfer_kind_of(sku) == kind
    assert price_region_for(sku, "us-east1") == GLOBAL_REGION
    assert prices_sku(sku)


@pytest.mark.parametrize(
    "sku",
    [
        "Backup for GKE: Network Data Transfer GCP Inter Region "
        "between North America and Europe",
        "BigQuery: Network Data Transfer GCP Inter Region "
        "between North America and Europe",
        "Network Data Transfer GCP Inter Region between North America and Europe",
        "GCP Storage Data Transfer between Northern America and Africa",
        "Artifact Registry Network Inter Region Egress AsiaPacific to AsiaPacific",
    ],
)
def test_other_services_and_unverified_aliases_are_not_priced(sku: str) -> None:
    """Other-service and undocumented descriptions do not become transfer prices."""
    assert transfer_kind_of(sku) is None


def test_route_prices_are_isolated_and_catalog_beats_newer_export() -> None:
    """Select each route's own list price and leave missing routes unpriced."""
    eu = "GCP Storage Data Transfer between Northern America and Europe"
    oceania = "GCP Storage Data Transfer between Northern America and Oceania"
    ar = "Artifact Registry Network Inter Region Egress Intercontinental (Excl Oceania)"
    rows = [
        _row(eu, "gibibyte", "0.05", region=GLOBAL_REGION),
        _row(
            eu,
            "gibibyte",
            "0.09",
            region=GLOBAL_REGION,
            on=date(2026, 12, 14),
            source=PriceSource.BILL_EXPORT,
        ),
        _row(oceania, "gibibyte", "0.10", region=GLOBAL_REGION),
        _row(ar, "gibibyte", "0.08", region=GLOBAL_REGION),
    ]
    on = date(2026, 12, 14)
    assert transfer_rate_micros("gcs_inter_na_eu", "us-east1", rows, on) == Decimal(
        50000
    )
    assert transfer_rate_micros(
        "gcs_inter_na_oceania", "us-east1", rows, on
    ) == Decimal(100000)
    assert transfer_rate_micros(
        "ar_inter_continental", "us-east1", rows, on
    ) == Decimal(80000)
    assert transfer_rate_micros("gcs_inter_na_af", "us-east1", rows, on) is None


def test_rate_excludes_skus_classified_as_another_kind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An overlapping prefix cannot borrow a price assigned to another kind."""
    monkeypatch.setitem(
        TRANSFER_SKU, TransferKind.API_EGRESS, TransferSku(("Overlap",))
    )
    monkeypatch.setitem(
        TRANSFER_SKU,
        TransferKind.AR_INTER_REGION_EU,
        TransferSku(("Overlap Europe",), region=GLOBAL_REGION),
    )
    rows = [_row("Overlap Europe", "gibibyte", "0.07", region=GLOBAL_REGION)]
    assert (
        transfer_rate_micros(TransferKind.AR_INTER_REGION_EU, "us-east1", rows, DEC)
        is None
    )
