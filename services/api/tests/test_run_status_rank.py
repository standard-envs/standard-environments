"""The status rank Zero's in-flight runs strip reads: pending first, running second."""

from __future__ import annotations

import re
from pathlib import Path
from runpy import run_path
from unittest.mock import Mock

import pytest
import sqlalchemy as sa

from ge_core.ports.runner import RunStatus
from scripts.repo_scans import scanned_files

CHANGES_STATUS_TYPE = re.compile(
    r"(alter|create|drop)\s+type\s+(if\s+exists\s+)?run_status\b", re.I
)
INITIAL_SCHEMA = (
    Path(__file__).parents[1] / "migrations/versions/20260817_1812_initial_schema.py"
)
REPO = Path(__file__).resolve().parents[3]
#: The files this guard reads (grammar: `scripts/repo_scans.py`).
SCANS = ("services/api/migrations/versions/*.py",)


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


def test_no_later_migration_reorders_the_status_type() -> None:
    """A later `ALTER TYPE run_status ... BEFORE` would push `running` past rank 2,
    so a migration that changes the type must keep both first and be listed here."""
    changed = [
        path.name
        for path in scanned_files(REPO, SCANS, untracked=True)
        if path != INITIAL_SCHEMA and CHANGES_STATUS_TYPE.search(path.read_text())
    ]
    assert changed == []
