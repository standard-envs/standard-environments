"""How many VMs a quota row's headroom admits, and how many of a group's siblings fit
the rows they all draw on, each at its own type and disk."""

from __future__ import annotations

from collections.abc import Callable
from typing import NamedTuple

from ge_core.gcp_batch.gpus import GLOBAL_GPUS_METRIC
from ge_core.gcp_batch.machine_types import Launches

#: The project-wide cap every region draws on; short here means short everywhere.
GLOBAL_CPUS_METRIC = "CPUS_ALL_REGIONS"
#: Project-wide caps: short here means short in every region at once.
GLOBAL_METRICS = frozenset({GLOBAL_CPUS_METRIC, GLOBAL_GPUS_METRIC})


class _MetricFit(NamedTuple):
    """One quota row converted into a VM count (180): how many `per_vm`-sized
    shares its headroom admits right now."""

    metric: str
    headroom: float
    limit: float
    fit: int
    #: What one VM draws from the row, so siblings of other sizes can share it.
    per_vm: float = 0.0


def _fit_count(headroom: float, per_vm: float) -> int:
    """VMs `headroom` admits at `per_vm` cost each, never negative."""
    if per_vm <= 0:
        return 0
    return max(0, int(headroom // per_vm))


def _sibling_fit(
    siblings: Launches, rows: Callable[[str, int], list[_MetricFit]]
) -> tuple[int, _MetricFit | None]:
    """How many siblings fit, smallest first and past any that do not, and the row
    that refused the first sibling left out, or None when every sibling fits."""
    used: dict[str, float] = {}
    taken, binding = 0, None
    for (machine_type, disk_gb), count in siblings:
        drawn = rows(machine_type, disk_gb)
        fits = [
            row._replace(
                fit=_fit_count(row.headroom - used.get(row.metric, 0.0), row.per_vm)
            )
            for row in drawn
        ]
        # A tie prefers a global metric (fobSy): it binds every other region
        # too, so it is the one worth raising, not whichever row sorts first.
        short = min(
            fits, key=lambda f: (f.fit, f.metric not in GLOBAL_METRICS), default=None
        )
        took = count if short is None else min(short.fit, count)
        # Review finding shown invalid: a row's headroom is its limit less usage, as
        # before; the wave size says how many siblings that headroom took.
        if took < count and binding is None:
            binding = short
        taken += took
        for row in drawn:
            used[row.metric] = used.get(row.metric, 0.0) + row.per_vm * took
    return taken, binding
