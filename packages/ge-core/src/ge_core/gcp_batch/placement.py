"""Typed placement candidates and computed eligibility (ticket 164 U2).

Operators declare the order (KD1); eligibility is a filter, never a ranking.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import TYPE_CHECKING, Any, Protocol

from pydantic import BaseModel, Field, model_validator

from ge_core.gcp_batch.credentials import service_account_credentials

if TYPE_CHECKING:
    from ge_core.config import GcpBatchSettings

logger = logging.getLogger(__name__)

__all__ = [
    "PREEMPTIBLE_METRIC",
    "SHARED_CORE_VCPUS",
    "as_eligible",
    "DEFAULT_US_PLACEMENTS",
    "GLOBAL_CPUS_METRIC",
    "group_eligible_candidates",
    "try_list",
    "DEFAULT_US_REGIONS",
    "DEFAULT_US_ZONES",
    "BOOT_DISK_METRIC",
    "INSTANCES_METRIC",
    "QUOTA_METRIC_BY_FAMILY",
    "CAPACITY_READ_CONCURRENCY",
    "CapacityClient",
    "EligibleCandidate",
    "GoogleCapacityClient",
    "PlacementCandidate",
    "PlacementConfigError",
    "default_us_placements",
    "eligible_candidates",
    "machine_family",
    "machine_vcpus",
    "quota_metric_for",
]


class PlacementConfigError(ValueError):
    """An unmapped machine family or missing quota row: a configuration fault, never
    zero headroom (KTD10)."""


#: Family prefix -> regional CPU quota metric (KTD10). Add a row, never a branch.
QUOTA_METRIC_BY_FAMILY: dict[str, str] = {
    "e2": "CPUS",
    "n1": "CPUS",
    "f1": "CPUS",
    "g1": "CPUS",
    "n2": "N2_CPUS",
    "n2d": "N2D_CPUS",
    "c2": "C2_CPUS",
    "c2d": "C2D_CPUS",
    "c3": "C3_CPUS",
}
INSTANCES_METRIC = "INSTANCES"
#: Concurrent Compute reads per eligibility pass; the SDK's HTTP pool holds 10.
CAPACITY_READ_CONCURRENCY = 8
#: pd-balanced boot disks draw on the region's SSD pool (live 2026-09-03: 500 GB
#: capped us-east1 at five 100 GB VMs while every CPU row still had headroom).
BOOT_DISK_METRIC = "SSD_TOTAL_GB"
#: The project-wide cap every region draws on; short here means short everywhere.
GLOBAL_CPUS_METRIC = "CPUS_ALL_REGIONS"
#: Spot capacity is one regional pool regardless of family.
PREEMPTIBLE_METRIC = "PREEMPTIBLE_CPUS"
#: Shared-core shapes expose no numeric suffix; vCPU count per GCP's machine docs.
SHARED_CORE_VCPUS: dict[str, int] = {
    "e2-micro": 2,
    "e2-small": 2,
    "e2-medium": 2,
    "f1-micro": 1,
    "g1-small": 1,
}

#: Matches both the full resource path and the relative form we ourselves emit.
_SUBNET_REGION = re.compile(r"(?:^|/)regions/([^/]+)/")


class PlacementCandidate(BaseModel):
    """One region with its ordered zones, subnetwork, and machine types to try (R1)."""

    region: str
    #: Empty means region-level placement; eligibility then finds no zone (R3).
    zones: list[str] = []
    subnetwork: str | None = None
    #: First is preferred; later entries are fallbacks tried at this candidate.
    machine_types: list[str] = Field(min_length=1)

    @model_validator(mode="after")
    def zones_and_subnetwork_belong_to_region(self) -> PlacementCandidate:
        prefix = f"{self.region}-"
        for zone in self.zones:
            if not zone.startswith(prefix):
                raise ValueError(
                    f"placement zone {zone!r} is not in region {self.region!r}"
                )
        match = _SUBNET_REGION.search(self.subnetwork or "")
        if match and match.group(1) != self.region:
            raise ValueError(
                f"placement subnetwork {self.subnetwork!r} names region "
                f"{match.group(1)!r}, not candidate region {self.region!r}"
            )
        return self


class EligibleCandidate(BaseModel):
    """A declared candidate after filtering: `index` is its declared position."""

    index: int
    region: str
    zones: list[str]
    subnetwork: str | None
    machine_type: str


def as_eligible(
    index: int, candidate: PlacementCandidate, machine_type: str
) -> EligibleCandidate:
    """A declared candidate as-is, for callers with no capacity data."""
    return EligibleCandidate(
        index=index,
        region=candidate.region,
        zones=list(candidate.zones),
        subnetwork=candidate.subnetwork,
        machine_type=machine_type,
    )


#: Default order (plan Assumptions, R1): us-east1 first, then the other eight.
DEFAULT_US_REGIONS: tuple[str, ...] = (
    "us-east1",
    "us-east4",
    "us-central1",
    "us-south1",
    "us-east5",
    "us-west1",
    "us-west2",
    "us-west3",
    "us-west4",
)

#: Zones per default region, in try order.
DEFAULT_US_ZONES: dict[str, tuple[str, ...]] = {
    "us-east1": ("us-east1-b", "us-east1-c", "us-east1-d"),
    "us-east4": ("us-east4-a", "us-east4-b", "us-east4-c"),
    "us-central1": ("us-central1-a", "us-central1-b", "us-central1-c", "us-central1-f"),
    "us-south1": ("us-south1-a", "us-south1-b", "us-south1-c"),
    "us-east5": ("us-east5-a", "us-east5-b", "us-east5-c"),
    "us-west1": ("us-west1-a", "us-west1-b", "us-west1-c"),
    "us-west2": ("us-west2-a", "us-west2-b", "us-west2-c"),
    "us-west3": ("us-west3-a", "us-west3-b", "us-west3-c"),
    "us-west4": ("us-west4-a", "us-west4-b", "us-west4-c"),
}


def default_us_placements(
    *, subnetwork: str | None, machine_types: list[str]
) -> list[PlacementCandidate]:
    """The nine US regions in default order, each with the estate's subnetwork name."""
    return [
        PlacementCandidate(
            region=region,
            zones=list(DEFAULT_US_ZONES[region]),
            subnetwork=subnetwork,
            machine_types=list(machine_types),
        )
        for region in DEFAULT_US_REGIONS
    ]


