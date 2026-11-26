"""GPU shapes: one registry row per type. Attached is `+accelerator:count`.
G2 and A2 shapes are the plain machine type.
"""

from __future__ import annotations

import tomllib
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any, NamedTuple

from pydantic import BaseModel, ConfigDict, Field

from ge_core.gcp_batch.manifest import BatchPhase

__all__ = [
    "DEFAULT_GPU_TYPES",
    "GLOBAL_GPUS_METRIC",
    "GPU_OFFERINGS",
    "GpuOffering",
    "GpuRequest",
    "GpuUnavailable",
    "ShapeGpu",
    "attached_shape",
    "builtin_memory_mib",
    "builtin_vcpus",
    "gpu_of",
    "gpu_requests",
    "gpu_shapes",
    "machine_of",
    "task_gpu_requests",
    "zones_for",
]

#: The project-wide cap every GPU in every region draws on.
GLOBAL_GPUS_METRIC = "GPUS_ALL_REGIONS"


class GpuUnavailable(ValueError):
    """No registered GCP GPU offering satisfies a task's declared GPUs."""


class GpuRequest(BaseModel):
    """One phase's declared `gpus` and `gpu_types`; no types: `DEFAULT_GPU_TYPES`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    count: int = Field(ge=1)
    types: tuple[str, ...] = ()


class GpuOffering(NamedTuple):
    """How GCP sells one GPU type: the accelerator, its quota rows, and its VMs."""

    accelerator: str
    quota_metric: str
    preemptible_metric: str
    #: GPU count -> machine types that can hold that many, smallest first.
    machine_types: Mapping[int, tuple[str, ...]]
    #: True: Batch takes an `accelerators` block (N1); False: the type implies it (G2,
    #: A2).
    attached: bool
    #: Zones that sell this GPU. Empty: every zone the candidate already lists.
    zones: tuple[str, ...] = ()
    # Review finding shown invalid: nothing in this repo unpacks a `GpuOffering` (its
    # users read fields by name), so a last field with a default changes no caller.
    #: Machine type -> its own zones, for a type sold in fewer zones than `zones`.
    type_zones: Mapping[str, tuple[str, ...]] = MappingProxyType({})


_N1 = tuple(f"n1-standard-{n}" for n in (1, 2, 4, 8, 16, 32))
#: A2 types, whose name counts GPUs, not vCPUs: name -> (GPUs, vCPUs, MiB), as
#: `gcloud compute machine-types describe` reported them on 2026-11-25.
_A2_HIGH = {
    **{f"a2-highgpu-{n}g": (n, 12 * n, 85 * 1024 * n) for n in (1, 2, 4, 8)},
    "a2-megagpu-16g": (16, 96, 1360 * 1024),
}
_A2_ULTRA = {f"a2-ultragpu-{n}g": (n, 12 * n, 170 * 1024 * n) for n in (1, 2, 4, 8)}
_NAMED_SIZES: dict[str, tuple[int, int, int]] = {**_A2_HIGH, **_A2_ULTRA}
#: US zones selling `a2-highgpu`, and the fewer selling `a2-megagpu-16g`
#: (`gcloud compute machine-types list`, 2026-11-25).
_A2_MEGA_ZONES = ("us-central1-a", "us-central1-b", "us-central1-c", "us-central1-f")
_A2_HIGH_ZONES = (
    "us-central1-a",
    "us-central1-b",
    "us-central1-c",
    "us-central1-f",
    "us-east1-b",
    "us-west1-b",
    "us-west3-b",
    "us-west4-b",
)
_A2_ULTRA_ZONES = (
    "us-central1-a",
    "us-central1-c",
    "us-east4-c",
    "us-east5-a",
    "us-east5-b",
)


def _by_gpus(sizes: Mapping[str, tuple[int, int, int]]) -> dict[int, tuple[str, ...]]:
    """`GpuOffering.machine_types` for the types in `sizes`, so each is named once."""
    found: dict[int, tuple[str, ...]] = {}
    for name, (gpus, _, _) in sizes.items():
        found[gpus] = (*found.get(gpus, ()), name)
    return found


#: GPU type -> offering, cheapest first.
GPU_OFFERINGS: dict[str, GpuOffering] = {
    "T4": GpuOffering(
        accelerator="nvidia-tesla-t4",
        quota_metric="NVIDIA_T4_GPUS",
        preemptible_metric="PREEMPTIBLE_NVIDIA_T4_GPUS",
        machine_types={1: _N1, 2: _N1, 4: (*_N1, "n1-standard-64", "n1-standard-96")},
        attached=True,
    ),
    "L4": GpuOffering(
        accelerator="nvidia-l4",
        quota_metric="NVIDIA_L4_GPUS",
        preemptible_metric="PREEMPTIBLE_NVIDIA_L4_GPUS",
        machine_types={
            1: tuple(f"g2-standard-{n}" for n in (4, 8, 12, 16, 32)),
            2: ("g2-standard-24",),
            4: ("g2-standard-48",),
            8: ("g2-standard-96",),
        },
        attached=False,
    ),
    "A100": GpuOffering(
        accelerator="nvidia-tesla-a100",
        quota_metric="NVIDIA_A100_GPUS",
        preemptible_metric="PREEMPTIBLE_NVIDIA_A100_GPUS",
        machine_types=_by_gpus(_A2_HIGH),
        attached=False,
        zones=_A2_HIGH_ZONES,
        type_zones=MappingProxyType({"a2-megagpu-16g": _A2_MEGA_ZONES}),
    ),
    "A100-80GB": GpuOffering(
        accelerator="nvidia-a100-80gb",
        quota_metric="NVIDIA_A100_80GB_GPUS",
        preemptible_metric="PREEMPTIBLE_NVIDIA_A100_80GB_GPUS",
        machine_types=_by_gpus(_A2_ULTRA),
        attached=False,
        zones=_A2_ULTRA_ZONES,
    ),
}
#: What a task naming no `gpu_types` gets, in order; an A100 only when named.
#: Review finding shown invalid: A100-80GB left this default by design (#2790); T4
#: and L4 hold every count it held, and a task wanting an A2 names it.
DEFAULT_GPU_TYPES: tuple[str, ...] = ("T4", "L4")


class ShapeGpu(NamedTuple):
    """The GPUs a shape carries, read back from its spelling."""

    gpu_type: str
    offering: GpuOffering
    gpus: int

    def quota_metric(self, provisioning_model: str) -> str:
        """The regional GPU row this shape draws on under `provisioning_model`."""
        if provisioning_model.upper() == "SPOT":
            return self.offering.preemptible_metric
        return self.offering.quota_metric


def attached_shape(machine_type: str, accelerator: str, count: int) -> str:
    """The shape of `machine_type` with `count` x `accelerator` attached."""
    return f"{machine_type}+{accelerator}:{count}"


def machine_of(shape: str) -> str:
    """The Compute machine type of a shape, without any attached accelerator."""
    return shape.partition("+")[0]


def gpu_of(shape: str) -> ShapeGpu | None:
    """The GPUs `shape` carries, or None for a CPU shape."""
    base, _, attached = shape.partition("+")
    if attached:
        accelerator, _, raw_count = attached.partition(":")
        for gpu_type, offering in GPU_OFFERINGS.items():
            if offering.attached and offering.accelerator == accelerator:
                count = (
                    int(raw_count) if raw_count.isascii() and raw_count.isdigit() else 0
                )
                if count < 1:
                    raise GpuUnavailable(f"shape {shape!r} names no GPU count")
                return ShapeGpu(gpu_type, offering, count)
        raise GpuUnavailable(f"shape {shape!r} names unregistered {accelerator!r}")
    for gpu_type, offering in GPU_OFFERINGS.items():
        if offering.attached:
            continue
        for count, machine_types in offering.machine_types.items():
            if base in machine_types:
                return ShapeGpu(gpu_type, offering, count)
    return None


def builtin_vcpus(machine_type: str) -> int | None:
    """vCPUs of a `_NAMED_SIZES` type (an A2), else None."""
    size = _NAMED_SIZES.get(machine_of(machine_type))
    return None if size is None else size[1]


def builtin_memory_mib(machine_type: str) -> int | None:
    """Host MiB of a `_NAMED_SIZES` type (an A2), else None."""
    size = _NAMED_SIZES.get(machine_of(machine_type))
    return None if size is None else size[2]


def _vcpus(machine_type: str) -> int:
    """vCPUs a registry machine type gives."""
    found = builtin_vcpus(machine_type)
    if found is not None:
        return found
    return int(machine_type.rsplit("-", 1)[1])


def zones_for(shapes: list[str]) -> tuple[str, ...] | None:
    """Union of the zones selling each shape, or None when any shape is unrestricted."""
    found: list[str] = []
    seen: set[str] = set()
    for shape in shapes:
        gpu = gpu_of(shape)
        if gpu is None or not gpu.offering.zones:
            return None
        offering = gpu.offering
        for zone in offering.type_zones.get(machine_of(shape), offering.zones):
            if zone not in seen:
                seen.add(zone)
                found.append(zone)
    return tuple(found)


def _canonical(gpu_type: str) -> str | None:
    """`t4`, `T4` and `nvidia-tesla-t4` all name the T4 row; None when unregistered."""
    wanted = gpu_type.strip().upper()
    for name, offering in GPU_OFFERINGS.items():
        if wanted in (name, offering.accelerator.upper()):
            return name
    return None


def gpu_shapes(request: GpuRequest, *, vcpus: int) -> list[str]:
    """Every registered shape for `request`, in the task's type order, each the
    smallest machine with `vcpus` or more; `GpuUnavailable` when none fits."""
    declared = request.types or DEFAULT_GPU_TYPES
    shapes: list[str] = []
    for gpu_type in dict.fromkeys(filter(None, map(_canonical, declared))):
        offering = GPU_OFFERINGS[gpu_type]
        sizes = offering.machine_types.get(request.count, ())
        machine = next((m for m in sizes if _vcpus(m) >= vcpus), None)
        if machine is None:
            continue
        shapes.append(
            attached_shape(machine, offering.accelerator, request.count)
            if offering.attached
            else machine
        )
    if not shapes:
        raise GpuUnavailable(
            f"no registered GCP GPU offers {request.count} x "
            f"{'/'.join(declared)} with {vcpus} vCPUs; registered: "
            f"{'/'.join(GPU_OFFERINGS)}"
        )
    return shapes


def _request(environment: Any) -> GpuRequest | None:
    """A Harbor `EnvironmentConfig`'s GPU declaration, or None when it needs none."""
    if environment is None or not environment.gpus:
        return None
    return GpuRequest(count=environment.gpus, types=tuple(environment.gpu_types or ()))


