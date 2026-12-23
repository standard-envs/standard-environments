"""Estimates price each part of an attempt at the bill's own unit prices."""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest

from ge_core.metering.pricing import (
    CPU_PART,
    AttemptShape,
    PriceRow,
    estimate,
    estimate_from_rate,
    learned_price,
    part_uses,
)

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
    """Priced compute and transfer SKUs are learned; storage snapshots are not."""
    from ge_core.metering.pricing import prices_sku

    assert prices_sku("N2 Instance Core running in Americas")
    assert prices_sku("Spot Preemptible N2 Custom Instance Ram running in Virginia")
    assert prices_sku("Jobs CPU in us-east1")
    assert prices_sku("Network Internet Data Transfer Out from Americas to Americas")
    assert not prices_sku("Storage PD Snapshot")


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


def test_the_gpu_shapes_the_platform_places_are_priced() -> None:
    """PR 1048 review: T4 on n1 and Spot L4 on g2, at the catalog's own SKU names
    (probe `2026-10-18-gpu-family-skus.txt`), including Spot GPUs' "attached to"."""
    from ge_core.metering.shapes import machine_shape

    rows = [
        _row("N1 Predefined Instance Core running in Americas", "hour", "0.03"),
        _row(
            "N1 Predefined Instance Ram running in Americas", "gibibyte hour", "0.004"
        ),
        _row("Nvidia Tesla T4 GPU running in Americas", "hour", "0.35"),
        _row("Spot Preemptible G2 Instance Core running in Americas", "hour", "0.01"),
        _row(
            "Spot Preemptible G2 Instance Ram running in Americas",
            "gibibyte hour",
            "0.001",
        ),
        _row(
            "Nvidia L4 GPU attached to Spot Preemptible VMs running in Americas",
            "hour",
            "0.20",
        ),
    ]
    n1 = machine_shape("n1-standard-4")
    g2 = machine_shape("g2-standard-4")
    assert n1 is not None and (n1.vcpus, n1.memory_mib) == (4, 15360)
    assert g2 is not None and (g2.vcpus, g2.memory_mib) == (4, 16384)
    t4 = _batch(
        machine_type="n1-standard-4+nvidia-tesla-t4:1",
        memory_mib=15360,
        boot_disk_gib=None,
        gpu_type="T4",
        gpu_count=1,
    )
    l4 = _batch(
        machine_type="g2-standard-4",
        provisioning_model="SPOT",
        boot_disk_gib=None,
        gpu_type="L4",
        gpu_count=1,
    )
    t4_found = estimate(t4, Decimal(3600), rows, OCT)
    l4_found = estimate(l4, Decimal(3600), rows, OCT)
    assert t4_found is not None and t4_found.cents == 53  # 0.12 + 0.06 + 0.35
    assert l4_found is not None and l4_found.cents == 26  # 0.04 + 0.016 + 0.20


def test_spot_gpu_skus_are_learned() -> None:
    """Spot GPUs are billed as "<gpu> attached to Spot Preemptible VMs running in"."""
    from ge_core.metering.pricing import prices_sku

    assert prices_sku(
        "Nvidia L4 GPU attached to Spot Preemptible VMs running in Americas"
    )
    assert prices_sku("N1 Predefined Instance Core running in Virginia")
    assert prices_sku("Nvidia Tesla A100 80GB GPU running in Americas")


def test_two_prices_learned_for_one_day_resolve_to_the_later() -> None:
    """PR 1049 review: a second window can learn a new price for a day already priced;
    rows come oldest recorded first, and the later one wins the tie."""
    rows = [
        _row("N2 Instance Core running in Americas", "hour", "0.03161"),
        _row("N2 Instance Ram running in Americas", "gibibyte hour", "0.004237"),
        _row("N2 Instance Core running in Americas", "hour", "0.04"),
    ]
    found = estimate(_batch(boot_disk_gib=None), Decimal(3600), rows, OCT)
    assert found is not None and found.cents == 23  # 4 x 0.04 + 16 x 0.004237