DEFAULT_US_PLACEMENTS: tuple[PlacementCandidate, ...] = tuple(
    default_us_placements(subnetwork=None, machine_types=["e2-standard-4"])
)


def machine_family(machine_type: str) -> str:
    return machine_type.split("-", 1)[0]


def quota_metric_for(machine_type: str, provisioning_model: str = "STANDARD") -> str:
    if provisioning_model.upper() == "SPOT":
        return PREEMPTIBLE_METRIC
    family = machine_family(machine_type)
    try:
        return QUOTA_METRIC_BY_FAMILY[family]
    except KeyError:
        raise PlacementConfigError(
            f"machine family {family!r} of {machine_type!r} has no quota metric row"
        ) from None


def machine_vcpus(machine_type: str) -> int:
    """`e2-standard-4` -> 4; a custom shape counts the segment right after `custom`."""
    if machine_type in SHARED_CORE_VCPUS:
        return SHARED_CORE_VCPUS[machine_type]
    parts = machine_type.split("-")
    if "custom" in parts:
        index = parts.index("custom") + 1
        suffix = parts[index] if index < len(parts) else ""
    else:
        # `c3-standard-8-lssd` / `-metal`: the vCPU count is the last numeric part.
        numeric = [p for p in parts[1:] if p.isascii() and p.isdigit()]
        suffix = numeric[-1] if numeric else ""
    if not (suffix.isascii() and suffix.isdigit()) or int(suffix) < 1:
        raise PlacementConfigError(
            f"machine type {machine_type!r} has no numeric vCPU suffix"
        )
    return int(suffix)


class CapacityClient(Protocol):
    async def region_quotas(self, region: str) -> dict[str, tuple[float, float]]:
        """Every regional quota row in one read: metric -> `(limit, usage)`."""
        ...

    async def region_quota(
        self, region: str, metric: str
    ) -> tuple[float, float] | None:
        """`(limit, usage)` for that regional quota metric, or None when absent."""
        ...

    async def machine_type_offered(self, zone: str, machine_type: str) -> bool: ...

    async def project_quotas(self) -> dict[str, tuple[float, float]]:
        """Project-wide rows such as `CPUS_ALL_REGIONS`: metric -> (limit, usage)."""
        ...


