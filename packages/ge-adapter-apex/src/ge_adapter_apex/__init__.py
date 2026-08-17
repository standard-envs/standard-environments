"""The apex-agents corpus: conversion (superseded) and reading (current).

`loader` reads the converted corpus DJB's conversion produced -- task metadata
and, the part worth having, the rubric criteria keyed by the ids rewardkit
emits. That keying is what makes judge-vs-GT agreement computable (SPEC 5.2).

`adapter` is the original mercor-source converter, written before the corpus
existed and **superseded by it**. It is left in place rather than deleted
because deciding the fate of the conversion code is DJB's call, not this
package's; nothing imports it, and nothing should build on it.
"""

from ge_adapter_apex.loader import (
    BENCHMARK_SUITE,
    Criterion,
    TaskRecord,
    load_task,
    load_tasks,
    read_criteria,
    read_manifest_digests,
)

__all__ = [
    "BENCHMARK_SUITE",
    "Criterion",
    "TaskRecord",
    "load_task",
    "load_tasks",
    "read_criteria",
    "read_manifest_digests",
]
