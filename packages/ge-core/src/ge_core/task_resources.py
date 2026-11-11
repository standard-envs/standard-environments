"""Freeze a task's CPU, memory and disk before a VM lane picks a machine size."""

from __future__ import annotations

import contextlib
import math
import re
import tomllib
from collections.abc import Callable, Iterator
from typing import Literal

from harbor.models.task.config import TaskConfig, TaskOS
from pydantic import BaseModel, ConfigDict, Field

from ge_core.harbor.compose_networks import (
    dedicated_verifier_phases,
    egress_controlled_phases,
    privileged_environment_unlocked,
    validate_compose_networks,
)
from ge_core.task_tree import TaskPath


class Resources(BaseModel):
    """A task's frozen size: the largest phase's CPU, memory and disk."""

    model_config = ConfigDict(frozen=True)
    vcpus: int = Field(ge=1)
    memory_mib: int = Field(ge=512)
    disk_gib: int = Field(default=100, ge=100)
    architecture: Literal["x86_64"] = "x86_64"


def _memory_mib(value: object) -> int:
    """Return a Compose memory value (bytes or a `512m`-style size) in MiB."""
    if isinstance(value, int) and not isinstance(value, bool):
        return math.ceil(value / 1024**2)
    match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)([bkmg])(?:i?b)?", str(value).lower())
    if match is None:
        raise ValueError("compose memory must be a resolved byte size")
    scale = {"b": 1, "k": 1024, "m": 1024**2, "g": 1024**3}[match[2]]
    return math.ceil(float(match[1]) * scale / 1024**2)


def _cpus(value: object, floor: float) -> float:
    """A Compose CPU limit, at least *floor*; ValueError unless a positive number."""
    if not isinstance(value, (str, float, int)) or isinstance(value, bool):
        raise ValueError("compose CPU must be a resolved number")
    cpus = float(value)
    if not math.isfinite(cpus) or cpus <= 0:
        raise ValueError("compose resources must be positive resolved numbers")
    return max(cpus, floor)


def _mebibytes(value: object, floor: int) -> int:
    """A Compose memory limit in MiB, at least *floor*; ValueError unless positive."""
    memory = _memory_mib(value)
    if memory <= 0:
        raise ValueError("compose resources must be positive resolved numbers")
    return max(memory, floor)


@contextlib.contextmanager
def _skipping(
    unreadable: Callable[[str, str], None] | None, name: str, field: str
) -> Iterator[None]:
    """Let a bad limit pass once *unreadable* has been told its service and field."""
    try:
        yield
    except (ValueError, OverflowError):
        if unreadable is None:
            raise
        unreadable(name, field)


def compose_demand(
    document: object,
    cpus: int,
    memory: int,
    *,
    unlimited: tuple[float, int] = (2.0, 4096),
    unreadable: Callable[[str, str], None] | None = None,
) -> tuple[int, int]:
    """Sum a Compose document's services into (CPUs, MiB), floored at the ask; a sidecar
    with no limit counts *unlimited*, a bad one raises or is told to *unreadable*."""
    if not isinstance(document, dict) or document.get("include"):
        raise ValueError("compose resources require a self-contained service map")
    services = document.get("services", {})
    if not isinstance(services, dict):
        raise ValueError("compose requires a service map")
    total_cpus, total_memory = (0.0, 0) if "main" in services else (float(cpus), memory)
    for name, service in services.items():
        if not isinstance(service, dict) or service.get("extends"):
            raise ValueError("compose resources cannot resolve extended services")
        deploy = service.get("deploy") or {}
        if not isinstance(deploy, dict):
            raise ValueError("compose deploy must be a map")
        resource_limits = deploy.get("resources") or {}
        if not isinstance(resource_limits, dict):
            raise ValueError("compose resource limits must be a map")
        limits = resource_limits.get("limits") or {}
        if not isinstance(limits, dict):
            raise ValueError("compose limits must be a map")
        main = name == "main"
        cpu, mem = (float(cpus), memory) if main else unlimited
        floor_cpu, floor_mem = (float(cpus), memory) if main else (0.0, 0)
        if "cpus" in service or "cpus" in limits:
            with _skipping(unreadable, name, "cpus"):
                cpu = _cpus(service.get("cpus", limits.get("cpus")), floor_cpu)
        if (value := service.get("mem_limit", limits.get("memory"))) is not None:
            with _skipping(unreadable, name, "memory"):
                mem = _mebibytes(value, floor_mem)
        replicas = service.get("scale", deploy.get("replicas", 1))
        if type(replicas) is not int or replicas < 1:
            raise ValueError("compose resources must be positive resolved numbers")
        total_cpus += cpu * replicas
        total_memory += mem * replicas
    return max(cpus, math.ceil(total_cpus)), max(memory, total_memory)


def _compose_resources(
    root: TaskPath, phase: str, cpus: int, memory: int
) -> tuple[int, int]:
    """Sum one phase's Compose services into (CPUs, MiB), floored at the task's ask."""
    for name in ("docker-compose.yaml", "docker-compose.yml"):
        path = root / phase / name
        if not path.is_file():
            continue
        # Review (Gitar, PR 1256): stored bundle views keep fetched task.toml
        # bytes in ManifestTree.files; Docker start checks use local Paths,
        # so resolving each Compose role does not repeat remote downloads.
        egress = phase in egress_controlled_phases(root)
        document = validate_compose_networks(
            path,
            dedicated_verifier=phase in dedicated_verifier_phases(root),
            egress_controlled=name.endswith(".yaml") and egress,
            privileged_environment=name.endswith(".yaml")
            and privileged_environment_unlocked(root, phase, egress_controlled=egress),
        )
        cpus, memory = compose_demand(document, cpus, memory)
    return cpus, memory


def task_resources(root: TaskPath, *, image_bytes: int = 0) -> Resources:
    """Freeze the bundle at `root` into one VM size; ValueError when unsupported."""
    task = TaskConfig.model_validate(tomllib.loads((root / "task.toml").read_text()))
    environments = [task.environment]
    if task.verifier.environment is not None:
        environments.append(task.verifier.environment)
    if any(env.gpus or env.tpu or env.os != TaskOS.LINUX for env in environments):
        raise ValueError("VM lanes support CPU Linux tasks only")
    if any(
        (env.cpus is not None and env.cpus <= 0)
        or (env.memory_mb is not None and env.memory_mb <= 0)
        or (env.storage_mb is not None and env.storage_mb < 0)
        for env in environments
    ):
        raise ValueError("task resources must be positive")
    # Unspecified Harbor Docker resources are unlimited; GE freezes bounded defaults.
    phase_sizes = [
        _compose_resources(
            root,
            phase,
            env.cpus if env.cpus is not None else 2,
            env.memory_mb if env.memory_mb is not None else 4096,
        )
        for phase, env in (
            ("environment", task.environment),
            ("tests", task.verifier.environment or task.environment),
        )
    ]
    cpus = max(c for c, _ in phase_sizes)
    memory = max(m for _, m in phase_sizes)
    scratch = max(env.storage_mb or 0 for env in environments)
    # Reserve one CPU and 2 GiB for the host and its Docker daemon.
    host_cpus = 1 << math.ceil(math.log2(max(cpus + 1, (memory + 2048) / 8192)))
    host_memory = memory + 2048
    disk = max(100, math.ceil((scratch * 1024**2 + image_bytes * 2) / 1024**3) + 20)
    return Resources(vcpus=host_cpus, memory_mib=host_memory, disk_gib=disk)
