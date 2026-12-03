"""Lightweight structural stand-ins for documentation service unit tests."""

from types import SimpleNamespace
from typing import Any


def namespace(**fields: Any) -> Any:
    """Provide stored fields without constructing a database row."""
    return SimpleNamespace(**fields)


def has_predicate(statement: Any, predicate: Any) -> bool:
    """Find an equivalent SQLAlchemy predicate without rendering SQL text."""
    from sqlalchemy.sql import visitors
    from sqlalchemy.sql.elements import ClauseElement

    return any(
        node.compare(predicate)
        for node in visitors.iterate(statement)
        if isinstance(node, ClauseElement)
    )
