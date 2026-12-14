"""Estimates from the prices our own bill shows (KTD6): shape x seconds x price rows.

Each billable part of an attempt (cores, RAM, disk, GPUs, Cloud Run CPU and memory)
names the SKU it is billed under; the next machine family or GPU is a row below.
Evidence: `.notes/plans/probes/2026-10-17-usage-billing/` (SKU units by region).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum
from fractions import Fraction
from uuid import UUID

from ge_core.metering.usage import PriceSource

#: Machine family -> the name its core and RAM SKUs start with (catalog names in
#: probe `2026-10-18-gpu-family-skus.txt` for the GPU hosts n1 and g2).
FAMILY_SKU: dict[str, str] = {
    "e2": "E2",
    "n1": "N1 Predefined",
    "g2": "G2",
    # Review finding shown invalid (PR 2784): the 2026-10-18 probe names n1 and g2
    # only. A2 core and RAM use that G2 form. An unmatched prefix leaves the attempt
    # unpriced, as compute-usage-metering says. Spot adds SPOT_PREFIX to this row.
    "a2": "A2",
    "n2": "N2",
    "n2d": "N2D AMD",
    "c2d": "C2D AMD",
    "c3": "C3",
    "c2": "Compute optimized",
}
#: Accelerator -> the name its GPU SKU starts with.
GPU_SKU: dict[str, str] = {
    "T4": "Nvidia Tesla T4 GPU",
    "L4": "Nvidia L4 GPU",
    "A100": "Nvidia Tesla A100 GPU",
    "A100-80GB": "Nvidia Tesla A100 80GB GPU",
    "H100": "Nvidia H100 80GB GPU",
}
#: Batch boot disks are balanced persistent disks.
DISK_SKU = "Balanced PD Capacity"
SPOT_PREFIX = "Spot Preemptible "
#: How each part's SKU name starts; `_parts` and `prices_sku` both read these.
INSTANCE_SKU = "{family} Instance {part} running in"
ACCELERATOR_SKU = "{gpu} running in"
#: A GPU on a Spot VM is its own SKU, named this way rather than with `SPOT_PREFIX`.
SPOT_ACCELERATOR_SKU = "{gpu} attached to Spot Preemptible VMs running in"
CLOUD_RUN_SKU = "Jobs {part} in "
#: A VM's public address is billed by the hour under one SKU each for Standard and Spot,
#: which the Catalog lists for the region `global` rather than per region.
ADDRESS_SKU = "External IP Charge on a Standard VM"
SPOT_ADDRESS_SKU = "External IP Charge on a Spot Preemptible VM"
GLOBAL_REGION = "global"
#: The lane Cloud Run job executions are recorded under.
CLOUD_RUN_LANE = "cloudrun"
#: The bill service each metered lane's machines are billed under.
LANE_SERVICE = {CLOUD_RUN_LANE: "Cloud Run"}
DEFAULT_SERVICE = "Compute Engine"
#: Minimum billable seconds per service once an attempt runs; 0 s never-started stays 0.
SERVICE_MINIMUM_SECONDS: dict[str, Decimal] = {
    DEFAULT_SERVICE: Decimal(60),
    LANE_SERVICE[CLOUD_RUN_LANE]: Decimal(0),
}
MICROS_PER_DOLLAR = Decimal(1_000_000)
MICROS_PER_CENT = 10_000
BYTES_PER_GIB = 1024**3
_BYTES_PER: dict[str, int] = {
    "gibibyte": BYTES_PER_GIB,
    "gigabyte": 1_000_000_000,
    "byte": 1,
}


class TransferKind(StrEnum):
    """Billable and telemetry transfer classes (ADR-0048)."""

    API_EGRESS = "api_egress"
    GCS_INTERNET_EGRESS = "gcs_internet_egress"
    GCS_INTER_REGION_NA = "gcs_inter_region_na"
    GCS_INTER_REGION_EU = "gcs_inter_region_eu"
    GCS_INTER_REGION_ASIA = "gcs_inter_region_asia"
    GCS_INTER_REGION_OCEANIA = "gcs_inter_region_oceania"
    GCS_INTER_REGION_LATAM = "gcs_inter_region_latam"
    GCS_INTER_REGION_ME = "gcs_inter_region_me"
    GCS_INTER_NA_EU = "gcs_inter_na_eu"
    GCS_INTER_NA_ASIA = "gcs_inter_na_asia"
    GCS_INTER_NA_ID = "gcs_inter_na_id"
    GCS_INTER_NA_OCEANIA = "gcs_inter_na_oceania"
    GCS_INTER_NA_LATAM = "gcs_inter_na_latam"
    GCS_INTER_NA_ME = "gcs_inter_na_me"
    GCS_INTER_NA_AF = "gcs_inter_na_af"
    GCS_INTER_EU_ASIA = "gcs_inter_eu_asia"
    GCS_INTER_EU_ID = "gcs_inter_eu_id"
    GCS_INTER_EU_OCEANIA = "gcs_inter_eu_oceania"
    GCS_INTER_EU_LATAM = "gcs_inter_eu_latam"
    GCS_INTER_EU_ME = "gcs_inter_eu_me"
    GCS_INTER_EU_AF = "gcs_inter_eu_af"
    GCS_INTER_ASIA_ID = "gcs_inter_asia_id"
    GCS_INTER_ASIA_OCEANIA = "gcs_inter_asia_oceania"
    GCS_INTER_ASIA_LATAM = "gcs_inter_asia_latam"
    GCS_INTER_ASIA_ME = "gcs_inter_asia_me"
    GCS_INTER_ASIA_AF = "gcs_inter_asia_af"
    GCS_INTER_ID_OCEANIA = "gcs_inter_id_oceania"
    GCS_INTER_ID_LATAM = "gcs_inter_id_latam"
    GCS_INTER_ID_ME = "gcs_inter_id_me"
    GCS_INTER_ID_AF = "gcs_inter_id_af"
    GCS_INTER_OCEANIA_LATAM = "gcs_inter_oceania_latam"
    GCS_INTER_OCEANIA_ME = "gcs_inter_oceania_me"
    GCS_INTER_OCEANIA_AF = "gcs_inter_oceania_af"
    GCS_INTER_LATAM_ME = "gcs_inter_latam_me"
    GCS_INTER_LATAM_AF = "gcs_inter_latam_af"
    GCS_INTER_ME_AF = "gcs_inter_me_af"
    GCS_INTER_CONTINENTAL = "gcs_inter_continental"
    AR_INTER_REGION_US = "ar_inter_region_us"
    AR_INTER_REGION_EU = "ar_inter_region_eu"
    AR_INTER_REGION_ASIA = "ar_inter_region_asia"
    AR_INTER_REGION_ME = "ar_inter_region_me"
    AR_INTER_CONTINENTAL_OCEANIA = "ar_inter_continental_oceania"
    AR_INTER_CONTINENTAL_AFRICA = "ar_inter_continental_africa"
    AR_INTER_CONTINENTAL_ME = "ar_inter_continental_me"
    AR_INTER_CONTINENTAL = "ar_inter_continental"
    CLOUD_NAT_PROCESSING = "cloud_nat_processing"
    INGRESS = "ingress"


@dataclass(frozen=True, slots=True)
class TransferSku:
    """One transfer kind's matching GCP SKU prefixes and price-lookup scope."""

    sku_prefixes: tuple[str, ...]
    #: Fixed lookup region (`global`), or None to prefer the event's region then global.
    region: str | None = None
    #: Reconciliation bucket for owner-only monthly transfer summaries.
    category: str = "api_egress"


