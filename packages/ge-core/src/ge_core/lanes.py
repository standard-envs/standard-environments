"""Execution facts per runner lane, one row each: the next lane is a row here."""

from __future__ import annotations

import contextlib
import os
import uuid
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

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
    #: VM runner images invoke this module through the common bootstrap.
    runner_module: str | None = None

    @property
    def meters_compute(self) -> bool:
        """The platform pays for this lane's VMs, so its runner reports each launch."""
        return self.uses_vm and self.queue_scope is QueueScope.SHARED


LANES: dict[RunnerEnvironment, LaneSpec] = {
    spec.environment: spec
    for spec in (
        LaneSpec(RunnerEnvironment.DOCKER, QueueScope.HOST, False, False),
        # The docker lane serves gke: Harbor runs on this worker either way.
        LaneSpec(RunnerEnvironment.GKE, QueueScope.HOST, False, False),
        LaneSpec(
            RunnerEnvironment.GCPBATCH,
            QueueScope.SHARED,
            True,
            True,
            "ge_core.gcp_batch.runner",
        ),
    )
}
if _unregistered := set(RunnerEnvironment) - set(LANES):
    raise RuntimeError(
        f"runner environments without a lane row: {sorted(_unregistered)}"
    )


if _missing_module := [
    spec.environment
    for spec in LANES.values()
    if spec.uses_vm and spec.queue_scope is QueueScope.SHARED and not spec.runner_module
]:
    raise RuntimeError(
        f"shared VM lanes without a runner module: {sorted(_missing_module)}"
    )


def lane(environment: str) -> LaneSpec:
    """The row for a job's `environment`; an unknown lane is refused, not guessed."""
    try:
        return LANES[RunnerEnvironment(environment)]
    except ValueError:
        raise KeyError(f"no lane is registered for {environment!r}") from None


def finish_queue_for(environment: str, temporal: TemporalSettings) -> str | None:
    """Where a job's finishing steps run: apart for a shared lane, and None for a host
    lane, whose run tree only its own host's queue can read."""
    if lane(environment).queue_scope is QueueScope.SHARED:
        return temporal.finish_task_queue
    return None


def task_queue_for(
    environment: str, temporal: TemporalSettings, host_queue: str | None
) -> str:
    """Where a job's workflow and activities run: its host's queue or the shared one.
    `host_queue` is None in a process that serves no host scope."""
    if lane(environment).queue_scope is QueueScope.SHARED:
        return temporal.run_task_queue
    if host_queue is None:
        raise KeyError(
            f"the {environment} lane runs on a host queue and this process serves none"
        )
    return host_queue


def host_task_queue(temporal: TemporalSettings, work_dir: Path) -> str:
    """Named for the work dir that holds a host lane's handles and output trees, so a
    hostname change never moves the queue; the id is made once and kept there."""
    if temporal.local_task_queue:
        return temporal.local_task_queue
    marker = work_dir / ".host-queue-id"
    if not marker.exists():
        work_dir.mkdir(parents=True, exist_ok=True)
        draft = work_dir / f".host-queue-id.{uuid.uuid4().hex}"
        draft.write_text(uuid.uuid4().hex[:12])
        # A link never exposes a half-written id, and only the first one lands.
        with contextlib.suppress(FileExistsError):
            os.link(draft, marker)
        draft.unlink()
    return f"ge-runs-local-{marker.read_text().strip()}"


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
#: Lanes whose runners must implement `RunnerLaunchMetering` (worker test enforces it).
METERED_LANES = frozenset(
    spec.environment.value for spec in LANES.values() if spec.meters_compute
)
#: Lanes whose running jobs count against the concurrent-VM ceiling.
VM_LANES = frozenset(spec.environment.value for spec in LANES.values() if spec.uses_vm)

#: Lanes that launch an image's bootstrap rather than worker-local Harbor.
RUNNER_IMAGE_LANES = frozenset(
    spec.environment.value for spec in LANES.values() if spec.runner_module
)
