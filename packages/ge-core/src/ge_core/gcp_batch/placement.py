"""Typed placement candidates and computed eligibility (ticket 164 U2).

Ranked by live capacity, not declared order (ticket 183, reversing 164's
KD1): a full fit always beats a partial one; declared order is the
tie-break only.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, NamedTuple, Protocol

from pydantic import BaseModel, Field, model_validator

from ge_core.gcp_batch.credentials import service_account_credentials

if TYPE_CHECKING:
    from ge_core.config import GcpBatchSettings

logger = logging.getLogger(__name__)

__all__ = [
    "PREEMPTIBLE_METRIC",
    "SHARED_CORE_VCPUS",
    "STOCKOUT_TTL_SECONDS",
    "as_eligible",
    "binding_metric",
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
    "QuotaPacing",
    "UNKNOWN_METRIC",
    "BindingMetric",
    "default_us_placements",
    "quota_paced_payload",
    "eligible_candidates",
    "is_zero_wave",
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
#: `binding_metric`'s answer when a transient read left the sweep unconfirmed
#: (fobcR, fodP9): callers wait on it rather than refuse.
UNKNOWN_METRIC = "UNKNOWN"
#: How long a zone's stock-out mark demotes it: one placement budget (2026-09-28).
STOCKOUT_TTL_SECONDS = 1800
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


class QuotaPacing(BaseModel):
    """The quota metric binding a candidate below the full ask (180); `headroom`
    and `limit` are in `metric`'s own unit (vCPUs, VMs, or GB)."""

    metric: str
    headroom: float
    limit: float


class EligibleCandidate(BaseModel):
    """A declared candidate after filtering: `index` is its declared position."""

    index: int
    region: str
    zones: list[str]
    subnetwork: str | None
    machine_type: str
    #: VMs this candidate can take right now, capped at the caller's `vm_count`
    #: (180). Defaults to 1 so single-VM literals in older tests still hold.
    available_vm_count: int = Field(default=1, ge=0)
    #: Set when `available_vm_count` is below the full ask; None on a full fit.
    pacing: QuotaPacing | None = None
    #: The oldest stock-out mark when every zone carries one for this shape.
    stocked_out_at: datetime | None = None


