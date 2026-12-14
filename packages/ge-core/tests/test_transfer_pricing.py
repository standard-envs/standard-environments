"""Unit tests for per-user transfer pricing, SKU registry and sub-cent rounding."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest

from ge_core.metering.charges import transfer_charge_cents
from ge_core.metering.pricing import (
    BYTES_PER_GIB,
    GLOBAL_REGION,
    OTHER_PART,
    TRANSFER_SKU,
    PriceRow,
    TransferKind,
    is_transfer_bill_line,
    part_of,
    price_region_for,
    prices_sku,
    transfer_kind_of,
    transfer_micros,
    transfer_rate_micros,
)
from ge_core.metering.usage import PriceSource

DEC = date(2026, 12, 13)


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
    # Distinct AR source-location pricing classes match Google's actual live
    # Cloud Billing SKU descriptions without prefix shadowing.
    ar_na_sku = (
        "Artifact Registry Network Inter Region Egress North America to North America"
    )
    ar_eu_sku = "Artifact Registry Network Inter Region Egress Europe to Europe"
    ar_asia_sku = (
        "Artifact Registry Network Inter Region Egress AsiaPacfic to AsiaPacfic"
    )
    ar_me_sku = "Artifact Registry Network Inter Region Egress MiddleEast to MiddleEast"
    ar_ic_sku = (
        "Artifact Registry Network Inter Region Egress Intercontinental (Excl Oceania)"
    )
    ar_oceania_sku = (
        "Artifact Registry Network Inter Region Egress Intercontinental to/from Oceania"
    )
    ar_africa_sku = (
        "Artifact Registry Network Inter Region Egress Intercontinental to/from Africa"
    )
    ar_ic_me_sku = (
        "Artifact Registry Network Inter Region Egress Intercontinental "
        "to/from MiddleEast (Excl Oceania)"
    )
    ar_rows = [
        _row(ar_na_sku, "gibibyte", "0.01", region=GLOBAL_REGION),
        _row(ar_eu_sku, "gibibyte", "0.02", region=GLOBAL_REGION),
        _row(ar_asia_sku, "gibibyte", "0.05", region=GLOBAL_REGION),
        _row(ar_me_sku, "gibibyte", "0.08", region=GLOBAL_REGION),
        _row(ar_ic_sku, "gibibyte", "0.08", region=GLOBAL_REGION),
        _row(ar_oceania_sku, "gibibyte", "0.15", region=GLOBAL_REGION),
        _row(ar_africa_sku, "gibibyte", "0.11", region=GLOBAL_REGION),
        _row(ar_ic_me_sku, "gibibyte", "0.11", region=GLOBAL_REGION),
    ]
    for row in ar_rows:
        assert prices_sku(row.sku)
        assert price_region_for(row.sku, "europe-west1") == GLOBAL_REGION
        assert is_transfer_bill_line("Artifact Registry", row.sku)
    assert transfer_kind_of(ar_na_sku) is TransferKind.AR_INTER_REGION_US
    assert transfer_kind_of(ar_eu_sku) is TransferKind.AR_INTER_REGION_EU
    assert transfer_kind_of(ar_asia_sku) is TransferKind.AR_INTER_REGION_ASIA
    assert transfer_kind_of(ar_me_sku) is TransferKind.AR_INTER_REGION_ME
    assert transfer_kind_of(ar_ic_sku) is TransferKind.AR_INTER_CONTINENTAL
    assert transfer_kind_of(ar_oceania_sku) is TransferKind.AR_INTER_CONTINENTAL_OCEANIA
    assert transfer_kind_of(ar_africa_sku) is TransferKind.AR_INTER_CONTINENTAL_AFRICA
    assert transfer_kind_of(ar_ic_me_sku) is TransferKind.AR_INTER_CONTINENTAL_ME
    assert transfer_rate_micros(
        TransferKind.AR_INTER_REGION_US, "us-east1", ar_rows, DEC
    ) == Decimal("10000")
    assert transfer_rate_micros(
        TransferKind.AR_INTER_REGION_EU, "europe-west1", ar_rows, DEC
    ) == Decimal("20000")
    assert transfer_rate_micros(
        TransferKind.AR_INTER_REGION_ASIA, "asia-east1", ar_rows, DEC
    ) == Decimal("50000")
    assert transfer_rate_micros(
        TransferKind.AR_INTER_REGION_ME, "me-west1", ar_rows, DEC
    ) == Decimal("80000")
    assert transfer_rate_micros(
        TransferKind.AR_INTER_CONTINENTAL, "europe-west1", ar_rows, DEC
    ) == Decimal("80000")
    assert transfer_rate_micros(
        TransferKind.AR_INTER_CONTINENTAL_OCEANIA,
        "australia-southeast1",
        ar_rows,
        DEC,
    ) == Decimal("150000")
    assert transfer_rate_micros(
        TransferKind.AR_INTER_CONTINENTAL_AFRICA, "africa-south1", ar_rows, DEC
    ) == Decimal("110000")
    assert transfer_rate_micros(
        TransferKind.AR_INTER_CONTINENTAL_ME, "me-west1", ar_rows, DEC
    ) == Decimal("110000")

    # Documented Google Cloud Storage Billing Catalog SKU descriptions
    # (`https://cloud.google.com/skus/sku-groups/cloud-storage` +
    # `https://cloud.google.com/storage/pricing-announce`): 1:1 per route with
    # zero prefix shadowing between differently-priced pairs.
    documented_gcs_skus: list[tuple[str, TransferKind]] = [
        (
            "Network Data Transfer GCP Inter Region within North America",
            TransferKind.GCS_INTER_REGION_NA,
        ),
        (
            "Network Data Transfer GCP Inter Region within Northern America",
            TransferKind.GCS_INTER_REGION_NA,
        ),  # 8878-37D4-D2AC
        (
            "Network Data Transfer GCP Multi-region within Northern America",
            TransferKind.GCS_INTER_REGION_NA,
        ),  # 3C8A-99C5-F47B
        (
            "Network Data Transfer GCP Inter Region within Europe",
            TransferKind.GCS_INTER_REGION_EU,
        ),  # 68F8-91DC-CFA9
        (
            "Network Data Transfer GCP Multi-region within Europe",
            TransferKind.GCS_INTER_REGION_EU,
        ),  # D46A-868A-BBF7
        (
            "Network Data Transfer GCP Inter Region within Asia",
            TransferKind.GCS_INTER_REGION_ASIA,
        ),  # A115-9CB2-F553
        (
            "Network Data Transfer GCP Multi-region within Asia",
            TransferKind.GCS_INTER_REGION_ASIA,
        ),  # 990F-BF38-8D3C
        (
            "Network Data Transfer GCP Inter Region within Oceania",
            TransferKind.GCS_INTER_REGION_OCEANIA,
        ),  # 3DCF-1741-642F
        (
            "Network Data Transfer GCP Inter Region within Latin America",
            TransferKind.GCS_INTER_REGION_LATAM,
        ),  # F3A4-ED7C-EF4B
        (
            "Network Data Transfer GCP Inter Region within Middle East",
            TransferKind.GCS_INTER_REGION_ME,
        ),
        (
            "Network Data Transfer GCP Inter Region between North America and Europe",
            TransferKind.GCS_INTER_NA_EU,
        ),
        (
            "GCP Storage Data Transfer between Northern America and Europe",
            TransferKind.GCS_INTER_NA_EU,
        ),  # C7FF-4F9E-C0DB
        (
            "Network Data Transfer GCP Inter Region between North America and Asia",
            TransferKind.GCS_INTER_NA_ASIA,
        ),
        (
            "GCP Storage Data Transfer between Northern America and Asia",
            TransferKind.GCS_INTER_NA_ASIA,
        ),  # 6B37-399C-BF69
        (
            "Network Data Transfer GCP Inter Region between "
            "North America and Indonesia",
            TransferKind.GCS_INTER_NA_ID,
        ),
        (
            "GCP Storage Data Transfer between Europe and Asia",
            TransferKind.GCS_INTER_EU_ASIA,
        ),  # EF0A-B3BA-32CA
        (
            "GCP Storage Data Transfer between Northern America and Oceania",
            TransferKind.GCS_INTER_NA_OCEANIA,
        ),  # 27F0-D54C-619A
        (
            "GCP Storage Data Transfer between Northern America and Latin America",
            TransferKind.GCS_INTER_NA_LATAM,
        ),  # BB86-91E8-5450
        (
            "Network Data Transfer GCP Inter Region between Middle East and Africa",
            TransferKind.GCS_INTER_ME_AF,
        ),
    ]
    for sku, want_kind in documented_gcs_skus:
        assert prices_sku(sku), sku
        assert transfer_kind_of(sku) is want_kind, sku
        assert price_region_for(sku, "europe-west4") == GLOBAL_REGION, sku
        assert is_transfer_bill_line("Cloud Storage", sku), sku

    # With BOTH NA/EU ($0.05) and NA/Asia ($0.08) rows present, each route
    # resolves its own exact price (never overcharging Europe/US at $0.08).
    gcs_rows = [
        _row(
            "Network Data Transfer GCP Inter Region within Northern America",
            "gibibyte",
            "0.02",
            region=GLOBAL_REGION,
        ),
        _row(
            "Network Data Transfer GCP Inter Region within Europe",
            "gibibyte",
            "0.02",
            region=GLOBAL_REGION,
        ),
        _row(
            "Network Data Transfer GCP Inter Region within Asia",
            "gibibyte",
            "0.08",
            region=GLOBAL_REGION,
        ),
        _row(
            "GCP Storage Data Transfer between Northern America and Asia",
            "gibibyte",
            "0.08",
            region=GLOBAL_REGION,
        ),
        _row(
            "GCP Storage Data Transfer between Northern America and Europe",
            "gibibyte",
            "0.05",
            region=GLOBAL_REGION,
        ),
        _row(
            "Network Data Transfer GCP Inter Region between North America and Oceania",
            "gibibyte",
            "0.10",
            region=GLOBAL_REGION,
        ),
        _row(
            "Network Data Transfer GCP Inter Region within Latin America",
            "gibibyte",
            "0.14",
            region=GLOBAL_REGION,
        ),
    ]
    assert transfer_rate_micros(
        TransferKind.GCS_INTER_REGION_NA, "us-east1", gcs_rows, DEC
    ) == Decimal("20000")
    assert transfer_rate_micros(
        TransferKind.GCS_INTER_REGION_EU, "eu", gcs_rows, DEC
    ) == Decimal("20000")
    assert transfer_rate_micros(
        TransferKind.GCS_INTER_REGION_EU, "europe-west4", gcs_rows, DEC
    ) == Decimal("20000")
    assert transfer_rate_micros(
        TransferKind.GCS_INTER_REGION_ASIA, "asia-east1", gcs_rows, DEC
    ) == Decimal("80000")
    assert transfer_rate_micros(
        TransferKind.GCS_INTER_NA_EU, "eu", gcs_rows, DEC
    ) == Decimal("50000")
    assert transfer_rate_micros(
        TransferKind.GCS_INTER_NA_ASIA, "asia-east1", gcs_rows, DEC
    ) == Decimal("80000")
    assert transfer_rate_micros(
        TransferKind.GCS_INTER_NA_OCEANIA, "australia-southeast1", gcs_rows, DEC
    ) == Decimal("100000")
    assert transfer_rate_micros(
        TransferKind.GCS_INTER_REGION_LATAM, "southamerica-east1", gcs_rows, DEC
    ) == Decimal("140000")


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