class GoogleCapacityClient:
    def __init__(self, *, project: str, credentials_info: dict[str, Any]) -> None:
        from google.cloud import compute_v1

        creds = service_account_credentials(credentials_info)
        self._project = project
        self._regions = compute_v1.RegionsClient(credentials=creds)
        self._machine_types = compute_v1.MachineTypesClient(credentials=creds)
        self._projects = compute_v1.ProjectsClient(credentials=creds)

    async def close(self) -> None:
        await asyncio.gather(
            asyncio.to_thread(self._regions.transport.close),
            asyncio.to_thread(self._machine_types.transport.close),
            asyncio.to_thread(self._projects.transport.close),
        )

    async def project_quotas(self) -> dict[str, tuple[float, float]]:
        info = await asyncio.to_thread(self._projects.get, project=self._project)
        return {q.metric: (float(q.limit), float(q.usage)) for q in (info.quotas or [])}

    async def region_quotas(self, region: str) -> dict[str, tuple[float, float]]:
        info = await asyncio.to_thread(
            self._regions.get, project=self._project, region=region
        )
        return {q.metric: (float(q.limit), float(q.usage)) for q in (info.quotas or [])}

    async def region_quota(
        self, region: str, metric: str
    ) -> tuple[float, float] | None:
        return (await self.region_quotas(region)).get(metric)

    async def machine_type_offered(self, zone: str, machine_type: str) -> bool:
        from google.api_core.exceptions import NotFound

        try:
            await asyncio.to_thread(
                self._machine_types.get,
                project=self._project,
                zone=zone,
                machine_type=machine_type,
            )
        except NotFound:
            return False
        return True


async def _global_headroom_covers(capacity: CapacityClient, vcpus: float) -> bool:
    """`CPUS_ALL_REGIONS` caps every region at once; a denied read is a config
    fault, any other provider error skips the check for this pass."""
    try:
        project = await capacity.project_quotas()
    except Exception as exc:  # noqa: BLE001 -- provider errors are skippable here
        _refuse_if_denied("the project", exc)
        logger.warning("project quota read failed: %s", exc)
        return True
    row = project.get(GLOBAL_CPUS_METRIC)
    if row is None:
        return True
    limit, usage = row
    if limit - usage < vcpus:
        logger.warning(
            "%s has %.0f vCPUs of headroom; %.0f needed: no region is eligible",
            GLOBAL_CPUS_METRIC,
            limit - usage,
            vcpus,
        )
        return False
    return True


def _headroom(
    quotas: dict[str, tuple[float, float]], region: str, metric: str
) -> float:
    row = quotas.get(metric)
    if row is None:
        raise PlacementConfigError(f"region {region!r} reports no {metric!r} quota row")
    limit, usage = row
    return limit - usage


#: Faults that are ours, not the provider's: never skipped as a transient error.
_FATAL = (PlacementConfigError, AttributeError, TypeError, NameError, AssertionError)


def _skippable(result: object) -> bool:
    """A provider error is skippable this pass; our own faults re-raise."""
    if isinstance(result, _FATAL) or (
        isinstance(result, BaseException) and not isinstance(result, Exception)
    ):
        raise result
    return isinstance(result, Exception)


def _denied(exc: object) -> bool:
    """A 403 is the worker's own IAM, repeated by every region: a config fault."""
    return getattr(exc, "code", None) == 403 or (
        isinstance(exc, Exception)
        and "403" in str(exc)
        and "permission" in str(exc).lower()
    )


def _refuse_if_denied(scope: str, exc: object) -> None:
    if _denied(exc):
        raise PlacementConfigError(
            f"capacity read for {scope} was denied; grant the worker service account "
            f"the Compute read permission named here: {exc}"
        )


def _offered(region: str, zone: str, result: bool | BaseException) -> bool:
    """A zone whose offer check raised is not offered this pass, never the region."""
    if _skippable(result):
        _refuse_if_denied(zone, result)
        logger.warning("offer check for %s in %s failed: %s", zone, region, result)
        return False
    assert isinstance(result, bool)
    return result


