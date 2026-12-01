"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from collections.abc import Iterator
from typing import Any


def _plan_nodes(plan: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Walk execution nodes, including correlated subplans."""
    yield plan
    for child in plan.get("Plans", []):
        yield from _plan_nodes(child)


def _scan_work(plan: dict[str, Any], alias: str) -> float:
    """Count examined rows across executions, with one unit for an empty probe."""
    scans = [node for node in _plan_nodes(plan) if node.get("Alias") == alias]
    assert scans, (alias, plan)
    return sum(
        node["Actual Loops"]
        * max(
            1,
            node["Actual Rows"]
            + node.get("Rows Removed by Filter", 0)
            + node.get("Rows Removed by Index Recheck", 0),
        )
        for node in scans
    )