#: Canonical GCS billing zone labels in Google Cloud Billing SKU order
#: (`https://cloud.google.com/skus/sku-groups/cloud-storage`).
_GCS_ZONE_LABEL: dict[str, str] = {
    "na": "North America",
    "eu": "Europe",
    "asia": "Asia",
    "id": "Indonesia",
    "au": "Oceania",
    "sa": "Latin America",
    "me": "Middle East",
    "af": "Africa",
}

#: All 28 unordered cross-zone GCS routes in canonical Google Cloud SKU order.
GCS_ZONE_PAIR_KIND: dict[tuple[str, str], TransferKind] = {
    ("na", "eu"): TransferKind.GCS_INTER_NA_EU,
    ("na", "asia"): TransferKind.GCS_INTER_NA_ASIA,
    ("na", "id"): TransferKind.GCS_INTER_NA_ID,
    ("na", "au"): TransferKind.GCS_INTER_NA_OCEANIA,
    ("na", "sa"): TransferKind.GCS_INTER_NA_LATAM,
    ("na", "me"): TransferKind.GCS_INTER_NA_ME,
    ("na", "af"): TransferKind.GCS_INTER_NA_AF,
    ("eu", "asia"): TransferKind.GCS_INTER_EU_ASIA,
    ("eu", "id"): TransferKind.GCS_INTER_EU_ID,
    ("eu", "au"): TransferKind.GCS_INTER_EU_OCEANIA,
    ("eu", "sa"): TransferKind.GCS_INTER_EU_LATAM,
    ("eu", "me"): TransferKind.GCS_INTER_EU_ME,
    ("eu", "af"): TransferKind.GCS_INTER_EU_AF,
    ("asia", "id"): TransferKind.GCS_INTER_ASIA_ID,
    ("asia", "au"): TransferKind.GCS_INTER_ASIA_OCEANIA,
    ("asia", "sa"): TransferKind.GCS_INTER_ASIA_LATAM,
    ("asia", "me"): TransferKind.GCS_INTER_ASIA_ME,
    ("asia", "af"): TransferKind.GCS_INTER_ASIA_AF,
    ("id", "au"): TransferKind.GCS_INTER_ID_OCEANIA,
    ("id", "sa"): TransferKind.GCS_INTER_ID_LATAM,
    ("id", "me"): TransferKind.GCS_INTER_ID_ME,
    ("id", "af"): TransferKind.GCS_INTER_ID_AF,
    ("au", "sa"): TransferKind.GCS_INTER_OCEANIA_LATAM,
    ("au", "me"): TransferKind.GCS_INTER_OCEANIA_ME,
    ("au", "af"): TransferKind.GCS_INTER_OCEANIA_AF,
    ("sa", "me"): TransferKind.GCS_INTER_LATAM_ME,
    ("sa", "af"): TransferKind.GCS_INTER_LATAM_AF,
    ("me", "af"): TransferKind.GCS_INTER_ME_AF,
}


