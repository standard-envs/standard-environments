"""The status rank Zero's in-flight runs strip reads: pending first, running second."""

from __future__ import annotations

from pathlib import Path
from runpy import run_path
from unittest.mock import Mock

import pytest
import sqlalchemy as sa

from ge_core.ports.runner import RunStatus

INITIAL_SCHEMA = (
    Path(__file__).parents[1] / "migrations/versions/20260817_1812_initial_schema.py"
)


def test_pending_and_running_lead_the_status_order_the_rank_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`status_rank` is a status's place in Postgres's `run_status`, and `runs.active`
    reads ranks 1 and 2, so the enum and its creating migration list them first."""
    migration = run_path(str(INITIAL_SCHEMA))
    operations = Mock()
    monkeypatch.setitem(migration["upgrade"].__globals__, "op", operations)
    migration["upgrade"]()

    created = [
        list(column.type.enums)
        for call in operations.create_table.call_args_list
        for column in call.args[1:]
        if isinstance(column, sa.Column)
        and isinstance(column.type, sa.Enum)
        and column.type.name == "run_status"
    ]
    assert created
    assert all(labels[:2] == ["pending", "running"] for labels in created)
    assert list(RunStatus)[:2] == [RunStatus.PENDING, RunStatus.RUNNING]
