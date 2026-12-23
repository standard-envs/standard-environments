"""The cost classes `compute_bill_lines` stores, for a build that imports the bill."""

from __future__ import annotations

from enum import StrEnum


class CostClass(StrEnum):
    """Which line of the owner's books a billing-export line belongs to."""

    RUN_COMPUTE = "run_compute"
    PLATFORM = "platform"
    ALWAYS_ON = "always_on"
    UNATTRIBUTED = "unattributed"