def _gcs_pair_sku(zone_a: str, zone_b: str) -> TransferSku:
    """Build exact live + legacy Google Cloud Storage SKU prefixes for a zone pair."""
    label_a = _GCS_ZONE_LABEL[zone_a]
    label_b = _GCS_ZONE_LABEL[zone_b]
    prefixes: list[str] = [
        f"Network Data Transfer GCP Inter Region between {label_a} and {label_b}",
    ]
    if zone_a == "na":
        prefixes.extend(
            [
                "Network Data Transfer GCP Inter Region between "
                f"Northern America and {label_b}",
                f"GCP Storage Data Transfer between Northern America and {label_b}",
                f"GCP Storage Data Transfer between North America and {label_b}",
            ]
        )
    else:
        prefixes.append(f"GCP Storage Data Transfer between {label_a} and {label_b}")
    return TransferSku(
        sku_prefixes=tuple(prefixes),
        region=GLOBAL_REGION,
        category="vm_inter_region",
    )


#: One registry for transfer SKU matching, price sync, and rate lookup (ADR-0048).
TRANSFER_SKU: dict[TransferKind, TransferSku] = {
    TransferKind.API_EGRESS: TransferSku(
        sku_prefixes=(
            "Network Internet Data Transfer Out from Americas to Americas",
            "Network Data Transfer Out via Carrier Peering Network",
        ),
        region=None,
        category="api_egress",
    ),
    TransferKind.GCS_INTERNET_EGRESS: TransferSku(
        sku_prefixes=(
            "Download Worldwide Destinations (excluding Asia & Australia)",
            "Data Transfer Out to Worldwide Destinations (excl. Asia & Australia)",
        ),
        region=GLOBAL_REGION,
        category="api_egress",
    ),
    TransferKind.GCS_INTER_REGION_NA: TransferSku(
        sku_prefixes=(
            "Network Data Transfer GCP Inter Region within North America",
            "Network Data Transfer GCP Inter Region within Northern America",
            "Network Data Transfer GCP Multi-region within Northern America",
            "Inter-region Data Transfer Out from Northern America to Northern America",
            "Cloud Storage North America Inter-region",
        ),
        region=GLOBAL_REGION,
        category="vm_inter_region",
    ),
    TransferKind.GCS_INTER_REGION_EU: TransferSku(
        sku_prefixes=(
            "Network Data Transfer GCP Inter Region within Europe",
            "Network Data Transfer GCP Multi-region within Europe",
            "Inter-region Data Transfer Out from Europe to Europe",
        ),
        region=GLOBAL_REGION,
        category="vm_inter_region",
    ),
    TransferKind.GCS_INTER_REGION_ASIA: TransferSku(
        sku_prefixes=(
            "Network Data Transfer GCP Inter Region within Asia",
            "Network Data Transfer GCP Multi-region within Asia",
            "Inter-region Data Transfer Out from Asia to Asia",
        ),
        region=GLOBAL_REGION,
        category="vm_inter_region",
    ),
    TransferKind.GCS_INTER_REGION_OCEANIA: TransferSku(
        sku_prefixes=("Network Data Transfer GCP Inter Region within Oceania",),
        region=GLOBAL_REGION,
        category="vm_inter_region",
    ),
    TransferKind.GCS_INTER_REGION_LATAM: TransferSku(
        sku_prefixes=("Network Data Transfer GCP Inter Region within Latin America",),
        region=GLOBAL_REGION,
        category="vm_inter_region",
    ),
    TransferKind.GCS_INTER_REGION_ME: TransferSku(
        sku_prefixes=("Network Data Transfer GCP Inter Region within Middle East",),
        region=GLOBAL_REGION,
        category="vm_inter_region",
    ),
    **{
        kind: _gcs_pair_sku(zone_a, zone_b)
        for (zone_a, zone_b), kind in GCS_ZONE_PAIR_KIND.items()
    },
    TransferKind.GCS_INTER_CONTINENTAL: TransferSku(
        sku_prefixes=("Inter-continental Data Transfer Out",),
        region=GLOBAL_REGION,
        category="vm_inter_region",
    ),
    TransferKind.AR_INTER_REGION_EU: TransferSku(
        sku_prefixes=(
            "Artifact Registry Network Inter Region Egress Europe to Europe",
        ),
        region=GLOBAL_REGION,
        category="vm_inter_region",
    ),
    TransferKind.AR_INTER_REGION_ASIA: TransferSku(
        sku_prefixes=(
            "Artifact Registry Network Inter Region Egress AsiaPacfic to AsiaPacfic",
            "Artifact Registry Network Inter Region Egress AsiaPacific to AsiaPacific",
        ),
        region=GLOBAL_REGION,
        category="vm_inter_region",
    ),
    TransferKind.AR_INTER_REGION_ME: TransferSku(
        sku_prefixes=(
            "Artifact Registry Network Inter Region Egress MiddleEast to MiddleEast",
        ),
        region=GLOBAL_REGION,
        category="vm_inter_region",
    ),
    TransferKind.AR_INTER_CONTINENTAL_OCEANIA: TransferSku(
        sku_prefixes=(
            "Artifact Registry Network Inter Region Egress Intercontinental "
            "to/from Oceania",
        ),
        region=GLOBAL_REGION,
        category="vm_inter_region",
    ),
    TransferKind.AR_INTER_CONTINENTAL_AFRICA: TransferSku(
        sku_prefixes=(
            "Artifact Registry Network Inter Region Egress Intercontinental "
            "to/from Africa",
        ),
        region=GLOBAL_REGION,
        category="vm_inter_region",
    ),
    TransferKind.AR_INTER_CONTINENTAL_ME: TransferSku(
        sku_prefixes=(
            "Artifact Registry Network Inter Region Egress Intercontinental "
            "to/from MiddleEast",
        ),
        region=GLOBAL_REGION,
        category="vm_inter_region",
    ),
    TransferKind.AR_INTER_CONTINENTAL: TransferSku(
        sku_prefixes=(
            "Artifact Registry Network Inter Region Egress Intercontinental "
            "(Excl Oceania)",
        ),
        region=GLOBAL_REGION,
        category="vm_inter_region",
    ),
    TransferKind.AR_INTER_REGION_US: TransferSku(
        sku_prefixes=(
            "Artifact Registry Network Inter Region Egress "
            "North America to North America",
            "Artifact Registry Inter-Region Data Transfer Out",
            "Artifact Registry Data Transfer Out",
        ),
        region=GLOBAL_REGION,
        category="vm_inter_region",
    ),
    TransferKind.CLOUD_NAT_PROCESSING: TransferSku(
        sku_prefixes=("NAT Gateway: Data processing charge",),
        region=None,
        category="cloud_nat",
    ),
    TransferKind.INGRESS: TransferSku(sku_prefixes=(), region=None, category="ingress"),
}
_CONTROL_PLANE_VM_RE = re.compile(r"(^|/)ge-dev-(main|temporal)(-scratch)?$")
#: The parts a bill line charges for; a GPU part names its model (`gpu:<SKU name>`).
CPU_PART, MEMORY_PART, DISK_PART = "cpu", "memory", "disk"
ADDRESS_PART, OTHER_PART = "address", "other"
GPU_PART = "gpu:{model}"
#: Compute Engine bills a GiB-month as 730 hours.
_SECONDS_PER = {"second": 1, "hour": 3600, "month": 730 * 3600}
#: Learned prices keep 4 significant figures: the export's per-line rounding moves the
#: sixth decimal ($0.031611 vs $0.031609 for one SKU) without any price change.
PRICE_DIGITS = 4
#: A learned price within this share of the last row is the same price. Measured on
#: the full import of 2026-10-18: N2 cores alternated $0.03160 and $0.03161 (0.03%)
#: on one day, so 4 significant figures alone still wrote a row per window.
PRICE_TOLERANCE = Decimal("0.001")
#: Price source precedence: a `catalog` row (Google's list price) prices its part when
#: one exists (principal, STA-66, 2026-12-03); `bill_export` rows price the rest.
# Review note (STA-66 pre-push review): an older `catalog` row still beats a newer bill
# row, because the bill price is a net rate, never list; a failed Catalog sync is not
# silent, as `billing_job.run_pass` logs it with `logger.exception`.
PRICE_SOURCE_PRECEDENCE: tuple[PriceSource, ...] = (
    PriceSource.CATALOG,
    PriceSource.BILL_EXPORT,
)