def test_each_bill_sku_names_its_part() -> None:
    """GPU lines name their model, so a GPU charge reads as GPU; the rest are cpu,
    memory, disk or other, from the same SKU names the estimates price."""
    from ge_core.metering.pricing import part_of

    assert {
        sku: part_of(sku)
        for sku in (
            "N2 Instance Core running in Americas",
            "G2 Instance Ram running in Americas",
            "Spot Preemptible G2 Instance Core running in Americas",
            "Nvidia L4 GPU running in Americas",
            "Nvidia L4 GPU attached to Spot Preemptible VMs running in Americas",
            "Nvidia Tesla A100 80GB GPU running in Americas",
            "Balanced PD Capacity",
            "Jobs CPU in us-east1",
            "Jobs Memory in us-east1",
            "Network Internet Egress from Americas to Americas",
        )
    } == {
        "N2 Instance Core running in Americas": "cpu",
        "G2 Instance Ram running in Americas": "memory",
        "Spot Preemptible G2 Instance Core running in Americas": "cpu",
        "Nvidia L4 GPU running in Americas": "gpu:Nvidia L4 GPU",
        "Nvidia L4 GPU attached to Spot Preemptible VMs running in Americas": (
            "gpu:Nvidia L4 GPU"
        ),
        "Nvidia Tesla A100 80GB GPU running in Americas": (
            "gpu:Nvidia Tesla A100 80GB GPU"
        ),
        "Balanced PD Capacity": "disk",
        "Jobs CPU in us-east1": "cpu",
        "Jobs Memory in us-east1": "memory",
        "Network Internet Egress from Americas to Americas": "other",
    }


def test_an_a2_ultragpu_attempt_prices_cores_ram_and_the_80gb_gpu() -> None:
    """170 GiB and 12 vCPUs, priced as A2 core, A2 RAM and the A100 80GB GPU."""
    from ge_core.gcp_batch.machine_types import MachineShape, machine_shape

    assert machine_shape("a2-ultragpu-1g") == MachineShape(12, 170 * 1024)
    assert machine_shape("a2-ultragpu-8g") == MachineShape(96, 8 * 170 * 1024)
    rows = [
        *PRICES,
        _row("A2 Instance Core running in Americas", "hour", "0.10"),
        _row("A2 Instance Ram running in Americas", "gibibyte hour", "0.01"),
        _row("Nvidia Tesla A100 80GB GPU running in Americas", "hour", "2.00"),
    ]
    shape = _batch(
        machine_type="a2-ultragpu-1g",
        vcpus=Decimal(12),
        memory_mib=170 * 1024,
        boot_disk_gib=None,
        gpu_type="A100-80GB",
        gpu_count=1,
    )
    found = estimate(shape, Decimal(3600), rows, OCT)
    assert found is not None and found.cents == 490  # 1.20 + 1.70 + 2.00


def test_an_a2_highgpu_attempt_prices_cores_ram_and_the_a100_gpu() -> None:
    """85 GiB and 12 vCPUs, priced as A2 core, A2 RAM and the A100 (40GB) GPU."""
    from ge_core.gcp_batch.gpus import gpu_of
    from ge_core.gcp_batch.machine_types import machine_shape

    size, gpu = machine_shape("a2-highgpu-1g"), gpu_of("a2-highgpu-1g")
    assert size is not None and gpu is not None
    rows = [
        *PRICES,
        _row("A2 Instance Core running in Americas", "hour", "0.10"),
        _row("A2 Instance Ram running in Americas", "gibibyte hour", "0.01"),
        _row("Nvidia Tesla A100 80GB GPU running in Americas", "hour", "2.00"),
        _row("Nvidia Tesla A100 GPU running in Americas", "hour", "1.50"),
    ]
    shape = _batch(
        machine_type="a2-highgpu-1g",
        vcpus=Decimal(size.vcpus),
        memory_mib=size.memory_mib,
        boot_disk_gib=None,
        gpu_type=gpu.gpu_type,
        gpu_count=gpu.gpus,
    )
    found = estimate(shape, Decimal(3600), rows, OCT)
    assert found is not None and found.cents == 355  # 1.20 + 0.85 + 1.50


def test_a100_80gb_offering_names_the_priced_sku() -> None:
    """The A2 shape's gpu_type is the GPU_SKU key, so the bill line is that GPU."""
    from ge_core.gcp_batch.gpus import gpu_of
    from ge_core.metering.pricing import GPU_SKU, part_of, part_uses

    gpu = gpu_of("a2-ultragpu-1g")
    assert gpu is not None and gpu.gpu_type == "A100-80GB"
    model = GPU_SKU[gpu.gpu_type]
    assert model == "Nvidia Tesla A100 80GB GPU"
    shape = _batch(
        machine_type="a2-ultragpu-1g",
        vcpus=Decimal(12),
        gpu_type=gpu.gpu_type,
        gpu_count=gpu.gpus,
    )
    assert part_uses(shape)[f"gpu:{model}"] == Decimal(gpu.gpus)
    assert part_of(f"{model} running in Americas") == f"gpu:{model}"


