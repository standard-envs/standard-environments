"""Database criteria against a real sqlite artifact and duckdb over CSV.

Postgres is exercised only for engine inference -- standing up a server is a
platform test, not a unit test, and the query path is shared with the others.
"""

from __future__ import annotations

import pytest
import rewardkit as rk

import ge_criteria  # noqa: F401
from ge_criteria._compare import CheckError
from ge_criteria.database import DatabaseError, _infer_engine


@pytest.mark.parametrize(
    "target,engine",
    [
        ("app.db", "sqlite"),
        ("state.sqlite", "sqlite"),
        ("state.sqlite3", "sqlite"),
        ("warehouse.duckdb", "duckdb"),
        ("export.parquet", "duckdb"),
        ("export.csv", "duckdb"),
        ("postgres://user@host/db", "postgres"),
        ("postgresql://user@host/db", "postgres"),
    ],
)
def test_engine_inference(target, engine):
    assert _infer_engine(target) == engine


@pytest.mark.parametrize("target", ["notes.txt", "mysql://user@host/db"])
def test_unknown_target_raises(target):
    with pytest.raises(DatabaseError):
        _infer_engine(target)


# --- scalar queries ----------------------------------------------------------


@pytest.mark.parametrize(
    "query,op,kwargs,result",
    [
        (
            "SELECT region FROM orders WHERE id='A-1001'",
            "exact_match",
            {"expected": "North"},
            True,
        ),
        (
            "SELECT total FROM orders WHERE id='A-1001'",
            "equals_number",
            {"expected": 1200.5},
            True,
        ),
        ("SELECT SUM(total) FROM orders", "equals_number", {"expected": 3680.5}, True),
        ("SELECT SUM(total) FROM orders", "greater_than", {"minimum": 3000}, True),
        ("SELECT SUM(total) FROM orders", "less_than", {"maximum": 3000}, False),
        ("SELECT COUNT(*) FROM orders", "between", {"minimum": 1, "maximum": 5}, True),
        ("SELECT region FROM orders WHERE id='nope'", "is_empty", {}, True),
    ],
)
def test_sqlite_scalar_queries(workspace, query, op, kwargs, result):
    assert rk.db_query_matches("app.db", query, op=op, **kwargs)(workspace) is result


def test_row_count(workspace):
    assert (
        rk.db_query_row_count("app.db", "SELECT * FROM orders", expected=3)(workspace)
        is True
    )
    assert (
        rk.db_query_row_count(
            "app.db",
            "SELECT * FROM orders WHERE total > 1000",
            expected=1,
            op="greater_than",
        )(workspace)
        is True
    )


def test_sqlite_is_opened_read_only(workspace):
    """A criterion must never mutate the artifact it grades."""
    import sqlite3

    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        rk.db_query_matches("app.db", "DELETE FROM orders", expected="x")(workspace)


# --- duckdb over a data file -------------------------------------------------


def test_duckdb_reads_a_csv_as_a_view_named_data(workspace):
    """A dump is not a database; duckdb makes it queryable without an import."""
    assert (
        rk.db_query_matches(
            "sales.csv",
            "SELECT count(*) FROM data",
            op="equals_number",
            expected=4,  # 4 data rows; duckdb consumes the header
        )(workspace)
        is True
    )


def test_duckdb_types_a_mixed_column_as_text(workspace):
    """Worth pinning: a column holding '0.32' and '12%' is inferred VARCHAR, so
    SQL aggregates over it are lexical, not numeric. Rubrics must cast."""
    assert (
        rk.db_query_matches(
            "sales.csv", "SELECT max(Margin) FROM data", expected="12%"
        )(workspace)
        is True
    )


def test_duckdb_aggregate_over_csv(workspace):
    """The cast the previous test says a rubric needs.

    TRY_CAST rather than CAST: duckdb does not guarantee the WHERE filter runs
    before the cast, so a predicate cannot protect a hard cast from the one bad
    row. TRY_CAST yields NULL instead, and max() skips it.
    """
    assert (
        rk.db_query_matches(
            "sales.csv",
            "SELECT max(TRY_CAST(Margin AS DOUBLE)) FROM data",
            op="greater_than",
            minimum=0.4,
        )(workspace)
        is True
    )


def test_explicit_engine_overrides_inference(workspace):
    assert (
        rk.db_query_matches(
            "sales.csv",
            "SELECT count(*) FROM data",
            op="greater_than",
            minimum=0,
            engine="duckdb",
        )(workspace)
        is True
    )


# --- result-set comparison ---------------------------------------------------


def test_query_matches_reference_csv_unordered(workspace):
    assert (
        rk.db_query_matches_csv(
            "app.db",
            "SELECT region, total FROM orders",
            "orders.expected.csv",
        )(workspace)
        is True
    )


def test_comparison_is_order_insensitive_by_default(workspace):
    """The reference CSV is alphabetical; the query is not. Both should pass."""
    assert (
        rk.db_query_matches_csv(
            "app.db",
            "SELECT region, total FROM orders ORDER BY total DESC",
            "orders.expected.csv",
        )(workspace)
        is True
    )


def test_ordered_comparison_respects_order(workspace):
    """The reference CSV is alphabetical by region: East, North, South."""
    assert (
        rk.db_query_matches_csv(
            "app.db",
            "SELECT region, total FROM orders ORDER BY region",
            "orders.expected.csv",
            ordered=True,
        )(workspace)
        is True
    )
    assert (
        rk.db_query_matches_csv(
            "app.db",
            "SELECT region, total FROM orders ORDER BY total ASC",
            "orders.expected.csv",
            ordered=True,
        )(workspace)
        is False  # South, North, East
    )


def test_numeric_normalisation_bridges_storage_classes(workspace):
    """sqlite REAL 1200.5 must match the CSV's text '1200.5'."""
    assert rk.db_query_matches_csv(
        "app.db",
        "SELECT region, total FROM orders WHERE id='A-1001'",
        "orders.expected.csv",
        mode="ratio",
    )(workspace) == pytest.approx(1 / 3)


def test_ratio_mode_gives_partial_credit(workspace):
    score = rk.db_query_matches_csv(
        "app.db",
        "SELECT region, total FROM orders WHERE region != 'East'",
        "orders.expected.csv",
        mode="ratio",
    )(workspace)
    assert score == pytest.approx(2 / 3)


def test_mismatched_rows_fail_in_all_mode(workspace):
    assert (
        rk.db_query_matches_csv(
            "app.db",
            "SELECT region, total FROM orders WHERE region = 'East'",
            "orders.expected.csv",
        )(workspace)
        is False
    )


# --- authoring errors --------------------------------------------------------


def test_unknown_mode_raises(workspace):
    with pytest.raises(DatabaseError, match="unknown mode"):
        rk.db_query_matches_csv(
            "app.db", "SELECT 1", "orders.expected.csv", mode="fuzzy"
        )(workspace)


def test_unknown_engine_raises(workspace):
    with pytest.raises(DatabaseError, match="unknown engine"):
        rk.db_query_matches("app.db", "SELECT 1", engine="oracle", expected=1)(
            workspace
        )


def test_unknown_operator_raises(workspace):
    with pytest.raises(CheckError, match="unknown operator"):
        rk.db_query_matches("app.db", "SELECT 1", op="approximately")(workspace)
