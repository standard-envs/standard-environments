"""Helpers for tests of stored benchmark facet query plans."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any


def _plan_nodes(plan: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Walk a plan's nodes, subplans included."""
    yield plan
    for child in plan.get("Plans", []):
        yield from _plan_nodes(child)
