"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from collections.abc import Iterator
from typing import Any


def _plan_nodes(plan: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Walk execution nodes, including correlated subplans."""
    yield plan
    for child in plan.get("Plans", []):
        yield from _plan_nodes(child)