def test_an_attempt_uses_each_part_it_ran_on() -> None:
    """Per second: its vCPUs, GiB of RAM, disk GiB, GPUs by model and one address."""
    from ge_core.metering.pricing import part_uses

    shape = _batch(machine_type="g2-standard-4", gpu_type="L4", gpu_count=1)
    assert part_uses(shape) == {
        "cpu": Decimal(4),
        "memory": Decimal(16),
        "disk": Decimal(50),
        "address": Decimal(1),
        "gpu:Nvidia L4 GPU": Decimal(1),
    }


def test_a_vm_uses_one_address_whatever_its_size_and_cloud_run_none() -> None:
    """A small and a large VM each hold one address; Cloud Run executions hold none."""
    from ge_core.metering.pricing import part_uses

    small = part_uses(_batch())
    large = part_uses(_batch(vcpus=Decimal(32), memory_mib=131072))
    cloud_run = part_uses(_batch(lane="cloudrun", machine_type=None))
    assert small["address"] == large["address"] == Decimal(1)
    assert "address" not in cloud_run


def test_compute_engine_minimum_bills_60s_and_matches_rate_micros() -> None:
    """59 s bills 60 s on Compute Engine; 0 s stays 0; Cloud Run bills exact seconds."""
    from ge_core.metering.pricing import (
        SERVICE_MINIMUM_SECONDS,
        billable_seconds,
        estimate_from_rate,
        rate_micros,
    )

    assert SERVICE_MINIMUM_SECONDS["Compute Engine"] == Decimal(60)
    assert SERVICE_MINIMUM_SECONDS["Cloud Run"] == Decimal(0)
    assert billable_seconds("gcpbatch", Decimal(59)) == Decimal(60)
    assert billable_seconds("gcpbatch", Decimal(61)) == Decimal(61)
    assert billable_seconds("gcpbatch", Decimal(0)) == Decimal(0)
    assert billable_seconds("cloudrun", Decimal(59)) == Decimal(59)
    assert billable_seconds("cloudrun", Decimal(0)) == Decimal(0)

    shape = _batch()
    rate = rate_micros(shape, PRICES, OCT)
    assert rate is not None
    expected_rate = (
        Decimal(4) * Decimal("0.03161") * Decimal(1_000_000) / Decimal(3600)
        + Decimal(16) * Decimal("0.004237") * Decimal(1_000_000) / Decimal(3600)
        + Decimal(50) * Decimal("0.09999") * Decimal(1_000_000) / Decimal(730 * 3600)
    )
    assert rate == expected_rate
    # At $36/hr (10,000 µ$/s), 30 s is 30 c without minimum and 60 c with 60 s minimum.
    gpu_prices = [*PRICES, _row("Nvidia L4 GPU running in Americas", "hour", "36")]
    gpu_shape = _batch(boot_disk_gib=None, gpu_type="L4", gpu_count=1)
    gpu_rate = rate_micros(gpu_shape, gpu_prices, OCT)
    short = estimate(gpu_shape, Decimal(30), gpu_prices, OCT)
    minute = estimate(gpu_shape, Decimal(60), gpu_prices, OCT)
    zero = estimate(gpu_shape, Decimal(0), gpu_prices, OCT)
    assert gpu_rate is not None and short is not None
    assert minute is not None and zero is not None
    assert short.cents == minute.cents == 60
    assert zero.cents == 0
    assert estimate_from_rate(gpu_shape.lane, gpu_rate, Decimal(30)) == 60
    assert estimate_from_rate(shape.lane, rate, Decimal(7200)) == 40
    assert estimate_from_rate(shape.lane, rate, Decimal(0)) == 0

    cloudrun = AttemptShape(
        lane="cloudrun",
        machine_type=None,
        region="us-east1",
        provisioning_model="STANDARD",
        vcpus=Decimal(2),
        memory_mib=8192,
    )
    cr_rate = rate_micros(cloudrun, PRICES, OCT)
    assert cr_rate == Decimal(2) * Decimal(18) + Decimal(8) * Decimal(2)
    # 52 µ$/s * 600 s = 31,200 µ$ = 3.12 cents -> 3 cents.
    assert estimate_from_rate(cloudrun.lane, cr_rate, Decimal(600)) == 3
    # 10,000 µ$/s * 59 s = 59 cents on Cloud Run (no 60 s minimum).
    assert estimate_from_rate(cloudrun.lane, Decimal(10_000), Decimal(59)) == 59


