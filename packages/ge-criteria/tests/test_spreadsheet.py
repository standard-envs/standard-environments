"""Spreadsheet criteria -- coverage for all 14 legacy check types.

Ten value operators plus four formatting properties, exercised against real
.xlsx and .csv fixtures rather than mocks, because every bug worth catching
here lives in openpyxl's data model.

Criteria are invoked the way a task's tests/ file invokes them -- through
``rk`` -- so these tests cover registration and argument binding too.
"""

from __future__ import annotations

import pytest
import rewardkit as rk

import ge_criteria  # noqa: F401 -- registers the criteria
from ge_criteria._compare import CheckError
from ge_criteria._sheets import SheetError

# --- the ten value check types ----------------------------------------------


@pytest.mark.parametrize(
    "cell,op,kwargs,expected",
    [
        ("A2", "exact_match", {"expected": "North"}, True),
        ("A2", "exact_match", {"expected": "north"}, True),  # case-insensitive default
        ("A2", "exact_match", {"expected": "north", "case_sensitive": True}, False),
        ("A2", "contains", {"expected": "ort"}, True),
        ("A2", "not_contains", {"expected": "South"}, True),
        ("A2", "regex", {"expected": r"^N\w+$"}, True),
        ("B2", "equals_number", {"expected": 1200.50}, True),
        ("B2", "equals_number", {"expected": 999}, False),
        ("B2", "greater_than", {"minimum": 1000}, True),
        ("B2", "less_than", {"maximum": 1000}, False),
        ("B2", "between", {"minimum": 1000, "maximum": 1500}, True),
        ("A2", "not_empty", {}, True),
        ("Z99", "is_empty", {}, True),
    ],
)
def test_value_operators_on_xlsx(workspace, cell, op, kwargs, expected):
    check = rk.sheet_cell_matches("book.xlsx", cell, op=op, **kwargs)
    assert check(workspace) is expected


@pytest.mark.parametrize(
    "cell,op,kwargs,expected",
    [
        ("A2", "exact_match", {"expected": "North"}, True),
        ("B3", "equals_number", {"expected": 980}, True),  # "$980" coerces
        ("B5", "equals_number", {"expected": 2100}, True),  # "2,100.00" coerces
        ("C5", "equals_number", {"expected": 0.12}, True),  # "12%" coerces
        ("D4", "is_empty", {}, True),
    ],
)
def test_value_operators_on_csv(workspace, cell, op, kwargs, expected):
    """CSV goes through the same operators, including currency coercion."""
    check = rk.sheet_cell_matches("sales.csv", cell, op=op, **kwargs)
    assert check(workspace) is expected


# --- ranges and partial credit ----------------------------------------------


def test_range_all_mode_requires_every_cell(workspace):
    assert (
        rk.sheet_cell_matches("book.xlsx", "B2:B4", op="not_empty")(workspace) is True
    )
    assert (
        rk.sheet_cell_matches("book.xlsx", "B2:B4", op="greater_than", minimum=1000)(
            workspace
        )
        is False  # B3 is 980
    )


def test_range_ratio_mode_gives_partial_credit(workspace):
    score = rk.sheet_cell_matches(
        "book.xlsx", "B2:B4", op="greater_than", minimum=1000, mode="ratio"
    )(workspace)
    assert score == pytest.approx(2 / 3)


def test_range_any_mode(workspace):
    assert (
        rk.sheet_cell_matches(
            "book.xlsx", "B2:B4", op="less_than", maximum=1000, mode="any"
        )(workspace)
        is True
    )


def test_reversed_range_normalises(workspace):
    assert (
        rk.sheet_cell_matches("book.xlsx", "B4:B2", op="not_empty")(workspace) is True
    )


# --- the four formatting check types ----------------------------------------


def test_fill_color(workspace):
    assert rk.sheet_fill_color("book.xlsx", "A1", color="4472C4")(workspace) is True
    assert rk.sheet_fill_color("book.xlsx", "A1", color="#4472C4")(workspace) is True
    assert rk.sheet_fill_color("book.xlsx", "A1", color="FF0000")(workspace) is False
    assert rk.sheet_fill_color("book.xlsx", "A2", color="4472C4")(workspace) is False


def test_font_color(workspace):
    assert rk.sheet_font_color("book.xlsx", "A1", color="FFFFFF")(workspace) is True
    assert rk.sheet_font_color("book.xlsx", "A1", color="000000")(workspace) is False