@dataclass(frozen=True, slots=True)
class PriceRow:
    """One dated unit price as `compute_prices` holds it."""

    price_id: UUID
    sku: str
    region: str | None
    unit: str
    unit_price: Decimal
    effective_from: date
    source: PriceSource = PriceSource.BILL_EXPORT


@dataclass(frozen=True, slots=True)
class AttemptShape:
    """What an attempt ran on, as its usage record stores it."""

    lane: str
    machine_type: str | None
    region: str | None
    provisioning_model: str
    vcpus: Decimal | None
    memory_mib: int | None
    boot_disk_gib: int | None = None
    gpu_type: str | None = None
    gpu_count: int = 0
    #: The VM was launched with a public address (a Batch VM only).
    external_ip: bool = False


@dataclass(frozen=True, slots=True)
class _Part:
    """One billable part: the SKU name it starts with and how much of it per second.
    `region` replaces the shape's; an `optional` part with no price row is left out."""

    sku: str
    amount: Decimal
    exact: bool = False
    region: str | None = None
    optional: bool = False


@dataclass(frozen=True, slots=True)
class Estimate:
    """An attempt's estimated cost in whole cents and the price rows it used."""

    cents: int
    price_ids: tuple[UUID, ...]


def learned_price(cost: Decimal, amount: Decimal) -> Decimal | None:
    """The unit price an export window shows, to `PRICE_DIGITS` significant figures."""
    if amount <= 0:
        return None
    price = cost / amount
    if price == 0:
        return Decimal(0)
    exponent = price.adjusted() - PRICE_DIGITS + 1
    return price.quantize(Decimal(1).scaleb(exponent), rounding=ROUND_HALF_UP)


