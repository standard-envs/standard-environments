"""Helpers for tests of catalog reads over many publications."""

from collections.abc import Iterator
from typing import Any


def _plan_nodes(plan: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Walk execution nodes, including correlated subplans."""
    yield plan
    for child in plan.get("Plans", []):
        yield from _plan_nodes(child)
