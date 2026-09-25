"""Execution facts per runner lane, one row each: the next lane is a row here."""

from __future__ import annotations

import socket
from dataclasses import dataclass
from enum import StrEnum

from ge_core.config import RunnerEnvironment, TemporalSettings


class QueueScope(StrEnum):
    """Which worker processes may run a lane's job activities."""

    #: The Harbor process, handle file and output tree live on one host's disk.
    HOST = "host"
    #: Any worker process can reach the provider.
    SHARED = "shared"


@dataclass(frozen=True)
class LaneSpec:
    environment: RunnerEnvironment
    queue_scope: QueueScope
    #: A running job holds a VM, so it counts against the concurrent-VM ceiling.
    uses_vm: bool
    #: Each phase ships its output tree to the lane's bucket.
    ships_phase_output: bool
    #: Capacity is acquired for a run group's jobs together before launch.
    group_admission: bool = False


LANES: dict[RunnerEnvironment, LaneSpec] = {
    spec.environment: spec
    for spec in (
        LaneSpec(RunnerEnvironment.DOCKER, QueueScope.HOST, False, False),
        # The docker lane serves gke: Harbor runs on this worker either way.
        LaneSpec(RunnerEnvironment.GKE, QueueScope.HOST, False, False),
        LaneSpec(RunnerEnvironment.GCPBATCH, QueueScope.SHARED, True, True),
        LaneSpec(
            RunnerEnvironment.AWSBATCH,
            QueueScope.SHARED,
            True,
            True,
            group_admission=True,
        ),
    )
}
if _unregistered := set(RunnerEnvironment) - set(LANES):
    raise RuntimeError(
        f"runner environments without a lane row: {sorted(_unregistered)}"
    )


def lane(environment: str) -> LaneSpec:
    """The row for a job's `environment`; an unknown lane is refused, not guessed."""
    try:
        return LANES[RunnerEnvironment(environment)]
    except ValueError:
        raise KeyError(f"no lane is registered for {environment!r}") from None


def task_queue_for(environment: str, temporal: TemporalSettings) -> str:
    """Where a job's workflow and activities run: its host's queue or the shared one."""
    if lane(environment).queue_scope is QueueScope.SHARED:
        return temporal.run_task_queue
    return host_task_queue(temporal)


def host_task_queue(temporal: TemporalSettings) -> str:
    return temporal.local_task_queue or f"ge-runs-local-{socket.gethostname()}"


#: Lanes whose Harbor process runs on this worker.
WORKER_LOCAL_ENVIRONMENTS = frozenset(
    spec.environment.value
    for spec in LANES.values()
    if spec.queue_scope is QueueScope.HOST
)
#: Lanes whose phases ship their output tree to a bucket.
REMOTE_PHASE_LANES = frozenset(
    spec.environment.value for spec in LANES.values() if spec.ships_phase_output
)
#: Lanes whose running jobs count against the concurrent-VM ceiling.
VM_LANES = frozenset(spec.environment.value for spec in LANES.values() if spec.uses_vm)
