"""vCPU and memory of a Compute Engine machine type, read from its name by
`ge_core.gcp_batch.machine_types`, which a VM's sizing reads too."""

from __future__ import annotations

from ge_core.gcp_batch.machine_types import MachineShape, machine_shape

__all__ = ["MachineShape", "machine_shape"]
