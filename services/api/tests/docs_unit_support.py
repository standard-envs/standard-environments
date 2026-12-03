"""Lightweight structural stand-ins for documentation service unit tests."""

from types import SimpleNamespace
from typing import Any


def namespace(**fields: Any) -> Any:
    """Provide stored fields without constructing a database row."""
    return SimpleNamespace(**fields)
