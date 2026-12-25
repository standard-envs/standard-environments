"""Sum a task Compose's service limits into the CPUs and memory a VM must hold."""

from __future__ import annotations

import contextlib
import math
import re
from collections.abc import Callable, Iterator, Mapping
from typing import Any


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


def service_limits(service: Mapping[str, Any]) -> dict[str, object]:
    """The `cpus` and `memory` limits a Compose service sets, as written, its own keys
    before `deploy`'s; ValueError for a `deploy` that is no map."""
    deploy = service.get("deploy") or {}
    if not isinstance(deploy, dict):
        raise ValueError("compose deploy must be a map")
    resource_limits = deploy.get("resources") or {}
    if not isinstance(resource_limits, dict):
        raise ValueError("compose resource limits must be a map")
    limits = resource_limits.get("limits") or {}
    if not isinstance(limits, dict):
        raise ValueError("compose limits must be a map")
    found: dict[str, object] = {}
    if "cpus" in service or "cpus" in limits:
        found["cpus"] = service.get("cpus", limits.get("cpus"))
    if (memory := service.get("mem_limit", limits.get("memory"))) is not None:
        found["memory"] = memory
    return found


def compose_demand(
    document: object,
    cpus: int,
    memory: int,
    *,
    unlimited: tuple[float, int] = (2.0, 4096),
    unreadable: Callable[[str, str], None] | None = None,
    unbounded: Callable[[str], None] | None = None,
) -> tuple[int, int]:
    """Sum services into (CPUs, MiB), floored at the ask; a missing sidecar limit takes
    *unlimited*, reported to *unbounded*; a bad one raises or goes to *unreadable*."""
    if not isinstance(document, dict) or document.get("include"):
        raise ValueError("compose resources require a self-contained service map")
    services = document.get("services", {})
    if not isinstance(services, dict):
        raise ValueError("compose requires a service map")
    total_cpus, total_memory = (0.0, 0) if "main" in services else (float(cpus), memory)
    for name, service in services.items():
        if not isinstance(service, dict) or service.get("extends"):
            raise ValueError("compose resources cannot resolve extended services")
        limits = service_limits(service)
        main = name == "main"
        cpu, mem = (float(cpus), memory) if main else unlimited
        floor_cpu, floor_mem = (float(cpus), memory) if main else (0.0, 0)
        read = set()
        if "cpus" in limits:
            with _skipping(unreadable, name, "cpus"):
                cpu = _cpus(limits["cpus"], floor_cpu)
                read.add("cpus")
        if "memory" in limits:
            with _skipping(unreadable, name, "memory"):
                mem = _mebibytes(limits["memory"], floor_mem)
                read.add("memory")
        # Review finding shown invalid: one missing limit leaves that resource
        # unbounded, so a memory limit alone does not bound a sidecar.
        if unbounded and not main and len(read) < 2:
            unbounded(name)
        replicas = service.get(
            "scale", (service.get("deploy") or {}).get("replicas", 1)
        )
        if type(replicas) is not int or replicas < 1:
            raise ValueError("compose resources must be positive resolved numbers")
        total_cpus += cpu * replicas
        total_memory += mem * replicas
    return max(cpus, math.ceil(total_cpus)), max(memory, total_memory)
