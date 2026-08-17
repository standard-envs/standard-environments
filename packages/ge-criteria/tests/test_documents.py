"""Document criteria against real docx, pptx, and pdf fixtures."""

from __future__ import annotations

import pytest
import rewardkit as rk

import ge_criteria  # noqa: F401
from ge_criteria.documents import DocumentError


@pytest.mark.parametrize(
    "path,op,expected,result",
    [
        ("report.docx", "contains", "Quarterly Report", True),
        ("report.docx", "contains", "quarterly report", True),  # case-insensitive
        ("report.docx", "not_contains", "Annual", True),
        ("report.docx", "regex", r"grew \d+%", True),
        ("deck.pptx", "contains", "Regional Breakdown", True),
        ("deck.pptx", "contains", "Nonexistent Slide", False),
        ("invoice.pdf", "contains", "Invoice Summary", True),
        ("invoice.pdf", "contains", "Net 30", True),
    ],
)
def test_text_matches_across_formats(workspace, path, op, expected, result):
    assert rk.document_text_matches(path, op=op, expected=expected)(workspace) is result


def test_table_text_is_part_of_the_docx(workspace):
    """A reader counts table contents as document text, so extraction does too."""
    assert (
        rk.document_text_matches("report.docx", op="contains", expected="3681.50")(
            workspace
        )
        is True
    )


@pytest.mark.parametrize(
    "path,part,expected",
    [
        ("deck.pptx", 0, "Q1 Results"),
        ("deck.pptx", 1, "Regional Breakdown"),
        ("invoice.pdf", 0, "Invoice Summary"),
        ("invoice.pdf", 1, "Payment Terms"),
    ],
)
def test_part_addressing(workspace, path, part, expected):
    """part= is a slide for pptx and a page for pdf -- the unit a human points at."""
    assert (
        rk.document_text_matches(path, op="contains", expected=expected, part=part)(
            workspace
        )
        is True
    )


def test_part_isolates(workspace):
    assert (
        rk.document_text_matches(
            "deck.pptx", op="contains", expected="Regional", part=0
        )(workspace)
        is False
    )


@pytest.mark.parametrize(
    "path,count",
    [("deck.pptx", 2), ("invoice.pdf", 2)],
)
def test_part_count(workspace, path, count):
    assert rk.document_part_count(path, expected=count)(workspace) is True
    assert rk.document_part_count(path, expected=count + 1)(workspace) is False


def test_part_count_with_inequality(workspace):
    assert (
        rk.document_part_count("invoice.pdf", expected=1, op="greater_than")(workspace)
        is True
    )


@pytest.mark.parametrize(
    "row,col,expected,result",
    [
        (0, 0, "Metric", True),
        (1, 0, "Revenue", True),
        (1, 1, "3681.50", True),
        (2, 1, "0.34", True),
        (1, 1, "9999", False),
    ],
)
def test_docx_table_cell(workspace, row, col, expected, result):
    assert (
        rk.docx_table_cell_matches(
            "report.docx", row, col, op="exact_match", expected=expected
        )(workspace)
        is result
    )


def test_docx_table_cell_numeric_operator(workspace):
    assert (
        rk.docx_table_cell_matches(
            "report.docx", 1, 1, op="greater_than", minimum=3000
        )(workspace)
        is True
    )


def test_text_similarity_is_one_for_identical_documents(workspace):
    assert rk.document_text_similarity("report.docx", "report.docx")(
        workspace
    ) == pytest.approx(1.0)


def test_text_similarity_across_formats(workspace):
    """Comparing a docx to a pdf is legitimate: both reduce to text first."""
    score = rk.document_text_similarity("report.docx", "invoice.pdf")(workspace)
    assert 0.0 <= score < 0.5


def test_text_similarity_threshold_floors_to_zero(workspace):
    assert (
        rk.document_text_similarity("report.docx", "invoice.pdf", threshold=0.9)(
            workspace
        )
        == 0.0
    )


def test_unsupported_format_raises(workspace):
    with pytest.raises(DocumentError, match="unsupported document type"):
        rk.document_text_matches("book.xlsx", op="contains", expected="x")(workspace)


def test_out_of_range_part_raises(workspace):
    with pytest.raises(DocumentError, match="out of range"):
        rk.document_text_matches("deck.pptx", op="contains", expected="x", part=99)(
            workspace
        )


def test_out_of_range_table_raises(workspace):
    with pytest.raises(DocumentError, match="out of range"):
        rk.docx_table_cell_matches("report.docx", 0, 0, table=5)(workspace)
