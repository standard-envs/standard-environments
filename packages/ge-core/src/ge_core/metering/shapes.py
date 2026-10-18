"""vCPU and memory of a Compute Engine machine type, read from its name.

Predefined shapes carry memory as a per-vCPU ratio of their family and class; the
next family is a row in `MEMORY_MIB_PER_VCPU`, never a branch.
"""

from __future__ import annotations

from dataclasses import dataclass

from ge_core.gcp_batch.placement import (
    PlacementConfigError,
    machine_memory_mb,
    machine_vcpus,
)

#: (family, class) -> MiB per vCPU, from Compute Engine's machine-family tables.
MEMORY_MIB_PER_VCPU: dict[tuple[str, str], int] = {
    ("e2", "standard"): 4096,
    ("e2", "highmem"): 8192,
    ("e2", "highcpu"): 1024,
    # The GPU hosts `gcp_batch.gpus` places (probe `2026-10-18-gpu-family-skus.txt`).
    ("n1", "standard"): 3840,
    ("g2", "standard"): 4096,
    ("n2", "standard"): 4096,
    ("n2", "highmem"): 8192,
    ("n2", "highcpu"): 1024,
    ("n2d", "standard"): 4096,
    ("n2d", "highmem"): 8192,
    ("n2d", "highcpu"): 1024,
    ("c2d", "standard"): 4096,
    ("c2d", "highmem"): 8192,
    ("c2d", "highcpu"): 2048,
    ("c2", "standard"): 4096,
    ("c3", "standard"): 4096,
    ("c3", "highmem"): 8192,
    ("c3", "highcpu"): 2048,
}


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
    family, _, rest = base.partition("-")
    ratio = MEMORY_MIB_PER_VCPU.get((family, rest.partition("-")[0]))
    return MachineShape(vcpus, vcpus * ratio) if ratio is not None else None
