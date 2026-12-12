"""A report value its column cannot store leaves that one field out, so a NUL, a lone
surrogate or a non-finite number never fails the report's projection."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock
from uuid import uuid4

from sqlalchemy.dialects import postgresql

from ge_api.db.tables import AnalysisAttempt
from ge_api.services import analysis_findings as findings

GOOD = {"path": "raw/e1/agent/trajectory.json", "locator": "step 9"}


def test_evidence_drops_a_pair_postgres_cannot_store() -> None:
    """jsonb rejects `\\u0000` and a lone surrogate, so those pairs go; others stay."""
    detail = json.dumps(
        {
            "assessment": True,
            "evidence": [
                {"path": "raw/a\x00b", "locator": "step 1"},
                {"path": "raw/c", "locator": "step \ud800"},
                GOOD,
            ],
        }
    )

    assert findings._evidence(detail) == [GOOD]


def test_attempt_leaves_out_a_text_cell_postgres_cannot_store() -> None:
    """A results.csv cell holding a NUL is unknown; the line's other cells are kept."""
    line = {"trial_id": "", "task_name": "t1", "outcome": "fail\x00ed", "model": "m"}

    row = findings._attempt(uuid4(), 0, line, set())

    assert (row["outcome"], row["task_name"], row["model"]) == (None, "t1", "m")


async def test_misses_leave_out_one_whose_cause_cannot_be_stored() -> None:
    """A miss's cause is required, so an unstorable one drops that miss alone."""
    session = AsyncMock()
    misses = [
        {"task": "t1", "cause": "bad \ud800 cause"},
        {"task": "t2", "cause": "timed out", "habit": "nul\x00habit"},
    ]

    await findings._insert_misses(session, uuid4(), misses)

    params = session.execute.await_args.args[0].compile(dialect=postgresql.dialect())
    kept = {
        k: v
        for k, v in params.params.items()
        if k.split("_m")[0] in {"cause", "habit", "task_name"}
    }
    assert kept == {"task_name_m0": "t2", "cause_m0": "timed out", "habit_m0": None}


def test_absent_evidence_binds_sql_null() -> None:
    """An attempt without evidence stores SQL NULL, as rows from before the column."""
    column = AnalysisAttempt.__table__.c.invented_claim_evidence
    bind = column.type.bind_processor(postgresql.psycopg.dialect())

    assert (bind(None) if bind else None) is None


def test_objects_leave_out_an_item_holding_a_string_postgres_cannot_store() -> None:
    """A suggestion, miss or verdict is written whole (a suggestion as jsonb), so one
    holding such a string anywhere is left out; the others are kept."""
    kept = {"id": "s3", "change": "ok", "nested": {"key": ["value", 1, None]}}
    document = {
        "suggestions": [
            {"id": "s1", "change": "a\x00b"},
            {"id": "s2", "tasks": ["t\ud800"]},
            {"id": "s4", "where": {"bad\x00key": "v"}},
            kept,
        ]
    }

    assert findings._objects(document, "suggestions") == [kept]


def test_objects_leave_out_an_item_holding_a_number_postgres_cannot_store() -> None:
    """json decodes `NaN`, `Infinity` and an overflowing `1e400` to floats that jsonb
    refuses, so an item holding one anywhere is left out; a finite one stays."""
    document = json.loads(
        '{"suggestions": [{"id": "s1", "score": NaN},'
        ' {"id": "s2", "where": {"weights": [1, -Infinity]}},'
        ' {"id": "s3", "score": 1e400},'
        ' {"id": "s4", "score": 1e308, "count": 3, "ok": true}]}'
    )

    assert [item["id"] for item in findings._objects(document, "suggestions")] == ["s4"]
