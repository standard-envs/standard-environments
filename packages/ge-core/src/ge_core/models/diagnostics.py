"""Shared vocabularies for version-bound diagnostic evidence."""

from __future__ import annotations

from enum import StrEnum


class MeasurementStatus(StrEnum):
    MEASURED = "measured"
    NOT_MEASURED = "not_measured"


class HintRung(StrEnum):
    ORACLE = "oracle"
    L0 = "l0"
    L1 = "l1"
    L2 = "l2"
    L3 = "l3"


class HintCurveShape(StrEnum):
    ORACLE_BELOW_ONE = "oracle_below_one"
    BASELINE_PASSES = "baseline_passes"
    FLAT_CEILING = "flat_ceiling"
    FLAT_FLOOR = "flat_floor"
    MONOTONIC = "monotonic"
    STEP = "step"
    NON_MONOTONIC = "non_monotonic"


class FailureAttributionBucket(StrEnum):
    TASK = "task"
    AGENT = "agent"
    HARNESS = "harness"
    UNDETERMINED = "undetermined"