def transfer_kind_of(sku: str) -> TransferKind | None:
    """The transfer kind matching *sku* via `TRANSFER_SKU`, or None."""
    for kind, spec in TRANSFER_SKU.items():
        if spec.sku_prefixes and sku.startswith(spec.sku_prefixes):
            return kind
    return None


def price_region_for(sku: str, region: str | None) -> str | None:
    """Normalized `compute_prices.region` for *sku* (global for addresses and global
    transfer SKUs, else *region*)."""
    if part_of(sku) == ADDRESS_PART:
        return GLOBAL_REGION
    kind = transfer_kind_of(sku)
    if kind is not None and TRANSFER_SKU[kind].region is not None:
        return TRANSFER_SKU[kind].region
    return region


def prices_sku(sku: str) -> bool:
    """Whether compute or transfer estimates price *sku*, so its price is learned."""
    return part_of(sku) != OTHER_PART or transfer_kind_of(sku) is not None


def is_transfer_bill_line(
    service: str, sku: str, resource_name: str | None = None
) -> bool:
    """Whether a `compute_bill_lines` row is an egress/NAT line for owner transfer
    reconciliation (excluding `RUN_COMPUTE` Batch VM lines)."""
    if transfer_kind_of(sku) is None:
        return False
    if service == DEFAULT_SERVICE:
        return bool(resource_name and _CONTROL_PLANE_VM_RE.search(resource_name))
    return service in {"Cloud Storage", "Artifact Registry", "Networking"}


