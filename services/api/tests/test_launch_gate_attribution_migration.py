"""The STA-950 migration: stored organizations on Task QA sessions and trace groups,
read by `attempt_organization`, and restored as they were by the downgrade."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock, patch

import pytest
import sqlalchemy as sa

from ge_api.db.tables import TraceGroup
from ge_api.db.tables.task_qa import TaskQaSession

_VERSIONS = Path(__file__).resolve().parents[1] / "migrations" / "versions"


def _load(name: str) -> ModuleType:
    """Import the migration file *name* without a database."""
    spec = importlib.util.spec_from_file_location(f"migration_{name}", _VERSIONS / name)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MIGRATION = _load("20261213_launch_gate_attribution.py")
EARLIER = _load("20261203_organizations_launch_cols.py")


def _run(action: str) -> list[tuple[str, object]]:
    """Run *action* against a recording Alembic `op`."""
    actions: list[tuple[str, object]] = []
    fake_op = MagicMock()

    def add_column(table: str, column: sa.Column[object]) -> None:
        """Record the column's type, nullability and foreign key."""
        fks = sorted((fk._colspec, fk.name, fk.ondelete) for fk in column.foreign_keys)
        kind = type(column.type).__name__
        actions.append(("add_column", (table, column.name, kind, column.nullable, fks)))

    fake_op.add_column.side_effect = add_column
    fake_op.drop_column.side_effect = lambda table, column: actions.append(
        ("drop_column", (table, column))
    )
    fake_op.execute.side_effect = lambda sql: actions.append(
        ("execute", " ".join(sql.split()))
    )
    with patch.object(MIGRATION, "op", fake_op):
        getattr(MIGRATION, action)()
    return actions


def _branches(sql: str) -> set[tuple[str, str, str]]:
    """The (kind, table, key) each branch of an `attempt_organization` body reads."""
    pattern = (
        r"p_subject_kind = '(\w+)' AND p_subject_id ~ '[^']+' THEN SELECT "
        r"\w+\.organization_id INTO launch_org FROM (\w+) \w+ WHERE \w+\.(\w+) ="
    )
    return set(re.findall(pattern, " ".join(sql.split())))


def test_it_chains_on_the_billing_head() -> None:
    """One head: this revision follows the organization-billing one."""
    assert (MIGRATION.revision, MIGRATION.down_revision) == (
        "200c049c7344",
        "4ae6095e95ee",
    )
    head = (_VERSIONS.parent / "HEAD").read_text().strip()
    assert head == MIGRATION.revision


def test_upgrade_adds_nullable_restrict_columns_then_reads_them() -> None:
    """Both tables get a nullable organization that blocks an organization's delete,
    and the function then reads all four kinds' stored organization."""
    actions = _run("upgrade")
    target = "organizations.organization_id"
    assert [args for name, args in actions if name == "add_column"] == [
        (
            table,
            "organization_id",
            "Uuid",
            True,
            [(target, f"fk_{table}_organization_id", "RESTRICT")],
        )
        for table in ("task_qa_sessions", "trace_groups")
    ]
    assert [name for name, _ in actions] == ["add_column", "add_column", "execute"]
    function = str(actions[-1][1])
    assert function.startswith("CREATE OR REPLACE FUNCTION attempt_organization(")
    assert _branches(function) == {
        ("job", "job_submissions", "job_id"),
        ("analysis", "analyses", "analysis_id"),
        ("task_qa_session", "task_qa_sessions", "session_id"),
        ("trace_group", "trace_groups", "group_id"),
    }
    assert "RETURN COALESCE(launch_org, launch_organization(p_user_id));" in function


def test_downgrade_restores_the_earlier_function_before_dropping_columns() -> None:
    """The function stops reading the columns before they go, and reads exactly what
    revision d9f4a2b8c1e7's did."""
    actions = _run("downgrade")
    assert [name for name, _ in actions] == ["execute", "drop_column", "drop_column"]
    restored = str(actions[0][1])
    earlier = {
        ("job", "job_submissions", "job_id"),
        ("analysis", "analyses", "analysis_id"),
    }
    assert _branches(EARLIER.ATTEMPT_ORGANIZATION_FUNCTION_SQL) == earlier
    assert _branches(restored) == earlier
    assert {args for name, args in actions if name == "drop_column"} == {
        ("task_qa_sessions", "organization_id"),
        ("trace_groups", "organization_id"),
    }


@pytest.mark.parametrize("table", [TaskQaSession.__table__, TraceGroup.__table__])
def test_the_models_match_the_migration(table: sa.Table) -> None:
    """The ORM column is the migration's: nullable, and RESTRICT on organizations."""
    column = table.c.organization_id
    assert column.nullable is True
    assert [(fk.target_fullname, fk.ondelete) for fk in column.foreign_keys] == [
        ("organizations.organization_id", "RESTRICT")
    ]
