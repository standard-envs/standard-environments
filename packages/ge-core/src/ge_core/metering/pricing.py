"""What an attempt ran on, which a build that prices usage reads its prices by."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

#: The lane Cloud Run job executions are recorded under.
CLOUD_RUN_LANE = "cloudrun"


@dataclass(frozen=True, slots=True)
class AttemptShape:
    """What an attempt ran on, as its usage record stores it."""

    lane: str
    machine_type: str | None
    region: str | None
    provisioning_model: str
    vcpus: Decimal | None
    memory_mib: int | None
    boot_disk_gib: int | None = None
    gpu_type: str | None = None
    gpu_count: int = 0
    #: The VM was launched with a public address (a Batch VM only).
    external_ip: bool = False
