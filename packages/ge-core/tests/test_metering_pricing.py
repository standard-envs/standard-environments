"""Estimates price each part of an attempt at the bill's own unit prices."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from uuid import uuid4

from ge_core.metering.pricing import AttemptShape, PriceRow, estimate, learned_price

AUG, OCT = date(2026, 8, 1), date(2026, 10, 1)


def _row(sku: str, unit: str, price: str, region="us-east1", on=AUG) -> PriceRow:  # noqa: ANN001
    """A learned price row, as the 2026-10-18 export probe shows it."""
    return PriceRow(uuid4(), sku, region, unit, Decimal(price), on)


PRICES = [
    _row("N2 Instance Core running in Americas", "hour", "0.03161"),
    _row("N2 Instance Ram running in Americas", "gibibyte hour", "0.004237"),
    _row("Balanced PD Capacity", "gibibyte month", "0.09999"),
    _row("Jobs CPU in us-east1", "second", "0.000018"),
    _row("Jobs Memory in us-east1", "gibibyte second", "0.000002"),
    _row("N2 Instance Core running in Virginia", "hour", "0.03561", "us-east4"),
]


def _batch(**kw) -> AttemptShape:  # noqa: ANN003
    """An n2-standard-4 STANDARD attempt in us-east1 with a 50 GiB disk."""
    fields = {
        "lane": "gcpbatch",
        "machine_type": "n2-standard-4",
        "region": "us-east1",
        "provisioning_model": "STANDARD",
        "vcpus": Decimal(4),
        "memory_mib": 16384,
        "boot_disk_gib": 50,
    } | kw
    return AttemptShape(**fields)


def test_a_batch_attempt_prices_cores_ram_and_disk() -> None:
    """2 hours: 4 x 2 x 0.03161 + 16 x 2 x 0.004237 + 50 x 2/730 x 0.09999."""
    found = estimate(_batch(), Decimal(7200), PRICES, OCT)
    expected = (
        Decimal(4) * 2 * Decimal("0.03161")
        + Decimal(16) * 2 * Decimal("0.004237")
        + Decimal(50) * Decimal(2) / 730 * Decimal("0.09999")
    )
    assert found is not None
    assert found.cents == int((expected * 100).quantize(Decimal(1)))
    assert len(found.price_ids) == 3


def test_the_price_in_effect_at_the_start_is_used() -> None:
    """A later price row does not reprice an attempt that started before it."""
    raised = [
        *PRICES,
        _row("N2 Instance Core running in Americas", "hour", "1", on=OCT),
    ]
    before = estimate(
        _batch(boot_disk_gib=None), Decimal(3600), raised, date(2026, 9, 1)
    )
    after = estimate(_batch(boot_disk_gib=None), Decimal(3600), raised, OCT)
    assert before is not None and after is not None
    assert after.cents > before.cents


def test_a_shape_with_no_price_row_is_unpriced() -> None:
    """A family with no SKU row, or a region with none, gives no estimate."""
    assert (
        estimate(_batch(machine_type="z9-standard-4"), Decimal(60), PRICES, OCT) is None
    )
    assert estimate(_batch(region="europe-west1"), Decimal(60), PRICES, OCT) is None


def test_a_gpu_attempt_needs_its_gpu_row() -> None:
    """A GPU part is priced from its own SKU; with no row the attempt is unpriced."""
    gpu = _batch(gpu_type="L4", gpu_count=1)
    assert estimate(gpu, Decimal(3600), PRICES, OCT) is None
    priced = [*PRICES, _row("Nvidia L4 GPU running in Americas", "hour", "0.56")]
    with_gpu = estimate(gpu, Decimal(3600), priced, OCT)
    without = estimate(_batch(), Decimal(3600), PRICES, OCT)
    assert with_gpu is not None and without is not None
    assert with_gpu.cents - without.cents == 56


def test_a_cloud_run_execution_prices_cpu_and_memory_seconds() -> None:
    """Covers AE4: 2 vCPU and 8 GiB for 600 s at the Jobs SKUs."""
    shape = AttemptShape(
        lane="cloudrun",
        machine_type=None,
        region="us-east1",
        provisioning_model="STANDARD",
        vcpus=Decimal(2),
        memory_mib=8192,
    )
    found = estimate(shape, Decimal(600), PRICES, OCT)
    assert found is not None
    assert found.cents == 3  # 2 x 600 x 0.000018 + 8 x 600 x 0.000002 = $0.0312


def test_learned_prices_absorb_the_exports_rounding() -> None:
    """Two windows of one unchanged SKU learn the same row ($0.031611 vs $0.031609)."""
    first = learned_price(Decimal("113.68"), Decimal("3596.2"))
    second = learned_price(Decimal("0.05"), Decimal("1.5818"))
    assert first == second == Decimal("0.03161")


def test_only_skus_an_estimate_prices_are_learned() -> None:
    """Network egress is not a part of any attempt's shape; cores and Spot RAM are."""
    from ge_core.metering.pricing import prices_sku

    assert prices_sku("N2 Instance Core running in Americas")
    assert prices_sku("Spot Preemptible N2 Custom Instance Ram running in Virginia")
    assert prices_sku("Jobs CPU in us-east1")
    assert not prices_sku(
        "Network Internet Data Transfer Out from Americas to Americas"
    )


def test_a_rounding_flip_is_the_same_price() -> None:
    """The measured $0.03160 / $0.03161 alternation is one price; a 1% move is not."""
    from ge_core.metering.pricing import same_price

    assert same_price(Decimal("0.03160"), Decimal("0.03161"))
    assert not same_price(Decimal("0.03193"), Decimal("0.03161"))


def test_every_part_an_estimate_asks_for_is_a_learned_sku() -> None:
    """Review: `_parts` and `prices_sku` read one set of names, so they cannot drift."""
    from ge_core.metering.pricing import FAMILY_SKU, GPU_SKU, _parts, prices_sku

    shapes = [
        _batch(machine_type=f"{family}-standard-4", provisioning_model=model, **gpu)
        for family in FAMILY_SKU
        for model in ("STANDARD", "SPOT")
        for gpu in ({}, *({"gpu_type": t, "gpu_count": 1} for t in GPU_SKU))
    ]
    shapes.append(_batch(lane="cloudrun", machine_type=None))
    for shape in shapes:
        for part in _parts(shape) or []:
            assert prices_sku(f"{part.sku} Americas"), part.sku