def test_rate_micros_returns_none_when_any_part_is_unpriced() -> None:
    """Missing family, region or GPU row yields None so attempts stay unpriced."""
    from ge_core.metering.pricing import rate_micros

    assert rate_micros(_batch(machine_type="z9-standard-4"), PRICES, OCT) is None
    assert rate_micros(_batch(region="europe-west1"), PRICES, OCT) is None
    assert rate_micros(_batch(gpu_type="L4", gpu_count=1), PRICES, OCT) is None


def test_rate_micros_uses_prices_in_effect_at_launch_date() -> None:
    """A newer price row does not change an earlier launch's rate."""
    from ge_core.metering.pricing import rate_micros

    raised = [
        *PRICES,
        _row("N2 Instance Core running in Americas", "hour", "1", on=OCT),
    ]
    before = rate_micros(_batch(boot_disk_gib=None), raised, date(2026, 9, 1))
    after = rate_micros(_batch(boot_disk_gib=None), raised, OCT)
    assert before is not None and after is not None
    assert after > before


def test_half_cent_boundaries_survive_repeating_per_second_rates() -> None:
    """Repeating per-second rates preserve exact half-up rounding at half-cent edges."""
    from ge_core.metering.pricing import estimate_from_rate, rate_micros

    spot_g2 = _batch(
        machine_type="g2-standard-4",
        provisioning_model="SPOT",
        boot_disk_gib=None,
    )
    # 4 * $0.01/h + 16 * $0.001/h = $0.056/h -> 140/9 µ$/s; 2,250 s = 3.5 c -> 4 c.
    rows = [
        _row("Spot Preemptible G2 Instance Core running in Americas", "hour", "0.01"),
        _row(
            "Spot Preemptible G2 Instance Ram running in Americas",
            "gibibyte hour",
            "0.001",
        ),
    ]
    rate = rate_micros(spot_g2, rows, OCT)
    found = estimate(spot_g2, Decimal(2250), rows, OCT)
    assert rate is not None and found is not None
    assert found.cents == 4
    assert estimate_from_rate(spot_g2.lane, rate, Decimal(2250)) == 4

    # 4 * $0.001/h + 16 * $0.00025/h = $0.008/h -> 20/9 µ$/s (rounds down at 28 digits).
    # 2,250 s = 0.5 c exact -> 1 c; 2,249 s = 0.49977... c -> 0 c.
    down_rows = [
        _row("Spot Preemptible G2 Instance Core running in Americas", "hour", "0.001"),
        _row(
            "Spot Preemptible G2 Instance Ram running in Americas",
            "gibibyte hour",
            "0.00025",
        ),
    ]
    down_rate = rate_micros(spot_g2, down_rows, OCT)
    down_half = estimate(spot_g2, Decimal(2250), down_rows, OCT)
    down_below = estimate(spot_g2, Decimal(2249), down_rows, OCT)
    assert down_rate is not None and down_half is not None and down_below is not None
    assert down_half.cents == 1
    assert estimate_from_rate(spot_g2.lane, down_rate, Decimal(2250)) == 1
    assert down_below.cents == 0
    assert estimate_from_rate(spot_g2.lane, down_rate, Decimal(2249)) == 0
    # Exact non-repeating half-cent (0.5 c -> 1 c; half-even would yield 0 c),
    # while 1e-13 cents below half-cent stays 0 c (not promoted across the tie).
    assert estimate_from_rate("cloudrun", Decimal(5_000), Decimal(1)) == 1
    assert estimate_from_rate("cloudrun", Decimal("4999.999999999"), Decimal(1)) == 0


