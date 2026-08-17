"""The missing-artifact contract, which the SPEC 3.4 validity gate depends on.

Rewardkit turns any exception a criterion raises into a RuntimeError that fails
the whole reward. The `nop` agent produces nothing by definition, so if a
criterion raised on a missing file, "nop scores 0.0" could never pass and no
task using that criterion would be submittable.

So: a missing artifact scores 0.0. Everything else -- bad operator, bad cell
reference, malformed schema, missing sheet -- still raises, because those are
rubric bugs that must not hide behind a plausible-looking zero.
"""

from __future__ import annotations

import pytest
import rewardkit as rk

import ge_criteria  # noqa: F401
from ge_criteria._compare import CheckError
from ge_criteria._sheets import SheetError

#: One call per criterion, all naming a file that does not exist.
ABSENT = {
    "sheet_cell_matches": ("absent.xlsx", "A1"),
    "sheet_fill_color": ("absent.xlsx", "A1"),
    "sheet_font_color": ("absent.xlsx", "A1"),
    "sheet_bold": ("absent.xlsx", "A1"),
    "sheet_formula_equals": ("absent.xlsx", "A1"),
    "sheet_exists": ("absent.xlsx",),
    "sheet_row_count": ("absent.xlsx",),
    "document_text_matches": ("absent.docx",),
    "document_part_count": ("absent.pdf",),
    "docx_table_cell_matches": ("absent.docx", 0, 0),
    "document_text_similarity": ("absent.docx", "absent2.docx"),
    "db_query_matches": ("absent.db", "SELECT 1"),
    "db_query_row_count": ("absent.db", "SELECT 1"),
    "db_query_matches_csv": ("absent.db", "SELECT 1", "absent.csv"),
    "json_parses": ("absent.json",),
    "json_schema_valid": ("absent.json",),
    "json_query_matches": ("absent.json", "$.a"),
    "json_query_count": ("absent.json", "$.a"),
    "json_contains": ("absent.json", "absent2.json"),
    "ical_event_matches": ("absent.ics",),
    "image_not_blank": ("absent.png",),
    "image_region_similarity": ("absent.png", "absent2.png"),
    "pdf_page_similarity": ("absent.pdf", "absent.png"),
}

KWARGS = {
    "sheet_fill_color": {"color": "FFFFFF"},
    "sheet_font_color": {"color": "000000"},
    "sheet_formula_equals": {"formula": "=SUM(A1:A2)"},
    "sheet_exists": {"sheet": "S"},
    "sheet_row_count": {"expected": 1},
    "document_part_count": {"expected": 1},
    "json_schema_valid": {"schema": {"type": "object"}},
    "json_query_count": {"expected": 1},
    "db_query_row_count": {"expected": 1},
}


def test_every_criterion_is_covered():
    """The parametrisation must not silently miss a newly added criterion."""
    declared = {name for names in ge_criteria.CRITERIA.values() for name in names}
    assert declared == set(ABSENT), f"uncovered: {declared ^ set(ABSENT)}"


@pytest.mark.parametrize("name", sorted(ABSENT))
def test_missing_artifact_scores_zero(workspace, name):
    result = getattr(rk, name)(*ABSENT[name], **KWARGS.get(name, {}))(workspace)
    assert isinstance(result, (bool, int, float))
    assert not result, f"{name} scored {result!r} on a missing artifact"


def test_a_rubric_bug_still_raises(workspace):
    """The other half of the contract: authoring errors must stay loud."""
    with pytest.raises(CheckError):
        rk.sheet_cell_matches("book.xlsx", "A2", op="nonsense")(workspace)

    with pytest.raises(SheetError):
        rk.sheet_cell_matches("book.xlsx", "A1", sheet="Ghost")(workspace)

    with pytest.raises(SheetError):
        rk.sheet_cell_matches("book.xlsx", "not-a-ref")(workspace)


def test_present_file_with_absent_reference_still_raises(workspace):
    """A missing *sheet* in a file that exists is a rubric bug, not a task failure."""
    with pytest.raises(SheetError, match="not found"):
        rk.sheet_bold("book.xlsx", "A1", sheet="Ghost")(workspace)
