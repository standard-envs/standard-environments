"""Checks for the expression helper used by documentation visibility tests."""

from typing import Any

import pytest
import sqlalchemy as sa
from docs_unit_support import has_predicate


@pytest.mark.parametrize("kind", ["direct", "and", "or", "not", "missing"])
def test_only_positive_conjunctive_guards_are_enforced(kind):
    """A predicate under OR or NOT does not guarantee the requested guard."""
    guard = sa.column("public").is_(True)
    other = sa.column("status") == "pending"
    conditions = {
        "direct": guard,
        "and": sa.and_(guard, other),
        "or": sa.or_(guard, other),
        "not": sa.not_(sa.and_(guard, other)),
        "missing": other,
    }
    statement: Any = sa.select(sa.column("id")).where(conditions[kind])
    assert has_predicate(statement, guard) is (kind in {"direct", "and"})


def test_count_query_checks_its_selected_subquery():
    """A count over a guarded subquery retains the guarded audience."""
    guard = sa.column("public").is_(True)
    selected = sa.select(sa.column("id")).where(guard).subquery()
    statement = sa.select(sa.func.count()).select_from(selected)
    assert has_predicate(statement, guard)


def test_unrelated_exists_does_not_guard_outer_rows():
    """A guard inside an unrelated nested EXISTS cannot filter the outer row."""
    guard = sa.column("public").is_(True)
    inner: Any = sa.select(sa.column("id")).where(guard)
    statement: Any = sa.select(sa.column("id")).where(inner.exists())
    assert not has_predicate(statement, guard)


def test_predicate_helper_uses_the_public_where_interface():
    """A select facade exposing only public accessors supports guard checks."""
    guard = sa.column("public").is_(True)
    real: Any = sa.select(sa.column("id")).where(guard)

    class PublicSelect:
        """Expose only the select accessors needed to inspect its predicates."""

        @property
        def whereclause(self):
            """Return the select's public WHERE expression."""
            return real.whereclause

        def get_final_froms(self):
            """Return the select's public FROM collection."""
            return real.get_final_froms()

    assert has_predicate(PublicSelect(), guard)
