"""Tests for `GET /tasks/facets` cross-filter narrowing."""

from __future__ import annotations

from collections import Counter
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import sqlalchemy as sa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.dialects import postgresql
from sqlalchemy.sql import elements, operators

from ge_api.deps import get_current_user, get_session
from ge_api.routers import tasks
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role

DATASET = UUID("58000000-0000-4000-8000-000000000008")
OTHER_DATASET = UUID("58000000-0000-4000-8000-000000000009")
VIEWER = Principal(user_id="alice", role=Role.CONTRIBUTOR)


def _matches(expr: object, row: dict[str, object]) -> bool:
    """Evaluate a compiled SQLAlchemy WHERE clause against an in-memory task row."""
    if isinstance(expr, elements.Grouping):
        return _matches(expr.element, row)
    if isinstance(expr, elements.BooleanClauseList):
        if expr.operator is operators.and_:
            return all(_matches(clause, row) for clause in expr.clauses)
        if expr.operator is operators.or_:
            return any(_matches(clause, row) for clause in expr.clauses)
        raise AssertionError(f"Unexpected boolean operator: {expr.operator}")
    if isinstance(expr, elements.BinaryExpression):
        left = expr.left
        right = expr.right
        if not isinstance(left, sa.Column):
            raise AssertionError(f"Expected column on left, got {type(left)}")
        value = row.get(left.key)
        if isinstance(right, elements.Null):
            expected = None
        else:
            expected = (
                right.value if isinstance(right, elements.BindParameter) else right
            )
        if isinstance(expected, TaskVisibility):
            expected = expected.value
        if expr.operator in (operators.eq, operators.is_):
            return value == expected
        if expr.operator is operators.is_not:
            return value is not expected
        raise AssertionError(f"Unexpected operator: {expr.operator}")
    if isinstance(expr, sa.Exists):
        sub_sql = str(
            expr.element.compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
            )
        )
        if "canonical_dataset_tasks" in sub_sql:
            return str(DATASET) in sub_sql and row.get("dataset_id") == DATASET
        raise AssertionError(f"Unexpected EXISTS clause: {sub_sql}")
    raise AssertionError(f"Unexpected SQL expression: {type(expr)}")


def _make_rows() -> list[dict[str, object]]:
    """Build 73-vs-69 benchmark task rows plus private and cross-dataset rows."""
    rows: list[dict[str, object]] = []
    for _ in range(69):
        rows.append(
            {
                "dataset_id": DATASET,
                "visibility": "benchmark",
                "contributor_id": "owner",
                "domain": "Law & Public Policy",
                "category": "Analysis & Reasoning",
            }
        )
    for _ in range(5):
        rows.append(
            {
                "dataset_id": DATASET,
                "visibility": "benchmark",
                "contributor_id": "owner",
                "domain": "Law & Public Policy",
                "category": "Writing",
            }
        )
    for _ in range(5):
        rows.append(
            {
                "dataset_id": DATASET,
                "visibility": "benchmark",
                "contributor_id": "owner",
                "domain": "Law & Public Policy",
                "category": None,
            }
        )
    for _ in range(4):
        rows.append(
            {
                "dataset_id": DATASET,
                "visibility": "benchmark",
                "contributor_id": "owner",
                "domain": "Finance & Accounting",
                "category": "Analysis & Reasoning",
            }
        )
    for _ in range(2):
        rows.append(
            {
                "dataset_id": DATASET,
                "visibility": "private",
                "contributor_id": "owner",
                "domain": "Law & Public Policy",
                "category": "Analysis & Reasoning",
            }
        )
    rows.append(
        {
            "dataset_id": OTHER_DATASET,
            "visibility": "benchmark",
            "contributor_id": "owner",
            "domain": "Law & Public Policy",
            "category": "Analysis & Reasoning",
        }
    )
    return rows


def test_list_task_facets_narrows_by_other_filter(monkeypatch):
    """GET /tasks/facets filters both total and grouped counts by domain or category."""
    rows = _make_rows()
    compiled_sql: list[str] = []

    async def scalar(stmt):
        """Evaluate the COUNT query WHERE clause against in-memory rows."""
        compiled_sql.append(
            str(
                stmt.compile(
                    dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
                )
            )
        )
        return sum(1 for row in rows if _matches(stmt.whereclause, row))

    async def execute(stmt):
        """Evaluate the grouped facet query WHERE clause against in-memory rows."""
        compiled_sql.append(
            str(
                stmt.compile(
                    dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
                )
            )
        )
        column_key = stmt.selected_columns[0].key
        matched = [row for row in rows if _matches(stmt.whereclause, row)]
        counts = Counter(row[column_key] for row in matched)
        ordered = sorted(counts.items(), key=lambda item: (-item[1], str(item[0])))
        return SimpleNamespace(all=lambda: ordered)

    session = AsyncMock()
    session.scalar.side_effect = scalar
    session.execute.side_effect = execute
    monkeypatch.setattr(
        tasks, "visible_to", lambda _: tasks.Task.contributor_id == "owner"
    )

    app = FastAPI()
    app.include_router(tasks.router)
    app.dependency_overrides[get_current_user] = lambda: VIEWER
    app.dependency_overrides[get_session] = lambda: session
    client = TestClient(app)

    unfiltered = client.get(
        "/tasks/facets",
        params={"field": "category", "dataset_id": str(DATASET)},
    )
    assert unfiltered.status_code == 200
    assert unfiltered.json() == {
        "field": "category",
        "values": [
            {"value": "Analysis & Reasoning", "count": 73},
            {"value": "Writing", "count": 5},
        ],
        "total": 83,
    }

    compiled_sql.clear()
    narrowed_cat = client.get(
        "/tasks/facets",
        params={
            "field": "category",
            "dataset_id": str(DATASET),
            "domain": "Law & Public Policy",
        },
    )
    assert narrowed_cat.status_code == 200
    assert narrowed_cat.json() == {
        "field": "category",
        "values": [
            {"value": "Analysis & Reasoning", "count": 69},
            {"value": "Writing", "count": 5},
        ],
        "total": 79,
    }
    assert len(compiled_sql) == 2
    assert all("tasks.domain = 'Law & Public Policy'" in sql for sql in compiled_sql)

    compiled_sql.clear()
    narrowed_dom = client.get(
        "/tasks/facets",
        params={
            "field": "domain",
            "dataset_id": str(DATASET),
            "category": "Analysis & Reasoning",
        },
    )
    assert narrowed_dom.status_code == 200
    assert narrowed_dom.json() == {
        "field": "domain",
        "values": [
            {"value": "Law & Public Policy", "count": 69},
            {"value": "Finance & Accounting", "count": 4},
        ],
        "total": 73,
    }
    assert len(compiled_sql) == 2
    assert all("tasks.category = 'Analysis & Reasoning'" in sql for sql in compiled_sql)