def test_bold(workspace):
    assert rk.sheet_bold("book.xlsx", "A1:C1", bold=True)(workspace) is True
    assert rk.sheet_bold("book.xlsx", "A2", bold=False)(workspace) is True
    assert rk.sheet_bold("book.xlsx", "A2", bold=True)(workspace) is False


def test_formula_equals_normalises_case_and_whitespace(workspace):
    assert (
        rk.sheet_formula_equals("book.xlsx", "B5", formula="=SUM(B2:B4)")(workspace)
        is True
    )
    assert (
        rk.sheet_formula_equals("book.xlsx", "B5", formula="sum( B2:B4 )")(workspace)
        is True
    )
    assert (
        rk.sheet_formula_equals("book.xlsx", "B5", formula="=AVERAGE(B2:B4)")(workspace)
        is False
    )


def test_formula_check_on_a_value_cell_fails(workspace):
    assert (
        rk.sheet_formula_equals("book.xlsx", "B2", formula="=SUM(B2:B4)")(workspace)
        is False
    )


def test_formatting_ratio_mode(workspace):
    score = rk.sheet_bold("book.xlsx", "A1:A3", bold=True, mode="ratio")(workspace)
    assert score == pytest.approx(1 / 3)  # only the header row is bold


# --- sheet selection and structure ------------------------------------------


def test_sheet_argument_selects_the_worksheet(workspace):
    assert (
        rk.sheet_cell_matches(
            "book.xlsx", "A1", expected="detail sheet", sheet="Detail"
        )(workspace)
        is True
    )


def test_default_sheet_is_the_first_by_position(workspace):
    assert (
        rk.sheet_cell_matches("book.xlsx", "A1", expected="Region")(workspace) is True
    )


def test_sheet_exists(workspace):
    assert rk.sheet_exists("book.xlsx", sheet="Detail")(workspace) is True
    assert rk.sheet_exists("book.xlsx", sheet="Nope")(workspace) is False


def test_row_count(workspace):
    assert rk.sheet_row_count("book.xlsx", expected=5)(workspace) is True
    assert (
        rk.sheet_row_count("book.xlsx", expected=3, op="greater_than")(workspace)
        is True
    )


def test_formula_cell_reads_as_its_cached_value(workspace):
    """data_only=True means B5 yields the computed sum, not '=SUM(...)'.

    openpyxl has no calculation engine, so a workbook written by openpyxl has
    no cached value. This documents the real behaviour rather than pretending
    otherwise: grade formula text with sheet_formula_equals.
    """
    assert rk.sheet_cell_matches("book.xlsx", "B5", op="is_empty")(workspace) is True


# --- artifact selection ------------------------------------------------------


def test_glob_resolves_an_unknown_filename(workspace):
    assert (
        rk.sheet_cell_matches(
            "report_*.csv", "A2", op="equals_number", expected=5780.50
        )(workspace)
        is True
    )


def test_missing_file_scores_zero_rather_than_raising(workspace):
    """See tests/test_missing_artifact.py -- the nop gate depends on this."""
    assert rk.sheet_cell_matches("absent.xlsx", "A1")(workspace) is False


# --- authoring errors surface as errors -------------------------------------


def test_sheet_qualified_reference_is_rejected(workspace):
    with pytest.raises(SheetError, match="sheet-qualified reference"):
        rk.sheet_cell_matches("book.xlsx", "Detail!A1")(workspace)


def test_missing_sheet_raises_rather_than_scoring_zero(workspace):
    with pytest.raises(SheetError, match="not found"):
        rk.sheet_cell_matches("book.xlsx", "A1", sheet="Ghost")(workspace)


def test_bad_cell_reference_raises(workspace):
    with pytest.raises(SheetError, match="invalid cell reference"):
        rk.sheet_cell_matches("book.xlsx", "1A")(workspace)


def test_unknown_operator_raises(workspace):
    with pytest.raises(CheckError, match="unknown operator"):
        rk.sheet_cell_matches("book.xlsx", "A2", op="sorta_equals")(workspace)


def test_unknown_mode_raises(workspace):
    with pytest.raises(SheetError, match="unknown mode"):
        rk.sheet_cell_matches("book.xlsx", "A2:A3", op="not_empty", mode="most")(
            workspace
        )


def test_formatting_check_on_csv_raises(workspace):
    with pytest.raises(SheetError, match="require an Excel file"):
        rk.sheet_bold("sales.csv", "A1")(workspace)
