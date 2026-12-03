"""Lightweight structural stand-ins for documentation service unit tests."""

from types import SimpleNamespace
from typing import Any


def namespace(**fields: Any) -> Any:
    """Provide stored fields without constructing a database row."""
    return SimpleNamespace(**fields)


def has_predicate(statement: Any, predicate: Any) -> bool:
    """Find an enforced WHERE predicate without rendering SQL text."""
    from sqlalchemy.sql import operators
    from sqlalchemy.sql.elements import BooleanClauseList, Grouping
    from sqlalchemy.sql.selectable import Subquery

    def conjunct_has(clause: Any) -> bool:
        """Match direct predicates and descend through positive conjunctions."""
        if clause.compare(predicate):
            return True
        if isinstance(clause, Grouping):
            return conjunct_has(clause.element)
        return (
            isinstance(clause, BooleanClauseList)
            and clause.operator is operators.and_
            and any(conjunct_has(child) for child in clause.clauses)
        )

    if statement.whereclause is not None and conjunct_has(statement.whereclause):
        return True
    sources = statement.get_final_froms()
    return (
        len(sources) == 1
        and isinstance(sources[0], Subquery)
        and has_predicate(sources[0].element, predicate)
    )