def task_gpu_requests(task_toml: str) -> dict[str, GpuRequest]:
    """Phase -> declared GPUs; the grader reads Harbor's own verifier-env choice."""
    # Imported here: a base `ge_core` import must not need harbor.
    from harbor.models.task.config import TaskConfig
    from harbor.models.task.verifier_mode import resolve_effective_verifier_env_config

    raw = tomllib.loads(task_toml)
    # Only the tables that decide GPUs: an unrelated field never refuses a task.
    config = TaskConfig.model_validate(
        {key: raw[key] for key in ("environment", "verifier") if key in raw}
    )
    found = {
        BatchPhase.AGENT.value: _request(config.environment),
        BatchPhase.GRADER.value: _request(
            resolve_effective_verifier_env_config(config, None)
        ),
    }
    return {phase: request for phase, request in found.items() if request is not None}


def gpu_requests(environment_kwargs: Mapping[str, Any]) -> dict[str, GpuRequest]:
    """The `gpus` sandbox kwarg admission wrote, parsed; empty for a CPU job."""
    raw = environment_kwargs.get("gpus") or {}
    if not isinstance(raw, Mapping):
        raise GpuUnavailable("sandbox kwargs gpus must map phase -> request")
    return {str(phase): GpuRequest.model_validate(body) for phase, body in raw.items()}
