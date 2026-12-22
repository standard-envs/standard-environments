"""What a machine type's name gives a VM, and the type each job's need launches on,
read once for the runner that launches it and the placement that counts it."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from decimal import Decimal

from ge_core.gcp_batch.gpus import (
    GpuRequest,
    GpuUnavailable,
    builtin_memory_mib,
    builtin_vcpus,
    gpu_of,
    gpu_shapes,
    machine_of,
)
from ge_core.gcp_batch.shape import MEMORY_MIB_PER_VCPU, LaunchNeed, sized_like, sizes


class PlacementConfigError(ValueError):
    """An unmapped machine family or a denied capacity read: a configuration fault,
    never zero headroom (KTD10); a missing quota row is `QuotaRowAbsent`."""


#: Family prefix -> regional CPU quota metric (KTD10). Add a row, never a branch.
#: None: the family draws on no CPU row; its GPU rows bind it (G2, A2).
QUOTA_METRIC_BY_FAMILY: dict[str, str | None] = {
    "e2": "CPUS",
    "n1": "CPUS",
    "f1": "CPUS",
    "g1": "CPUS",
    "n2": "N2_CPUS",
    "n2d": "N2D_CPUS",
    "c2": "C2_CPUS",
    "c2d": "C2D_CPUS",
    "c3": "C3_CPUS",
    "g2": None,
    "a2": None,
}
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
#: A shared-core custom size is billed this fraction of a vCPU, not the 2 its guest
#: sees (Google's general-purpose VM pricing page, read 2026-12-22).
SHARED_CORE_CUSTOM_BILLED: dict[str, Decimal] = {
    "micro": Decimal("0.25"),
    "small": Decimal("0.5"),
    "medium": Decimal(1),
}
#: Google's shared-core custom names: the size stands where others name vCPUs.
SHARED_CORE_CUSTOM = re.compile(
    rf"e2-custom-(?P<size>{'|'.join(SHARED_CORE_CUSTOM_BILLED)})-(?P<mb>[0-9]+)"
)


def machine_family(machine_type: str) -> str:
    """`n2-standard-4` -> `n2`; a GPU shape's family is its machine's."""
    return machine_of(machine_type).split("-", 1)[0]


def quota_metric_for(
    machine_type: str, provisioning_model: str = "STANDARD"
) -> str | None:
    """The regional CPU row `machine_type` draws on; None for a GPU-only family."""
    family = machine_family(machine_type)
    spot = provisioning_model.upper() == "SPOT"
    if spot and QUOTA_METRIC_BY_FAMILY.get(family, "") is not None:
        return PREEMPTIBLE_METRIC
    try:
        return QUOTA_METRIC_BY_FAMILY[family]
    except KeyError:
        raise PlacementConfigError(
            f"machine family {family!r} of {machine_type!r} has no quota metric row"
        ) from None


def machine_vcpus(machine_type: str) -> int:
    """`e2-standard-4` -> 4; a custom shape counts the segment right after `custom`."""
    machine_type = machine_of(machine_type)
    if machine_type in SHARED_CORE_VCPUS:
        return SHARED_CORE_VCPUS[machine_type]
    if shared := SHARED_CORE_CUSTOM.fullmatch(machine_type):
        return SHARED_CORE_VCPUS[f"e2-{shared['size']}"]
    built_in = builtin_vcpus(machine_type)
    if built_in is not None:
        return built_in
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


def machine_memory_mb(machine_type: str) -> int:
    """Read explicit RAM from a custom shape, including its optional `-ext` suffix."""
    machine_type = machine_of(machine_type)
    match = SHARED_CORE_CUSTOM.fullmatch(machine_type) or re.fullmatch(
        r"(?:[a-z][a-z0-9]*-)?custom-[0-9]+-(?P<mb>[0-9]+)(?:-ext)?", machine_type
    )
    if match is None or int(match["mb"]) < 1:
        raise PlacementConfigError(
            f"machine type {machine_type!r} has no explicit custom memory"
        )
    return int(match["mb"])


@dataclass(frozen=True, slots=True)
class MachineShape:
    """What one machine type gives an attempt."""

    vcpus: int
    memory_mib: int


def machine_shape(machine_type: str) -> MachineShape | None:
    """The shape of *machine_type*, or None when its family has no row (unpriced)."""
    try:
        vcpus = machine_vcpus(machine_type)
    except PlacementConfigError:
        return None
    base = machine_type.partition("+")[0]
    if "-custom-" in base or base.startswith("custom-"):
        try:
            return MachineShape(vcpus, machine_memory_mb(base))
        except PlacementConfigError:
            return None
    memory = builtin_memory_mib(base)
    if memory is not None:
        return MachineShape(vcpus, memory)
    family, _, rest = base.partition("-")
    ratio = MEMORY_MIB_PER_VCPU.get((family, rest.partition("-")[0]))
    return MachineShape(vcpus, vcpus * ratio) if ratio is not None else None


def fit_to(shape: str, derived: str) -> str | None:
    """The smallest type of *shape*'s family holding the *derived* type, up or down;
    a family with no sizing row keeps *shape* only when it holds vCPUs and memory."""
    # `machine_shape` reads custom and c2 memory; `type_memory_mib` reads it as 0.
    need = machine_shape(derived)
    cpus, mib = (need.vcpus, need.memory_mib) if need else (machine_vcpus(derived), 0)
    # Highcpu types are not sizing steps, so a shape equal to the sized type is kept.
    if sizes(shape) and shape != derived:
        return sized_like(shape, cpus, mib)
    held = machine_shape(shape)
    holds = held is not None and held.vcpus >= cpus and held.memory_mib >= mib
    return shape if holds else None


def launch_type(need: LaunchNeed, base: str) -> str | None:
    """*base*'s family type holding *need*: *base* when nothing is declared or no row
    sizes the family, None when no type there holds it and `submit` refuses it."""
    if not (need.cpus or need.memory_mib):
        return base
    sized = need.sized(base)
    # A family with no sizing row keeps the configured default.
    if sized is None and sizes(base):
        return None
    # A named type no family row sizes runs only when it holds the need itself.
    if need.floor and sized is None:
        held = machine_shape(base)
        if held is None or held.vcpus < need.cpus or held.memory_mib < need.memory_mib:
            return None
    return sized or base


def _own_launch(need: LaunchNeed, own: str, machine_type: str) -> str | None:
    """The type a sibling launches when its group is of the other kind of shape than
    it is; None when no type of its CPU family holds a CPU sibling."""
    launched = need.submitted_on
    gpu = gpu_of(own)
    if gpu is None:
        # It keeps the family it launched in (`submitted_on`, else a resized `floor`).
        if launched is not None and gpu_of(launched) is None:
            return launched_on(replace(need, own_type=None), launched)
        return launched_on(
            replace(need, own_type=None, submitted_on=None), need.floor or own
        )
    if need.floor is not None or (launched is not None and gpu_of(launched)):
        return own  # a named shape, or one it launched on, stays as it is
    # An unnamed GPU job takes the host `phase_shapes` sizes to its CPU group's vCPUs.
    # One already submitted follows by candidate instead; the need cannot say (#2322).
    kept = need.own_gpu_types
    types = (gpu.gpu_type,) if kept is None else tuple(filter(None, kept.split(",")))
    try:
        return gpu_shapes(
            GpuRequest(count=gpu.gpus, types=types),
            vcpus=machine_vcpus(launched or machine_type),
        )[0]
    except GpuUnavailable:
        # Review finding shown invalid: a GPU sibling with no host at the group's vCPUs
        # counts as stored, so its GPU row is checked. A fresh submit refuses it loudly,
        # an already-submitted sibling just follows, and the need cannot say which.
        # Dropping it would lose its quota check silently (#2322).
        return own


def launched_on(need: LaunchNeed, machine_type: str) -> str | None:
    """The type *need* launches when its group places on *machine_type*, as `submit`
    and the group's follow size it; None when no type there holds it."""
    own = need.own_type
    if own is not None and (gpu_of(own) is None) != (gpu_of(machine_type) is None):
        # The runner follows a group of the other kind of shape as a candidate only
        # (`_fitted`), so this sibling keeps its own type, not the group's.
        return _own_launch(need, own, machine_type)
    # A GPU shape keeps its own size, as the runner never sizes one.
    if gpu_of(machine_type) is not None:
        return machine_type
    if need.floor is None and need.submitted_on is not None:
        derived = launch_type(need, need.submitted_on)
        # A launched job counts as its follow launches: a resized one fits its own type
        # (`_SizedSiblingObserver`), one that kept the group's type takes each type.
        if derived is not None and derived != need.submitted_on:
            # Review finding shown invalid: a follow keeps a type `fit_to` cannot size.
            # `_SizedSiblingObserver._fitted` answers the group's type, and `_requeue`
            # passes it as `also` to `_positions`, so the sibling launches on it.
            return fit_to(machine_type, derived) or machine_type
        return machine_type
    if need.floor is None:
        return launch_type(need, machine_type)
    derived = launch_type(need, need.floor)
    return None if derived is None else fit_to(machine_type, derived)