def same_price(learned: Decimal, held: Decimal) -> bool:
    """Whether *learned* matches *held* within `PRICE_TOLERANCE`; shared by
    bill-export and Catalog refreshes to skip sub-0.1% rounding noise."""
    if held == 0:
        return learned == 0
    return abs(learned - held) / held < PRICE_TOLERANCE


def part_of(sku: str) -> str:
    """The part a bill line's *sku* charges for, from the SKU names `_parts` prices:
    `gpu:<model>`, `cpu`, `memory`, `disk`, `address`, or `other` for anything else."""
    if sku.startswith((ADDRESS_SKU, SPOT_ADDRESS_SKU)):
        return ADDRESS_PART
    for gpu in GPU_SKU.values():
        if sku.startswith(
            (ACCELERATOR_SKU.format(gpu=gpu), SPOT_ACCELERATOR_SKU.format(gpu=gpu))
        ):
            return GPU_PART.format(model=gpu)
    name = sku.removeprefix(SPOT_PREFIX)
    if name.startswith(DISK_SKU):
        return DISK_PART
    for part, cloud_run, instance in (
        (CPU_PART, "CPU", "Core"),
        (MEMORY_PART, "Memory", "Ram"),
    ):
        if name.startswith(CLOUD_RUN_SKU.format(part=cloud_run)) or any(
            name.startswith(INSTANCE_SKU.format(family=family, part=instance))
            for family in (
                *FAMILY_SKU.values(),
                *(f"{f} Custom" for f in FAMILY_SKU.values()),
            )
        ):
            return part
    return OTHER_PART


def is_gpu_part(part: str | None) -> bool:
    """Whether *part* (as `part_of` names it) is a GPU of any model."""
    return part is not None and part.startswith(GPU_PART.format(model=""))


def part_uses(shape: AttemptShape) -> dict[str, Decimal]:
    """How much of each part *shape* holds while it runs: vCPUs, GiB of RAM, boot disk
    GiB, GPUs by model and one address on a VM, keyed by the names `part_of` gives."""
    uses = {
        CPU_PART: shape.vcpus or Decimal(0),
        MEMORY_PART: Decimal(shape.memory_mib or 0) / 1024,
        DISK_PART: Decimal(shape.boot_disk_gib or 0),
    }
    if shape.lane != CLOUD_RUN_LANE:
        # `gcpbatch.external_ip` is one switch for every VM, so on a day Google bills
        # addresses each VM attempt held one (a day the switch changes aside).
        uses[ADDRESS_PART] = Decimal(1)
    if shape.gpu_count and shape.gpu_type:
        model = GPU_SKU.get(shape.gpu_type, shape.gpu_type)
        uses[GPU_PART.format(model=model)] = Decimal(shape.gpu_count)
    return {part: amount for part, amount in uses.items() if amount}