def try_list(candidate: PlacementCandidate, requested: str | None) -> list[str]:
    """A job's own machine type leads and the candidate's fallbacks follow;
    without a request the candidate's declared order stands (Devin r5)."""
    if requested is None:
        return list(candidate.machine_types)
    return list(dict.fromkeys([requested, *candidate.machine_types[1:]]))


async def group_eligible_candidates(
    settings: GcpBatchSettings,
    capacity: CapacityClient,
    *,
    requested_machine_type: str | None,
    vm_count: int,
    provisioning_model: str = "STANDARD",
) -> list[EligibleCandidate]:
    """Declared order, each candidate carrying the first machine type of the
    try list the runner will attempt there that has headroom for `vm_count`."""
    lists = [try_list(c, requested_machine_type) for c in settings.placements]
    by_type: dict[str, dict[int, EligibleCandidate]] = {}
    for machine_type in dict.fromkeys(m for tl in lists for m in tl):
        found = await eligible_candidates(
            settings,
            capacity,
            machine_type=machine_type,
            vm_count=vm_count,
            provisioning_model=provisioning_model,
        )
        by_type[machine_type] = {e.index: e for e in found}
    out: list[EligibleCandidate] = []
    for index, machine_types in enumerate(lists):
        match = next(
            (by_type[m][index] for m in machine_types if index in by_type[m]), None
        )
        if match is not None:
            out.append(match)
    return out


async def eligible_candidates(
    settings: GcpBatchSettings,
    capacity: CapacityClient,
    *,
    machine_type: str,
    vm_count: int,
    provisioning_model: str = "STANDARD",
) -> list[EligibleCandidate]:
    """Declared order, filtered to zones offering `machine_type` and regions with
    headroom for `vm_count` VMs (R3). Config faults raise `PlacementConfigError`."""
    metric = quota_metric_for(machine_type, provisioning_model)
    vcpus = machine_vcpus(machine_type)
    if not await _global_headroom_covers(capacity, vm_count * vcpus):
        return []
    reads = asyncio.Semaphore(CAPACITY_READ_CONCURRENCY)

    async def offered_in(zone: str) -> bool:
        async with reads:
            return await capacity.machine_type_offered(zone, machine_type)

    async def check(
        index: int, candidate: PlacementCandidate
    ) -> EligibleCandidate | None:
        async with reads:
            quotas = await capacity.region_quotas(candidate.region)
        regional = metric
        if regional not in quotas and provisioning_model.upper() == "SPOT":
            # No preemptible row: the family's own pool bounds Spot too (Macroscope r2).
            regional = quota_metric_for(machine_type)
        if _headroom(quotas, candidate.region, regional) < vm_count * vcpus:
            return None
        if _headroom(quotas, candidate.region, INSTANCES_METRIC) < vm_count:
            return None
        disk_gb = vm_count * settings.boot_disk_gb
        if _headroom(quotas, candidate.region, BOOT_DISK_METRIC) < disk_gb:
            return None
        offered = await asyncio.gather(
            *(offered_in(z) for z in candidate.zones), return_exceptions=True
        )
        zones = [
            zone
            for zone, ok in zip(candidate.zones, offered, strict=True)
            if _offered(candidate.region, zone, ok)
        ]
        if candidate.zones and not zones:
            return None  # a zoneless candidate is region-level placement (R1)
        return EligibleCandidate(
            index=index,
            region=candidate.region,
            zones=zones,
            subnetwork=candidate.subnetwork,
            machine_type=machine_type,
        )

    # Regions are independent; declared order comes from the enumerate, not completion.
    checked = await asyncio.gather(
        *(check(i, c) for i, c in enumerate(settings.placements)),
        return_exceptions=True,
    )
    out: list[EligibleCandidate] = []
    for candidate, result in zip(settings.placements, checked, strict=True):
        if _skippable(result):  # our own faults re-raise; a provider error is skipped
            _refuse_if_denied(candidate.region, result)
            logger.warning("capacity check for %s failed: %s", candidate.region, result)
        elif result is not None:
            assert isinstance(result, EligibleCandidate)
            out.append(result)
    return out