LaunchResolver = Callable[[LaunchNeed, str], str | None]


def launch_resolver() -> LaunchResolver:
    """Reuse exact sibling/type calculations for one placement decision."""
    # Review finding shown invalid: PR 2321 records the repeated 3,000-need baseline,
    # cache state, layer timings and acceptance target measured before this change.
    resolved: dict[tuple[LaunchNeed, str], str | None] = {}

    def resolve(need: LaunchNeed, machine_type: str) -> str | None:
        """Return the launch type calculated for this pair."""
        key = (need, machine_type)
        if key not in resolved:
            resolved[key] = launched_on(need, machine_type)
        return resolved[key]

    return resolve


#: One launch a group's siblings make: its type and boot disk, and how many make it.
Launches = list[tuple[tuple[str, int], int]]


def launches(
    machine_type: str,
    disk_gb: int,
    vm_count: int,
    needs: Mapping[LaunchNeed, int] | None,
    *,
    resolve: LaunchResolver | None = None,
) -> Launches:
    """Each distinct launch on *machine_type*, smallest first, leaving out a sibling no
    type there holds; without *needs* (each with its sibling count), all *vm_count*."""
    if not needs:
        return [((machine_type, disk_gb), vm_count)]
    resolve = resolve or launched_on
    counts: Counter[tuple[str, int]] = Counter()
    for need, siblings in needs.items():
        if (launched := resolve(need, machine_type)) is not None:
            counts[(launched, need.boot_disk_gb or disk_gb)] += siblings
    return sorted(counts.items(), key=lambda s: (machine_vcpus(s[0][0]), s[0][1]))


def placeable(
    needs: Mapping[LaunchNeed, int] | None,
    machine_types: Iterable[str],
    *,
    resolve: LaunchResolver | None = None,
) -> Mapping[LaunchNeed, int] | None:
    """*needs*, or None when no type of *machine_types* holds any of them: each then
    counts at the placed type, so its own `submit` refuses it rather than it waiting."""
    types = list(machine_types)
    resolve = resolve or launched_on
    if needs and not any(resolve(n, t) for n in needs for t in types):
        return None
    return needs


def hosting(
    needs: Mapping[LaunchNeed, int] | None,
    machine_types: Iterable[str],
    *,
    resolve: LaunchResolver | None = None,
) -> list[str]:
    """The *machine_types* that hold every sibling one of them can, so no sibling is
    placed where its `submit` must refuse it; all of them when no one type does."""
    types = list(machine_types)
    resolve = resolve or launched_on
    held = [n for n in needs or () if any(resolve(n, t) for t in types)]
    return [t for t in types if all(resolve(n, t) for n in held)] or types