def _parts(shape: AttemptShape) -> list[_Part] | None:
    """The SKU parts *shape* is billed under; None when one of them has no row."""
    if shape.vcpus is None or shape.memory_mib is None:
        return None
    gib = Decimal(shape.memory_mib) / 1024
    if shape.lane == CLOUD_RUN_LANE:
        return [
            _Part(
                f"{CLOUD_RUN_SKU.format(part='CPU')}{shape.region}", shape.vcpus, True
            ),
            _Part(f"{CLOUD_RUN_SKU.format(part='Memory')}{shape.region}", gib, True),
        ]
    base = (shape.machine_type or "").partition("+")[0]
    family = FAMILY_SKU.get(base.partition("-")[0])
    if family is None:
        return None
    if "-custom-" in base:
        family = f"{family} Custom"
    spot = SPOT_PREFIX if shape.provisioning_model.upper() == "SPOT" else ""
    parts = [
        _Part(spot + INSTANCE_SKU.format(family=family, part="Core"), shape.vcpus),
        _Part(spot + INSTANCE_SKU.format(family=family, part="Ram"), gib),
    ]
    if shape.boot_disk_gib:
        parts.append(_Part(DISK_SKU, Decimal(shape.boot_disk_gib)))
    if shape.gpu_count:
        gpu = GPU_SKU.get(shape.gpu_type or "")
        if gpu is None:
            return None
        template = SPOT_ACCELERATOR_SKU if spot else ACCELERATOR_SKU
        parts.append(_Part(template.format(gpu=gpu), Decimal(shape.gpu_count)))
    if shape.external_ip:
        address = SPOT_ADDRESS_SKU if spot else ADDRESS_SKU
        parts.append(_Part(address, Decimal(1), region=GLOBAL_REGION, optional=True))
    return parts


def _price_for(
    part: _Part, region: str | None, prices: Sequence[PriceRow], on: date
) -> PriceRow | None:
    """Newest row for *part* in its own region, else *region*, in effect on *on*,
    preferring `PRICE_SOURCE_PRECEDENCE`; a later-recorded row wins a same-day tie."""
    wanted = region if part.region is None else part.region
    matched = [
        (idx, row)
        for idx, row in enumerate(prices)
        if row.region == wanted
        and row.effective_from <= on
        and (row.sku == part.sku if part.exact else row.sku.startswith(part.sku))
        and (part.sku.startswith(SPOT_PREFIX) or not row.sku.startswith(SPOT_PREFIX))
    ]
    # Review note (STA-66 pre-push review): precedence is per part, so one attempt may
    # take a list-priced host and a bill-priced GPU, as the guide and OKF note state;
    # one source per attempt would take an attempt off list price whenever the list
    # lacks any one of its SKUs.
    for source in PRICE_SOURCE_PRECEDENCE:
        candidates = [(idx, row) for idx, row in matched if row.source is source]
        if candidates:
            return max(candidates, key=lambda item: (item[1].effective_from, item[0]))[
                1
            ]
    return None


def _seconds_per(unit: str) -> int | None:
    """Seconds in one pricing unit (`hour`, `gibibyte month`, `second`)."""
    return _SECONDS_PER.get(unit.rsplit(" ", 1)[-1])


def service_for(lane: str) -> str:
    """The bill service *lane*'s machines are billed under."""
    return LANE_SERVICE.get(lane, DEFAULT_SERVICE)


def billable_seconds(lane: str, seconds: Decimal) -> Decimal:
    """Billable seconds for *lane*, applying its minimum only when the attempt ran."""
    if seconds <= 0:
        return Decimal(0)
    minimum = SERVICE_MINIMUM_SECONDS.get(service_for(lane), Decimal(0))
    return max(seconds, minimum)


def has_priced_parts(shape: AttemptShape) -> bool:
    """Whether *shape* names a known family, size and GPU that pricing can look up."""
    return _parts(shape) is not None


#: Snaps 28-digit repeating-rate noise (~1e-26) before whole-cent half-up rounding.
_CENT_SNAP = Decimal("1e-20")