def test_price_source_precedence_prefers_catalog_and_falls_back_to_bill_export() -> (
    None
):
    """List-price rows win over newer bill-learned rows; the bill fills unseen SKUs."""
    from ge_core.metering.pricing import PRICE_SOURCE_PRECEDENCE, rate_micros
    from ge_core.metering.usage import PriceSource

    assert PRICE_SOURCE_PRECEDENCE == (PriceSource.CATALOG, PriceSource.BILL_EXPORT)
    dec = date(2026, 12, 1)
    rows = [
        # Core & RAM exist in both sources: catalog ($0.72/$0.072 -> 1,120 µ$/s)
        # must win over newer bill_export rows ($0.36/$0.036 -> 560 µ$/s).
        PriceRow(
            uuid4(),
            "N2 Instance Core running in Americas",
            "us-east1",
            "hour",
            Decimal("0.36"),
            dec,
            PriceSource.BILL_EXPORT,
        ),
        PriceRow(
            uuid4(),
            "N2 Instance Ram running in Americas",
            "us-east1",
            "gibibyte hour",
            Decimal("0.036"),
            dec,
            PriceSource.BILL_EXPORT,
        ),
        PriceRow(
            uuid4(),
            "N2 Instance Core running in Americas",
            "us-east1",
            "hour",
            Decimal("0.72"),
            AUG,
            PriceSource.CATALOG,
        ),
        PriceRow(
            uuid4(),
            "N2 Instance Ram running in Americas",
            "us-east1",
            "gibibyte hour",
            Decimal("0.072"),
            AUG,
            PriceSource.CATALOG,
        ),
        # GPU SKU exists only in the bill ($36/h -> 10,000 µ$/s): the bill fills it.
        PriceRow(
            uuid4(),
            "Nvidia L4 GPU running in Americas",
            "us-east1",
            "hour",
            Decimal("36"),
            dec,
            PriceSource.BILL_EXPORT,
        ),
    ]
    host_only = rate_micros(_batch(boot_disk_gib=None), rows, dec)
    assert host_only == Decimal("1120")
    with_unseen_gpu = rate_micros(
        _batch(boot_disk_gib=None, gpu_type="L4", gpu_count=1), rows, dec
    )
    assert with_unseen_gpu == Decimal("11120")


ADDRESS_ROW = _row("External IP Charge on a Standard VM", "hour", "0.005", "global")
SPOT_ADDRESS_ROW = _row(
    "External IP Charge on a Spot Preemptible VM", "hour", "0.0025", "global"
)
SPOT_PRICES = [
    _row("Spot Preemptible N2 Instance Core running in Americas", "hour", "0.01"),
    _row(
        "Spot Preemptible N2 Instance Ram running in Americas",
        "gibibyte hour",
        "0.001",
    ),
]


def test_a_public_address_adds_its_hourly_price_to_the_rate() -> None:
    """A VM launched with an address costs $0.005 an hour more; one without does not."""
    from ge_core.metering.pricing import rate_micros

    plain = _batch(boot_disk_gib=None)
    held = _batch(boot_disk_gib=None, external_ip=True)
    base = rate_micros(plain, PRICES, OCT)
    with_address = rate_micros(held, [*PRICES, ADDRESS_ROW], OCT)
    assert base is not None and with_address is not None
    assert abs(with_address - base - Decimal(5000) / 3600) < Decimal("1e-20")
    assert rate_micros(plain, [*PRICES, ADDRESS_ROW], OCT) == base


def test_a_spot_vm_takes_the_spot_address_price() -> None:
    """A Spot VM pays the Spot SKU's $0.0025 an hour, never the standard $0.005."""
    from ge_core.metering.pricing import rate_micros

    spot = _batch(provisioning_model="SPOT", boot_disk_gib=None, external_ip=True)
    unaddressed = _batch(provisioning_model="SPOT", boot_disk_gib=None)
    base = rate_micros(unaddressed, SPOT_PRICES, OCT)
    both = rate_micros(spot, [*SPOT_PRICES, ADDRESS_ROW, SPOT_ADDRESS_ROW], OCT)
    only_standard = rate_micros(spot, [*SPOT_PRICES, ADDRESS_ROW], OCT)
    assert base is not None and both is not None
    assert abs(both - base - Decimal(2500) / 3600) < Decimal("1e-20")
    assert only_standard == base


def test_a_missing_address_price_leaves_the_run_priced() -> None:
    """The address is the one optional part: with no row the run prices without it."""
    held = estimate(_batch(external_ip=True), Decimal(3600), PRICES, OCT)
    plain = estimate(_batch(), Decimal(3600), PRICES, OCT)
    assert held is not None and plain is not None
    assert held == plain


def test_a_missing_price_for_any_other_part_leaves_the_run_unpriced() -> None:
    """Cores, RAM, disk and GPU stay required, address row or not."""
    shape = _batch(external_ip=True, gpu_type="L4", gpu_count=1)
    rows = [
        *PRICES,
        _row("Nvidia L4 GPU running in Americas", "hour", "0.56"),
        ADDRESS_ROW,
    ]
    assert estimate(shape, Decimal(3600), rows, OCT) is not None
    for part in ("N2 Instance Core", "N2 Instance Ram", "Balanced PD", "Nvidia L4"):
        kept = [row for row in rows if not row.sku.startswith(part)]
        assert estimate(shape, Decimal(3600), kept, OCT) is None, part


