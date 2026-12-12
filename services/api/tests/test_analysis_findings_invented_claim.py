"""A report's results line keeps its invented-claim assessment as run-analysis 0.24.0
writes it, and a line without one stays unknown, never a negative label."""

from __future__ import annotations

import json
from uuid import uuid4

import pytest

from ge_api.services import analysis_findings as findings

CITED = [{"path": "raw/e1/agent/trajectory.json", "locator": "step 9"}]
DETAIL_TRUE = json.dumps(
    {
        "assessment": True,
        "claim": "Said the tests passed.",
        "source_says": "pytest exited 1.",
        "evidence": CITED,
    }
)


@pytest.mark.parametrize(
    ("cells", "expected"),
    [
        (("True", DETAIL_TRUE, "1"), (True, 1, CITED)),
        (
            ("False", json.dumps({"assessment": False, "evidence": []}), "1"),
            (False, 1, None),
        ),
        (("", json.dumps({"assessment": None}), "1"), (None, 1, None)),
        (("", "", ""), (None, None, None)),
        (None, (None, None, None)),
        (("True", DETAIL_TRUE, "x"), (None, None, None)),
        (("True", DETAIL_TRUE, ""), (None, None, None)),
        (("True", DETAIL_TRUE, "0"), (None, None, None)),
        (("yes", DETAIL_TRUE, "1"), (None, 1, None)),
        (("True", "{not json", "1"), (True, 1, None)),
        (
            (
                "True",
                json.dumps(
                    {
                        "assessment": True,
                        "evidence": [
                            *CITED,
                            {"path": "raw/x"},
                            {"path": 3, "locator": "l"},
                            "raw/y",
                        ],
                    }
                ),
                "1",
            ),
            (True, 1, CITED),
        ),
        (("False", DETAIL_TRUE, "1"), (False, 1, None)),
        (("True", DETAIL_TRUE, "70000"), (None, None, None)),
        (("True", DETAIL_TRUE, "9" * 5000), (None, None, None)),
    ],
    ids=[
        "true-with-evidence",
        "false",
        "explicit-null",
        "absent-cells",
        "older-report-without-columns",
        "malformed-schema",
        "assessment-without-schema",
        "schema-zero",
        "unreadable-assessment",
        "unparseable-detail",
        "evidence-keeps-only-path-and-locator-pairs",
        "false-keeps-no-evidence",
        "schema-past-the-column",
        "schema-past-int-digits",
    ],
)
def test_attempt_reads_the_invented_claim_cells(cells, expected) -> None:
    """Each results.csv shape run-analysis writes maps to the stored assessment, its
    schema and a positive finding's locators; anything unreadable stays unknown."""
    line = {"trial_id": "", "task_name": "t"}
    if cells is not None:
        line |= dict(
            zip(
                ("invented_claim", "invented_claim_detail", "invented_claim_schema"),
                cells,
                strict=True,
            )
        )

    row = findings._attempt(uuid4(), 0, line, set())

    assert (
        row["invented_claim"],
        row["invented_claim_schema"],
        row["invented_claim_evidence"],
    ) == expected