def _rate_with_ids(
    shape: AttemptShape, prices: Iterable[PriceRow], on: date
) -> tuple[Fraction, tuple[UUID, ...]] | None:
    """Exact per-second cost in micro-dollars and the price rows used, or None."""
    parts = _parts(shape)
    if parts is None:
        return None
    rows = list(prices)
    rate, used = Fraction(0), []
    for part in parts:
        row = _price_for(part, shape.region, rows, on)
        per = _seconds_per(row.unit) if row is not None else None
        if row is None or per is None:
            if part.optional:
                continue
            return None
        rate += (
            Fraction(part.amount)
            * Fraction(row.unit_price)
            * Fraction(MICROS_PER_DOLLAR)
            / per
        )
        used.append(row.price_id)
    return rate, tuple(used)


def rate_micros(
    shape: AttemptShape, prices: Iterable[PriceRow], on: date
) -> Decimal | None:
    """*shape*'s cost in micro-dollars per second at the prices in effect *on*."""
    found = _rate_with_ids(shape, prices, on)
    if found is None:
        return None
    rate, _ = found
    return Decimal(rate.numerator) / Decimal(rate.denominator)


def estimate_from_rate(
    lane: str, cost_micros_per_second: Decimal, seconds: Decimal
) -> int:
    """Whole cents (half up) for *seconds* at *cost_micros_per_second* on *lane*."""
    billed = billable_seconds(lane, seconds)
    cents = (cost_micros_per_second * billed / MICROS_PER_CENT).quantize(_CENT_SNAP)
    return int(cents.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def estimate(
    shape: AttemptShape, seconds: Decimal, prices: Iterable[PriceRow], on: date
) -> Estimate | None:
    """*shape* run for *seconds* at the prices in effect *on* its start; None when
    any part but the optional address is unpriced, never a partial number."""
    found = _rate_with_ids(shape, prices, on)
    if found is None:
        return None
    rate, used = found
    exact = (
        rate
        * Fraction(billable_seconds(shape.lane, seconds))
        / Fraction(MICROS_PER_CENT)
    )
    whole, rem = divmod(exact.numerator, exact.denominator)
    cents = whole + (1 if 2 * rem >= exact.denominator else 0)
    return Estimate(cents, used)


def _bytes_per(unit: str) -> int | None:
    """Bytes in one transfer pricing unit (`gibibyte`, `gigabyte`, `byte`)."""
    return _BYTES_PER.get(unit.strip().lower())


def transfer_rate_micros(
    transfer_kind: TransferKind | str,
    region: str | None,
    prices: Iterable[PriceRow],
    on: date,
) -> Decimal | None:
    """Cost in micro-dollars per GiB for *transfer_kind* in *region* on *on*."""
    try:
        kind = TransferKind(transfer_kind)
    except ValueError:
        return None
    if kind is TransferKind.INGRESS:
        return Decimal(0)
    spec = TRANSFER_SKU[kind]
    rows = [row for row in prices if transfer_kind_of(row.sku) is kind]
    lookup_regions: tuple[str | None, ...] = (
        (spec.region,)
        if spec.region is not None
        else ((region, GLOBAL_REGION) if region != GLOBAL_REGION else (GLOBAL_REGION,))
    )
    for prefix in spec.sku_prefixes:
        part = _Part(prefix, Decimal(1))
        for wanted in lookup_regions:
            row = _price_for(part, wanted, rows, on)
            per_bytes = _bytes_per(row.unit) if row is not None else None
            if row is not None and per_bytes is not None:
                rate = (
                    Fraction(row.unit_price)
                    * Fraction(MICROS_PER_DOLLAR)
                    * Fraction(BYTES_PER_GIB, per_bytes)
                )
                return Decimal(rate.numerator) / Decimal(rate.denominator)
    return None


def transfer_micros(n_bytes: int, rate_micros_per_gib: Decimal) -> Decimal:
    """Exact transfer cost or charge in micro-dollars for *n_bytes* at *rate*."""
    if n_bytes <= 0 or rate_micros_per_gib <= 0:
        return Decimal(0)
    return Decimal(n_bytes) * rate_micros_per_gib / Decimal(BYTES_PER_GIB)
