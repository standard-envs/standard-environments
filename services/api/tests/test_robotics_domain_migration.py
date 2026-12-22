"""The Robotics domain's migration stores exactly the term the classifier offers."""

from __future__ import annotations

from importlib import util as importlib_util
from typing import Any

import pytest
from alembic import op
from sqlalchemy.dialects import postgresql

from ge_api.testing import API_ROOT
from ge_core.task_taxonomy import TAXONOMY_REGISTRY

_VERSIONS = API_ROOT / "migrations" / "versions"
_COLUMNS = (
    "taxonomy_version",
    "axis",
    "term_key",
    "label",
    "definition",
    "sort_order",
)


def _load(name: str) -> Any:
    """Load one migration module from disk."""
    spec = importlib_util.spec_from_file_location(f"m_{name}", _VERSIONS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib_util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Review, shown invalid: the second of setup is conftest's `prepaid_credit_left`, which
# imports the tables for a process's first test. This test itself takes under 0.01 s.
def test_the_stored_terms_are_the_terms_the_classifier_offers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An offered term with no stored row would fail the assignments' foreign key."""
    inserted: list[tuple[str, list[dict[str, Any]]]] = []
    monkeypatch.setattr(
        op, "bulk_insert", lambda table, rows: inserted.append((table.name, rows))
    )
    _load("20261222_robotics_domain").upgrade()
    ((table, rows),) = inserted
    assert table == "task_taxonomy_registry_terms"
    seeded = _load("20260922_456_controlled_task_taxonomy").REGISTRY_TERMS
    stored = {*seeded, *(tuple(row[column] for column in _COLUMNS) for row in rows)}
    assert stored == {
        (
            TAXONOMY_REGISTRY.version,
            term.axis.value,
            term.key,
            term.label,
            term.definition,
            term.sort_order,
        )
        for term in TAXONOMY_REGISTRY.terms
    }


def test_downgrade_removes_only_the_robotics_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The delete names the row's whole key, so no other term or version goes."""
    executed: list[Any] = []
    monkeypatch.setattr(op, "execute", executed.append)
    _load("20261222_robotics_domain").downgrade()
    (statement,) = executed
    sql = str(
        statement.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert " ".join(sql.split()) == (
        "DELETE FROM task_taxonomy_registry_terms WHERE "
        "task_taxonomy_registry_terms.taxonomy_version = 'v1' AND "
        "task_taxonomy_registry_terms.axis = 'domain' AND "
        "task_taxonomy_registry_terms.term_key = 'robotics'"
    )