def test_a_global_row_prices_only_the_address() -> None:
    """A `global` row prices the public address and never a core, RAM, disk or GPU."""
    shape = _batch(external_ip=True, gpu_type="L4", gpu_count=1)
    rows = [
        *PRICES,
        _row("Nvidia L4 GPU running in Americas", "hour", "0.56"),
        ADDRESS_ROW,
    ]
    for part in ("N2 Instance Core", "N2 Instance Ram", "Balanced PD", "Nvidia L4"):
        moved = [
            replace(row, region="global") if row.sku.startswith(part) else row
            for row in rows
        ]
        assert estimate(shape, Decimal(3600), moved, OCT) is None, part


def test_the_address_skus_are_learned_and_named_as_a_part() -> None:
    """The sync and the bill learn the address SKUs, which name the part `address`."""
    from ge_core.metering.pricing import _parts, part_of, prices_sku

    for sku in (ADDRESS_ROW.sku, SPOT_ADDRESS_ROW.sku):
        assert part_of(sku) == "address"
        assert prices_sku(sku)
    for model in ("STANDARD", "SPOT"):
        parts = _parts(_batch(provisioning_model=model, external_ip=True)) or []
        assert prices_sku(parts[-1].sku)
        assert part_of(parts[-1].sku) == "address"
    assert not any(part_of(part.sku) == "address" for part in _parts(_batch()) or [])


@pytest.mark.parametrize(
    ("lane", "rate", "seconds", "expected"),
    [
        ("cloudrun", Decimal(10**12), Decimal(1), 100_000_000),
        ("gcpbatch", Decimal(10**12), Decimal(1), 6_000_000_000),
        ("cloudrun", Decimal(10**24), Decimal(1), 10**20),
        (
            "cloudrun",
            Decimal(5000) / Decimal(60),
            Decimal(600_000_000_000),
            5_000_000_000,
        ),
    ],
)
def test_estimate_from_rate_handles_large_charges_without_precision_overflow(
    lane: str, rate: Decimal, seconds: Decimal, expected: int
) -> None:
    """`estimate_from_rate` rounds charges >= 10**12 micros ($1M) without overflow."""
    assert estimate_from_rate(lane, rate, seconds) == expected


E2_CUSTOM = [
    _row("E2 Custom Instance Core running in Americas", "hour", "0.04"),
    _row("E2 Custom Instance Ram running in Americas", "gibibyte hour", "0.004"),
]


@pytest.mark.parametrize("passed", [Decimal(2), Decimal(1)])
@pytest.mark.parametrize(
    ("name", "billed", "cents"),
    [
        ("e2-custom-micro-2048", "0.25", 180),
        ("e2-custom-small-2048", "0.5", 280),
        ("e2-custom-medium-2048", "1", 480),
    ],
)
def test_a_shared_core_custom_vm_is_billed_googles_fraction_of_a_vcpu(
    name: str, billed: str, cents: int, passed: Decimal
) -> None:
    """100 h: the guest sees 2 vCPUs, and a caller's 1 or 2 never changes the bill."""
    shape = _batch(machine_type=name, vcpus=passed, memory_mib=2048, boot_disk_gib=None)
    found = estimate(shape, Decimal(360_000), E2_CUSTOM, OCT)
    assert found is not None and found.cents == cents
    assert part_uses(shape)[CPU_PART] == Decimal(billed)


def test_a_numbered_custom_vm_is_billed_every_vcpu() -> None:
    """The fraction is only for shared-core names: 2 x 0.04 + 2 x 0.004 over 100 h."""
    shape = _batch(
        machine_type="e2-custom-2-2048",
        vcpus=Decimal(2),
        memory_mib=2048,
        boot_disk_gib=None,
    )
    found = estimate(shape, Decimal(360_000), E2_CUSTOM, OCT)
    assert found is not None and found.cents == 880
    assert part_uses(shape)[CPU_PART] == Decimal(2)


def test_a_shared_core_vm_with_no_vcpu_count_holds_no_cpu() -> None:
    """With no count it stays unpriced, so it takes no share of the CPU bill."""
    shape = _batch(machine_type="e2-custom-micro-2048", vcpus=None, memory_mib=2048)
    assert estimate(shape, Decimal(3600), E2_CUSTOM, OCT) is None
    assert CPU_PART not in part_uses(shape)
