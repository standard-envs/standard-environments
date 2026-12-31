"""Schema contracts for grade-scoped seat scores and root seat activity."""

from __future__ import annotations

from typing import Any

import pytest
import sqlalchemy as sa
from sqlglot import exp, parse_one
from sqlglot.optimizer.simplify import simplify

from ge_api.db.tables import Base


def test_reports_and_seats_keep_grade_evidence_separate() -> None:
    """A report can describe a whole grade even when no seat row can be stored."""
    tables = Base.metadata.tables
    assert "trial_seat_grade_reports" in tables
    assert "trial_seat_grades" in tables
    reports, seats = tables["trial_seat_grade_reports"], tables["trial_seat_grades"]
    assert [column.name for column in reports.primary_key] == ["grade_trial_id"]
    assert [column.name for column in seats.primary_key] == [
        "grade_trial_id",
        "seat_name",
    ]
    report_fk = next(iter(reports.foreign_key_constraints))
    seat_fk = next(iter(seats.foreign_key_constraints))
    assert report_fk.elements[0].target_fullname == "trials.trial_id"
    assert seat_fk.elements[0].target_fullname == (
        "trial_seat_grade_reports.grade_trial_id"
    )
    assert report_fk.ondelete == seat_fk.ondelete == "CASCADE"
    assert reports.c.contract_version.nullable is False
    assert reports.c.status.nullable is False
    assert seats.c.score.nullable is True
    assert seats.c.grader_not_used.nullable is False
    checks = {
        str(check.name)
        for check in seats.constraints
        if isinstance(check, sa.CheckConstraint)
    }
    assert "ck_trial_seat_grades_score_finite" in checks
    assert "ck_trial_seat_grades_score_or_not_used" in checks


def test_activity_columns_are_nullable_without_defaults() -> None:
    """Legacy seats retain unknown activity until evidence is ingested."""
    members = Base.metadata.tables["trial_team_members"]
    for name in ("activity_state", "activity_provenance"):
        assert name in members.c
        column = members.c[name]
        assert column.nullable is True
        assert column.server_default is None
        assert column.default is None


@pytest.mark.parametrize(
    ("score", "not_used", "allowed"),
    [(None, False, False), (None, True, True), (0, False, True), (0, True, False)],
)
def test_seat_grade_check_requires_one_outcome(
    score: int | None, not_used: bool, allowed: bool
) -> None:
    """The score check allows exactly one of a numeric score or not-used marker."""
    table = Base.metadata.tables["trial_seat_grades"]
    check = next(
        constraint
        for constraint in table.constraints
        if isinstance(constraint, sa.CheckConstraint)
        and constraint.name == "ck_trial_seat_grades_score_or_not_used"
    )
    expression = parse_one(str(check.sqltext), read="postgres")

    def substitute(node: exp.Expression) -> exp.Expression:
        """Replace column references with one candidate seat outcome."""
        if isinstance(node, exp.Column) and node.name == "score":
            return exp.Null() if score is None else exp.Literal.number(score)
        if isinstance(node, exp.Column) and node.name == "grader_not_used":
            return exp.Boolean(this=not_used)
        return node

    assert simplify(expression.transform(substitute)) == exp.Boolean(this=allowed)


def test_migration_matches_models_and_watches_grade_writes() -> None:
    """Migration columns, checks and refresh triggers match the stored evidence."""
    from contextlib import nullcontext
    from importlib.util import module_from_spec, spec_from_file_location
    from types import SimpleNamespace

    from ge_api.db.base import NAMING_CONVENTION
    from ge_api.testing import API_ROOT

    path = API_ROOT / "migrations/versions/20261230_trial_seat_grades.py"
    spec = spec_from_file_location("seat_grade_migration", path)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    metadata = sa.MetaData(naming_convention=NAMING_CONVENTION)
    sa.Table("trials", metadata, sa.Column("trial_id", sa.Uuid(), primary_key=True))
    members = sa.Table("trial_team_members", metadata)
    statements: list[str] = []

    def create_table(name: str, *items: Any, **_options: object) -> sa.Table:
        """Capture actual migration table definitions in SQLAlchemy metadata."""
        return sa.Table(name, metadata, *items)

    def add_column(_table: str, column: sa.Column[object], **_options: object) -> None:
        """Capture the migration's additive member columns."""
        members.append_column(column)

    def add_check(name: str, _table: str, condition: str, **options: object) -> None:
        """Capture the member check and require deferred validation."""
        assert options == {"postgresql_not_valid": True}
        members.append_constraint(
            sa.CheckConstraint(condition, name=sa.schema.conv(name))
        )

    op = SimpleNamespace(
        execute=lambda sql: statements.append(str(sql)),
        create_table=create_table,
        add_column=add_column,
        create_check_constraint=add_check,
        f=sa.schema.conv,
        get_context=lambda: SimpleNamespace(autocommit_block=nullcontext),
    )
    module.op = op  # type: ignore[attr-defined]
    module.upgrade()
    for name in ("trial_seat_grade_reports", "trial_seat_grades"):
        actual, expected = metadata.tables[name], Base.metadata.tables[name]
        assert [(c.name, c.nullable, str(c.type)) for c in actual.c] == [
            (c.name, c.nullable, str(c.type)) for c in expected.c
        ]
        assert {
            (str(c.name), str(c.sqltext))
            for c in actual.constraints
            if isinstance(c, sa.CheckConstraint)
        } == {
            (str(c.name), str(c.sqltext))
            for c in expected.constraints
            if isinstance(c, sa.CheckConstraint)
        }
        for event in ("INSERT", "UPDATE", "DELETE"):
            trigger = next(
                sql
                for sql in statements
                if sql.startswith(f"CREATE TRIGGER score_refresh_{event.lower()} ")
                and f" ON {name} " in sql
            )
            assert "r.trial_id = c.grade_trial_id" in trigger
            assert "'true', 'true'" in trigger
    assert {c.name for c in members.c} == {"activity_state", "activity_provenance"}
    member_checks = [
        c for c in members.constraints if isinstance(c, sa.CheckConstraint)
    ]
    assert len(member_checks) == 1
    assert str(member_checks[0].sqltext) == (
        "activity_state IS NULL OR activity_state IN ('used', 'not_used', 'unknown')"
    )
    assert statements[0] == "SET LOCAL lock_timeout = '2s'"
    assert statements[-1].startswith(
        "ALTER TABLE trial_team_members VALIDATE CONSTRAINT"
    )