def as_eligible(
    index: int,
    candidate: PlacementCandidate,
    machine_type: str,
    available_vm_count: int = 1,
) -> EligibleCandidate:
    """A declared candidate as-is, for callers with no capacity data."""
    return EligibleCandidate(
        index=index,
        region=candidate.region,
        zones=list(candidate.zones),
        subnetwork=candidate.subnetwork,
        machine_type=machine_type,
        available_vm_count=available_vm_count,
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


class _MetricFit(NamedTuple):
    """One quota row converted into a VM count (180): how many `per_vm`-sized
    shares its headroom admits right now."""

    metric: str
    headroom: float
    limit: float
    fit: int


def _fit_count(headroom: float, per_vm: float) -> int:
    """VMs `headroom` admits at `per_vm` cost each, never negative."""
    if per_vm <= 0:
        return 0
    return max(0, int(headroom // per_vm))


class _CapacityReadFailed(Exception):
    """A metric-fit read was skipped this pass (transient, not confirmed)."""


async def _global_metric_fit(
    capacity: CapacityClient, vcpus: float
) -> _MetricFit | None:
    """`CPUS_ALL_REGIONS` caps every region at once (180); None means unbounded.
    Transient read → `_CapacityReadFailed`; a denied read is a config fault."""
    try:
        project = await capacity.project_quotas()
    except Exception as exc:  # noqa: BLE001 -- provider errors are skippable here
        _refuse_if_denied("the project", exc)
        logger.debug("project quota read failed: %s", exc)
        raise _CapacityReadFailed from exc
    row = project.get(GLOBAL_CPUS_METRIC)
    if row is None:
        return None
    limit, usage = row
    headroom = limit - usage
    return _MetricFit(GLOBAL_CPUS_METRIC, headroom, limit, _fit_count(headroom, vcpus))


def _quota_row(
    quotas: dict[str, tuple[float, float]], region: str, metric: str
) -> tuple[float, float]:
    row = quotas.get(metric)
    if row is None:
        raise PlacementConfigError(f"region {region!r} reports no {metric!r} quota row")
    return row


def _headroom(
    quotas: dict[str, tuple[float, float]], region: str, metric: str
) -> float:
    limit, usage = _quota_row(quotas, region, metric)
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


def quota_paced_payload(
    candidate: EligibleCandidate, group_size: int
) -> dict[str, Any] | None:
    """The `quota_paced` JSON a placement decision persists for `candidate`
    against a group of `group_size` VMs; None on a full fit (180)."""
    if candidate.pacing is None:
        return None
    return {
        "metric": candidate.pacing.metric,
        "headroom": candidate.pacing.headroom,
        "limit": candidate.pacing.limit,
        "wave_size": candidate.available_vm_count,
        "group_size": group_size,
    }


def is_zero_wave(quota_paced: dict[str, Any] | None) -> bool:
    """True when a decision's pacing marker confirms no candidate fits even
    one VM (fpFEQ): the shared shape a runner must never create a job on."""
    return quota_paced is not None and quota_paced.get("wave_size") == 0


_EPOCH = datetime.min.replace(tzinfo=UTC)


def _with_stockouts(
    candidate: EligibleCandidate, stockouts: Mapping[tuple[str, str], datetime]
) -> EligibleCandidate:
    """Unmarked zones first in declared order, then marked ones oldest mark first;
    the candidate is stocked out only when every zone is marked for its shape."""
    marks = {z: stockouts.get((z, candidate.machine_type)) for z in candidate.zones}
    unmarked = [z for z in candidate.zones if marks[z] is None]
    marked = sorted(
        (z for z in candidate.zones if marks[z] is not None),
        key=lambda z: marks[z] or _EPOCH,
    )
    oldest = marks[marked[0]] if marked and not unmarked else None
    return candidate.model_copy(
        update={"zones": unmarked + marked, "stocked_out_at": oldest}
    )


async def group_eligible_candidates(
    settings: GcpBatchSettings,
    capacity: CapacityClient,
    *,
    requested_machine_type: str | None,
    vm_count: int,
    provisioning_model: str = "STANDARD",
    boot_disk_gb: int | None = None,
    stockouts: Mapping[tuple[str, str], datetime] | None = None,
) -> list[EligibleCandidate]:
    """Ranked by available_vm_count descending (183) among unmarked candidates;
    stocked-out ones stay eligible behind them, oldest mark first (2026-09-28)."""
    lists = [try_list(c, requested_machine_type) for c in settings.placements]
    by_type: dict[str, dict[int, EligibleCandidate]] = {}
    for machine_type in dict.fromkeys(m for tl in lists for m in tl):
        found = await eligible_candidates(
            settings,
            capacity,
            machine_type=machine_type,
            vm_count=vm_count,
            provisioning_model=provisioning_model,
            boot_disk_gb=boot_disk_gb,
        )
        by_type[machine_type] = {
            e.index: _with_stockouts(e, stockouts or {}) for e in found
        }
    out: list[EligibleCandidate] = []
    for index, machine_types in enumerate(lists):
        candidates = [by_type[m][index] for m in machine_types if index in by_type[m]]
        if candidates:
            # An unmarked shape beats a marked one with more quota room.
            out.append(
                max(
                    candidates,
                    key=lambda e: (e.stocked_out_at is None, e.available_vm_count),
                )
            )
    out.sort(
        key=lambda e: (
            e.stocked_out_at is not None,
            e.stocked_out_at or _EPOCH,
            -e.available_vm_count,
            e.index,
        )
    )
    return out


async def eligible_candidates(
    settings: GcpBatchSettings,
    capacity: CapacityClient,
    *,
    machine_type: str,
    vm_count: int,
    provisioning_model: str = "STANDARD",
    boot_disk_gb: int | None = None,
) -> list[EligibleCandidate]:
    """Ranked by capacity (183), filtered to zones offering `machine_type` with room
    for one VM or more (180: partial fits are eligible)."""
    metric = quota_metric_for(machine_type, provisioning_model)
    vcpus = machine_vcpus(machine_type)
    try:
        global_fit = await _global_metric_fit(capacity, vcpus)
    except _CapacityReadFailed:
        logger.debug("global quota read failed; deferring eligibility (frlM_)")
        return []  # unknown project cap: poll again rather than launch unbound
    if global_fit is not None and global_fit.fit <= 0:
        logger.warning(
            "%s has %.0f vCPUs of headroom (limit %.0f); %s needed for even one "
            "%s: raise %s before this group can place any",
            GLOBAL_CPUS_METRIC,
            global_fit.headroom,
            global_fit.limit,
            vcpus,
            machine_type,
            GLOBAL_CPUS_METRIC,
        )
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
        cpu_limit, cpu_usage = _quota_row(quotas, candidate.region, regional)
        instances_limit, instances_usage = _quota_row(
            quotas, candidate.region, INSTANCES_METRIC
        )
        disk_limit, disk_usage = _quota_row(quotas, candidate.region, BOOT_DISK_METRIC)
        fits = [
            _MetricFit(
                regional,
                cpu_limit - cpu_usage,
                cpu_limit,
                _fit_count(cpu_limit - cpu_usage, vcpus),
            ),
            _MetricFit(
                INSTANCES_METRIC,
                instances_limit - instances_usage,
                instances_limit,
                _fit_count(instances_limit - instances_usage, 1),
            ),
            _MetricFit(
                BOOT_DISK_METRIC,
                disk_limit - disk_usage,
                disk_limit,
                _fit_count(
                    disk_limit - disk_usage, boot_disk_gb or settings.boot_disk_gb
                ),
            ),
        ]
        if global_fit is not None:
            fits.append(global_fit)
        # A tie prefers the global metric (fobSy): it binds every other region
        # too, so it is the one worth raising, not whichever row sorts first.
        binding = min(fits, key=lambda f: (f.fit, f.metric != GLOBAL_CPUS_METRIC))
        available = min(binding.fit, vm_count)
        if available <= 0:
            return None
        pacing = (
            QuotaPacing(
                metric=binding.metric,
                headroom=binding.headroom,
                limit=binding.limit,
            )
            if available < vm_count
            else None
        )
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
            available_vm_count=available,
            pacing=pacing,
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
    # Ranked by capacity descending (183): a full fit always beats a partial
    # one; declared order (the enumerate index) is the tie-break only.
    out.sort(key=lambda e: (-e.available_vm_count, e.index))
    return out


async def _offered_shapes(
    settings: GcpBatchSettings, capacity: CapacityClient, requested: str | None
) -> tuple[set[str], bool]:
    """Shapes some zone conclusively offers, plus whether any probe failed."""
    reads = asyncio.Semaphore(CAPACITY_READ_CONCURRENCY)

    async def probe(zone: str, machine_type: str) -> tuple[str, object]:
        async with reads:
            try:
                return machine_type, await capacity.machine_type_offered(
                    zone, machine_type
                )
            except Exception as exc:  # noqa: BLE001 -- a failed probe is unknown
                _refuse_if_denied(f"zone {zone}", exc)  # frvNv: a 403 is a config fault
                return machine_type, exc

    pairs = [
        (zone, shape)
        for candidate in settings.placements
        for shape in try_list(candidate, requested)
        for zone in candidate.zones
    ]
    results = await asyncio.gather(*(probe(z, t) for z, t in pairs))
    offered = {shape for shape, ok in results if ok is True}
    # frrj2: a region-level (zoneless) candidate places without an offering probe.
    offered |= {
        shape
        for candidate in settings.placements
        if not candidate.zones
        for shape in try_list(candidate, requested)
    }
    failed = any(isinstance(ok, BaseException) for _, ok in results)
    return offered, failed


async def offered_anywhere(
    settings: GcpBatchSettings, capacity: CapacityClient, requested: str | None
) -> bool:
    """False only when every shape the try-lists may place is conclusively
    unoffered everywhere (frGTt, frlNG); a failed probe never refuses."""
    if not any(c.zones for c in settings.placements):
        return True
    offered, failed = await _offered_shapes(settings, capacity, requested)
    return bool(offered) or failed


async def global_pacing_holds(
    settings: GcpBatchSettings,
    capacity: CapacityClient,
    requested_machine_type: str | None,
    group_size: int,
) -> bool:
    """True while `CPUS_ALL_REGIONS` admits the whole paced group under no shape
    the runner may place (frXXq, frd5b); a failed read stays conservative."""
    shapes = {
        t for c in settings.placements for t in try_list(c, requested_machine_type)
    }
    if any(c.zones for c in settings.placements):
        offered, _ = await _offered_shapes(settings, capacity, requested_machine_type)
        shapes &= offered  # frips: an unoffered fallback cannot release the hold
    if not shapes:
        return True
    try:
        fit = await _global_metric_fit(capacity, min(machine_vcpus(t) for t in shapes))
    except _CapacityReadFailed:
        return True  # conservative on a transient read
    return fit is not None and fit.fit < max(group_size, 1)


class BindingMetric(NamedTuple):
    """`binding_metric()`'s verdict, plus the binding row's own headroom and
    limit (fpFES) so a zero-wave marker can persist the real numbers."""

    metric: str | None
    headroom: float = 0.0
    limit: float = 0.0
    #: Quota fits and a zone offers the type: an empty eligibility sweep is stale.
    eligible_now: bool = False


async def binding_metric(
    settings: GcpBatchSettings,
    capacity: CapacityClient,
    *,
    requested_machine_type: str | None,
    provisioning_model: str = "STANDARD",
    boot_disk_gb: int | None = None,
) -> BindingMetric:
    """The metric holding every candidate at zero (183, fpFEO): a real metric means
    raise it, `UNKNOWN_METRIC` means wait, None means stockout with quota to spare."""
    blocking: str | None = None
    blocking_row = _MetricFit("", 0.0, 0.0, 0)
    inconclusive = False
    headroom_confirmed = False
    eligible_now = False
    reads = asyncio.Semaphore(CAPACITY_READ_CONCURRENCY)

    async def offered_in(zone: str, machine_type: str) -> bool:
        async with reads:
            return await capacity.machine_type_offered(zone, machine_type)

    for candidate in settings.placements:
        for machine_type in try_list(candidate, requested_machine_type):
            vcpus = machine_vcpus(machine_type)
            metric = quota_metric_for(machine_type, provisioning_model)
            try:
                global_fit = await _global_metric_fit(capacity, vcpus)
            except _CapacityReadFailed:
                inconclusive = True
                continue
            if global_fit is not None and global_fit.fit <= 0:
                if blocking is None:
                    blocking, blocking_row = GLOBAL_CPUS_METRIC, global_fit
                elif blocking != GLOBAL_CPUS_METRIC:
                    blocking = ""
                continue
            try:
                quotas = await capacity.region_quotas(candidate.region)
            except Exception as exc:  # noqa: BLE001 -- an unread region is inconclusive
                logger.debug(
                    "binding-metric read for %s failed: %s", candidate.region, exc
                )
                inconclusive = True
                continue
            regional = metric
            if regional not in quotas and provisioning_model.upper() == "SPOT":
                regional = quota_metric_for(machine_type)
            try:
                cpu_limit, cpu_usage = _quota_row(quotas, candidate.region, regional)
                inst_limit, inst_usage = _quota_row(
                    quotas, candidate.region, INSTANCES_METRIC
                )
                disk_limit, disk_usage = _quota_row(
                    quotas, candidate.region, BOOT_DISK_METRIC
                )
            except PlacementConfigError:
                inconclusive = True
                continue
            fits = [
                _MetricFit(
                    regional,
                    cpu_limit - cpu_usage,
                    cpu_limit,
                    _fit_count(cpu_limit - cpu_usage, vcpus),
                ),
                _MetricFit(
                    INSTANCES_METRIC,
                    inst_limit - inst_usage,
                    inst_limit,
                    _fit_count(inst_limit - inst_usage, 1),
                ),
                _MetricFit(
                    BOOT_DISK_METRIC,
                    disk_limit - disk_usage,
                    disk_limit,
                    _fit_count(
                        disk_limit - disk_usage, boot_disk_gb or settings.boot_disk_gb
                    ),
                ),
            ]
            binding = min(fits, key=lambda f: f.fit)
            if binding.fit <= 0:
                if blocking is None:
                    blocking, blocking_row = binding.metric, binding
                elif blocking != binding.metric:
                    blocking = ""  # differing metrics block different candidates
                continue
            # Quota clears here; only a confirmed stockout in every zone keeps this
            # type at zero, and a failed probe is unconfirmed (fpFEN, fpFEO).
            if not candidate.zones:
                headroom_confirmed = True
                eligible_now = True  # frvNt: region-level placement needs no probe
                continue
            offered = await asyncio.gather(
                *(offered_in(z, machine_type) for z in candidate.zones),
                return_exceptions=True,
            )
            for zone, ok in zip(candidate.zones, offered, strict=True):
                if isinstance(ok, BaseException):
                    _refuse_if_denied(f"zone {zone}", ok)  # frvNv
            if any(isinstance(ok, BaseException) for ok in offered):
                inconclusive = True
                continue
            if any(ok is True for ok in offered):
                eligible_now = True  # quota and an offered zone: eligible (frL_R)
            # Confirmed headroom here means stockout elsewhere, decided only after
            # every candidate is checked (fo2VG, fo2ls).
            headroom_confirmed = True
    if inconclusive:
        return BindingMetric(UNKNOWN_METRIC)
    if headroom_confirmed:
        return BindingMetric(None, eligible_now=eligible_now)
    if not blocking:
        return BindingMetric(None)
    return BindingMetric(blocking, blocking_row.headroom, blocking_row.limit)
