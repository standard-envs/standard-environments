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


def test_duckdb_reads_a_csv_as_a_table_named_data(workspace):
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


# --- file names are data, never SQL or URI options (STA-83) -------------------


def test_duckdb_reads_a_file_whose_name_carries_sql(tmp_path):
    """A quote in the name stays part of the name; it cannot end it and run SQL."""
    name = "out_'); CREATE OR REPLACE VIEW data AS SELECT 1; --.csv"
    (tmp_path / name).write_text("a,b\n1,2\n3,4\n", encoding="utf-8")
    # The injected statement follows a read of ``out_``, so that file must exist.
    (tmp_path / "out_").write_text("a,b\n9,9\n", encoding="utf-8")

    check = rk.db_query_row_count(name, "SELECT * FROM data", expected=2)

    assert check(tmp_path) is True


@pytest.mark.parametrize("name", ["out_?mode=rwc#.db", "my data %41 file.db"])
def test_sqlite_reads_a_file_whose_name_looks_like_uri_options(tmp_path, name):
    """'?', '#', '%' and spaces in the name are part of the path, not the URI."""
    import sqlite3

    with sqlite3.connect(tmp_path / name) as conn:
        conn.execute("CREATE TABLE t (x INTEGER)")
        conn.execute("INSERT INTO t VALUES (7)")

    check = rk.db_query_row_count(name, "SELECT x FROM t", expected=1)

    assert check(tmp_path) is True
    assert not (tmp_path / "out_").exists()


def test_sqlite_name_with_mode_option_stays_read_only(tmp_path):
    """A name spelling ``?mode=rwc`` must not make the artifact writable."""
    import sqlite3

    name = "out_?mode=rwc#.db"
    with sqlite3.connect(tmp_path / name) as conn:
        conn.execute("CREATE TABLE t (x INTEGER)")

    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        rk.db_query_matches(name, "INSERT INTO t VALUES (1)", expected="x")(tmp_path)


def test_duckdb_query_reads_only_its_own_data_file(tmp_path):
    """Rubric SQL on a data file cannot read a second file; it fails loudly."""
    import duckdb

    (tmp_path / "answer.csv").write_text("a\n1\n", encoding="utf-8")
    (tmp_path / "other.csv").write_text("secret\n42\n", encoding="utf-8")

    own = rk.db_query_row_count("answer.csv", "SELECT * FROM data", expected=1)
    assert own(tmp_path) is True
    other = rk.db_query_row_count(
        "answer.csv", f"SELECT * FROM read_csv_auto('{tmp_path / 'other.csv'}')", 1
    )
    with pytest.raises(duckdb.PermissionException):
        other(tmp_path)


def test_a_native_duckdb_view_cannot_read_another_file(tmp_path):
    """A view stored in the agent's database may not reach a file outside it."""
    import duckdb

    (tmp_path / "other.csv").write_text("secret\n42\n", encoding="utf-8")
    with duckdb.connect(str(tmp_path / "agent.duckdb")) as conn:
        conn.execute(
            f"CREATE VIEW v AS SELECT * FROM read_csv_auto('{tmp_path / 'other.csv'}')"
        )

    check = rk.db_query_row_count("agent.duckdb", "SELECT * FROM v", expected=1)

    with pytest.raises(duckdb.PermissionException):
        check(tmp_path)


def test_a_native_duckdb_still_answers_its_own_tables(tmp_path):
    """The control: locking external access leaves the database's own data readable."""
    import duckdb

    with duckdb.connect(str(tmp_path / "agent.duckdb")) as conn:
        conn.execute("CREATE TABLE t AS SELECT 5 AS x")

    check = rk.db_query_row_count("agent.duckdb", "SELECT x FROM t", expected=1)

    assert check(tmp_path) is True


@pytest.mark.parametrize(
    "name,sibling",
    [("a?.csv", "ab.csv"), ("x[1].csv", "x1.csv"), ("s*.csv", "sone.csv")],
)
def test_duckdb_reads_a_data_file_whose_name_has_glob_characters(
    tmp_path, name, sibling
):
    """'*', '?' and '[' in the name are literal, so a sibling file is never read."""
    (tmp_path / name).write_text("a\n1\n", encoding="utf-8")
    (tmp_path / sibling).write_text("a\n9\n9\n", encoding="utf-8")

    check = rk.db_query_row_count(name, "SELECT * FROM data", expected=1)

    assert check(tmp_path) is True


# `SET enable_external_access=true` errors on an unlocked connection too, so a test of
# it would pass without the lock; these two run unlocked and fail only when locked.
@pytest.mark.parametrize(
    "sql", ["SET allowed_paths=[]", "SET allowed_directories=['/']"]
)
def test_duckdb_query_cannot_loosen_the_lock(tmp_path, sql):
    """Rubric SQL cannot widen the allowed paths or directories once locked."""
    import duckdb

    (tmp_path / "answer.csv").write_text("a\n1\n", encoding="utf-8")

    check = rk.db_query_row_count("answer.csv", sql, expected=0)

    with pytest.raises(duckdb.Error):
        check(tmp_path)


@pytest.mark.parametrize("options", ["HEADER", "HEADER, USE_TMP_FILE false"])
def test_duckdb_query_cannot_overwrite_its_data_file(tmp_path, options):
    """Rubric SQL cannot write the data file it grades, with or without a temp file."""
    import duckdb

    answer = tmp_path / "answer.csv"
    answer.write_text("a\n1\n", encoding="utf-8")
    sql = f"COPY (SELECT 99 AS a) TO '{answer}' (FORMAT CSV, {options})"

    check = rk.db_query_row_count("answer.csv", sql, expected=0)

    with pytest.raises(duckdb.PermissionException):
        check(tmp_path)
    assert answer.read_text(encoding="utf-8") == "a\n1\n"


def test_duckdb_query_cannot_write_another_file(tmp_path):
    """Rubric SQL cannot create a file other than the one it grades."""
    import duckdb

    (tmp_path / "answer.csv").write_text("a\n1\n", encoding="utf-8")
    created = tmp_path / "created.csv"
    sql = f"COPY (SELECT 99 AS a) TO '{created}' (FORMAT CSV)"

    check = rk.db_query_row_count("answer.csv", sql, expected=0)

    with pytest.raises(duckdb.PermissionException):
        check(tmp_path)
    assert not created.exists()
