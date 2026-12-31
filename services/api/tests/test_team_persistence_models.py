"""Schema, ORM constraint, and migration DDL checks for STA-1075A team persistence."""

from __future__ import annotations

import re
from contextlib import contextmanager
from importlib import util as importlib_util
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import alembic.op
import pytest
import sqlalchemy as sa

from ge_api.db.base import PG_DIGEST_REGEX
from ge_api.services import run_list_rows
from ge_api.testing import API_ROOT

_MIGRATION = (
    API_ROOT
    / "migrations"
    / "versions"
    / "20261222_team_lineups_and_rubric_revision.py"
)
_LIFECYCLE_STATUSES = frozenset(
    {"completed", "unassigned", "startup_failed", "errored", "timed_out", "unknown"}
)
_GRADE_STATUSES = frozenset({"complete", "incomplete", "withheld", "errored"})


#: Added to a table of `_MIGRATION` by its own later migration (STA-1073).
_BINDING_MIGRATION = _MIGRATION.with_name("20261222_job_seat_binding.py")
_OWNER_PAID_MIGRATION = _MIGRATION.with_name("20261223_owner_paid_team_seats.py")
_EFFORTS_MIGRATION = _MIGRATION.with_name("20261225_team_member_efforts.py")
_LABELS_MIGRATION = _MIGRATION.with_name("20261229_team_member_labels.py")
_SEAT_GRADES_MIGRATION = _MIGRATION.with_name("20261230_trial_seat_grades.py")
_BINDING_CHECK = "ck_job_seat_credentials_binding_is_object"


def _load_migration(path: Path = _MIGRATION) -> Any:
    """Load one migration module, STA-1075A's by default, directly from disk."""
    spec = importlib_util.spec_from_file_location(f"m_{path.stem}", path)
    assert spec is not None and spec.loader is not None
    module = importlib_util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _table(model: type[Any]) -> sa.Table:
    """Return the concrete SQLAlchemy `Table` for an ORM model."""
    table = model.__table__
    assert isinstance(table, sa.Table)
    return table


def _check_map(model: type[Any]) -> dict[str, str]:
    """Return every named CHECK constraint on *model* mapped to its SQL expression."""
    return {
        str(constraint.name): str(constraint.sqltext)
        for constraint in _table(model).constraints
        if isinstance(constraint, sa.CheckConstraint)
    }


def _fk_specs(
    model: type[Any],
) -> set[tuple[tuple[str, ...], tuple[str, ...], str]]:
    """Return `(local_cols, target_cols, ondelete)` tuples for every FK on *model*."""
    specs: set[tuple[tuple[str, ...], tuple[str, ...], str]] = set()
    for fk in _table(model).foreign_key_constraints:
        local = tuple(col.name for col in fk.columns)
        target = tuple(f"{el.column.table.name}.{el.column.name}" for el in fk.elements)
        specs.add((local, target, (fk.ondelete or "").upper()))
    return specs


def test_new_team_persistence_models_exported_with_expected_keys_and_fks() -> None:
    """All five new ORM tables exist with exact PKs, FKs, CASCADE rules, and indexes."""
    from ge_api.db.tables import (
        JobCredential,
        JobSeatCredential,
        JobTeamLineup,
        JobTeamSeat,
        RunGroup,
        RunGroupTeamTargetSeat,
        TrialTeamMember,
    )

    assert [c.name for c in _table(RunGroupTeamTargetSeat).primary_key] == [
        "group_id",
        "target_ordinal",
        "seat_name",
    ]
    assert _fk_specs(RunGroupTeamTargetSeat) == {
        (
            ("group_id", "target_ordinal"),
            ("run_group_targets.group_id", "run_group_targets.ordinal"),
            "CASCADE",
        )
    }
    assert _table(RunGroupTeamTargetSeat).columns["credential_id"].nullable is True
    assert not _table(RunGroupTeamTargetSeat).columns["credential_id"].foreign_keys

    assert [c.name for c in _table(JobTeamLineup).primary_key] == ["job_id"]
    assert _fk_specs(JobTeamLineup) == {
        (("job_id",), ("job_submissions.job_id",), "CASCADE")
    }

    assert [c.name for c in _table(JobTeamSeat).primary_key] == [
        "job_id",
        "seat_name",
    ]
    assert _fk_specs(JobTeamSeat) == {
        (("job_id",), ("job_team_lineups.job_id",), "CASCADE")
    }

    assert [c.name for c in _table(JobSeatCredential).primary_key] == [
        "job_id",
        "seat_name",
    ]
    assert _fk_specs(JobSeatCredential) == {
        (("job_id",), ("job_submissions.job_id",), "CASCADE"),
        (
            ("job_id", "seat_name"),
            ("job_team_seats.job_id", "job_team_seats.seat_name"),
            "CASCADE",
        ),
        (("credential_id",), ("user_credentials.credential_id",), "CASCADE"),
    }
    cred_indexes = {
        str(idx.name): [c.name for c in idx.columns]
        for idx in _table(JobSeatCredential).indexes
    }
    assert cred_indexes["ix_job_seat_credentials_credential_id"] == ["credential_id"]

    assert [c.name for c in _table(TrialTeamMember).primary_key] == [
        "trial_id",
        "seat_name",
    ]
    assert _fk_specs(TrialTeamMember) == {
        (("trial_id",), ("trials.trial_id",), "CASCADE")
    }

    # Existing contracts stay untouched.
    assert [c.name for c in _table(JobCredential).primary_key] == ["job_id", "role"]
    assert "ck_run_groups_planned_trials_exact" in _check_map(RunGroup)


def test_new_team_persistence_columns_and_check_constraints() -> None:
    """New tables enforce digest, lifecycle, seat-count, and nonnegative checks."""
    from ge_api.db.tables import (
        JobSeatCredential,
        JobTeamLineup,
        JobTeamSeat,
        RunGroupTeamTargetSeat,
        TrialTeamMember,
    )

    assert set(_table(RunGroupTeamTargetSeat).columns.keys()) == {
        "group_id",
        "target_ordinal",
        "seat_name",
        "role",
        "labels",
        "cli",
        "model",
        "reasoning",
        "command_bound_model",
        "command_bound_reasoning",
        "harness_version",
        "credential_id",
        "gateway",
        "options",
        "is_scripted",
        "is_override",
    }
    target_seat_checks = _check_map(RunGroupTeamTargetSeat)
    assert (
        "ck_run_group_team_target_seats_target_ordinal_nonnegative"
        in target_seat_checks
    )
    assert "ck_run_group_team_target_seats_seat_name_nonempty" in target_seat_checks
    assert "ck_run_group_team_target_seats_cli_nonempty" in target_seat_checks
    assert "ck_run_group_team_target_seats_gateway_supported" in target_seat_checks
    assert "ck_run_group_team_target_seats_options_is_object" in target_seat_checks
    assert "ck_run_group_team_target_seats_labels_is_object" in target_seat_checks

    assert set(_table(JobTeamLineup).columns.keys()) == {
        "job_id",
        "lineup_digest",
        "source_task_digest",
        "effective_team",
        "n_seats",
    }
    lineup_checks = _check_map(JobTeamLineup)
    assert PG_DIGEST_REGEX in lineup_checks["ck_job_team_lineups_lineup_digest_format"]
    assert (
        PG_DIGEST_REGEX
        in lineup_checks["ck_job_team_lineups_source_task_digest_format"]
    )
    assert "n_seats >= 1" in lineup_checks["ck_job_team_lineups_n_seats_positive"]
    assert "ck_job_team_lineups_effective_team_is_object" in lineup_checks

    assert set(_table(JobTeamSeat).columns.keys()) == {
        "job_id",
        "seat_name",
        "role",
        "labels",
        "cli",
        "model",
        "reasoning",
        "harness_version",
        "gateway",
        "options",
        "is_scripted",
        "is_override",
    }
    job_seat_checks = _check_map(JobTeamSeat)
    assert "ck_job_team_seats_seat_name_nonempty" in job_seat_checks
    assert "ck_job_team_seats_cli_nonempty" in job_seat_checks
    assert "ck_job_team_seats_options_is_object" in job_seat_checks
    assert "ck_job_team_seats_labels_is_object" in job_seat_checks

    assert set(_table(JobSeatCredential).columns.keys()) == {
        "job_id",
        "seat_name",
        "credential_id",
        "binding",
        "created_at",
    }
    assert "ck_job_seat_credentials_seat_name_nonempty" in _check_map(JobSeatCredential)
    assert _BINDING_CHECK in _check_map(JobSeatCredential)

    assert set(_table(TrialTeamMember).columns.keys()) == {
        "trial_id",
        "seat_name",
        "role",
        "labels",
        "planned_cli",
        "planned_model",
        "planned_reasoning",
        "observed_cli",
        "observed_model",
        "observed_version",
        "observed_reasoning",
        "lifecycle_status",
        "assigned",
        "assignment_count",
        "startup_error",
        "trajectory_path",
        "n_steps",
        "n_input_tokens",
        "n_cache_tokens",
        "n_output_tokens",
        "cost_usd",
        "unpriced_requests",
        "trace_digest",
        "activity_state",
        "activity_provenance",
    }
    member_checks = _check_map(TrialTeamMember)
    assert PG_DIGEST_REGEX in member_checks["ck_trial_team_members_trace_digest_format"]
    assert "ck_trial_team_members_labels_is_object" in member_checks
    lifecycle_sql = member_checks["ck_trial_team_members_lifecycle_status_known"]
    found_statuses = set(re.findall(r"'([a-z_]+)'", lifecycle_sql))
    assert found_statuses == _LIFECYCLE_STATUSES
    for col in (
        "assignment_count",
        "n_steps",
        "n_input_tokens",
        "n_cache_tokens",
        "n_output_tokens",
        "cost_usd",
        "unpriced_requests",
    ):
        assert (
            f"{col} >= 0" in member_checks[f"ck_trial_team_members_{col}_nonnegative"]
        )


def test_existing_tables_add_nullable_columns_and_checks_without_breaking_legacy() -> (
    None
):
    """Existing tables get nullable columns and format/status CHECKs safely."""
    from ge_api.db.tables import JobSubmission, RunGroupTarget, Trial, TrialGrade

    rgt = _table(RunGroupTarget)
    assert rgt.columns["lineup_digest"].nullable is True
    assert rgt.columns["lineup_label"].nullable is True
    assert (
        PG_DIGEST_REGEX
        in _check_map(RunGroupTarget)["ck_run_group_targets_lineup_digest_format"]
    )

    trials = _table(Trial)
    for col in ("grader_task_digest", "rubric_revision", "grade_status"):
        assert trials.columns[col].nullable is True
    trial_checks = _check_map(Trial)
    assert PG_DIGEST_REGEX in trial_checks["ck_trials_grader_task_digest_format"]
    grade_statuses = set(
        re.findall(r"'([a-z_]+)'", trial_checks["ck_trials_grade_status_known"])
    )
    assert grade_statuses == _GRADE_STATUSES

    grades = _table(TrialGrade)
    assert grades.columns["grader_task_digest"].nullable is True
    assert grades.columns["rubric_revision"].nullable is True
    assert (
        PG_DIGEST_REGEX
        in _check_map(TrialGrade)["ck_trial_grades_grader_task_digest_format"]
    )

    # JobSubmission must not add eager selectin relationships that fire extra SELECTs.
    rel_names = set(JobSubmission.__mapper__.relationships.keys())
    assert "team_lineup" not in rel_names
    assert "seat_credentials" not in rel_names


def test_migration_upgrade_and_downgrade_ddl_and_lock_safety(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Migration DDL matches ORM Base.metadata, stays replay-safe, and rolls back."""
    from ge_api.db.base import NAMING_CONVENTION
    from ge_api.db.tables import Base

    module = _load_migration()
    assert module.down_revision == "b4d91e2a7c05"

    # Scratch MetaData builds real Table objects from op.create_table() for ORM parity.
    scratch = sa.MetaData(naming_convention=NAMING_CONVENTION)
    sa.Table(
        "run_group_targets",
        scratch,
        sa.Column("group_id", sa.Uuid(), primary_key=True),
        sa.Column("ordinal", sa.Integer(), primary_key=True),
    )
    sa.Table(
        "job_submissions", scratch, sa.Column("job_id", sa.Uuid(), primary_key=True)
    )
    sa.Table(
        "user_credentials",
        scratch,
        sa.Column("credential_id", sa.Uuid(), primary_key=True),
    )
    sa.Table("trials", scratch, sa.Column("trial_id", sa.Uuid(), primary_key=True))

    created_tables: list[str] = []
    created_indexes: list[tuple[str, str, list[str], bool]] = []
    added_cols: list[tuple[str, sa.Column[Any], bool]] = []
    created_checks: list[tuple[str, str, str, bool]] = []
    dropped_tables: list[str] = []
    dropped_checks: list[tuple[str, str, str]] = []
    dropped_cols: list[tuple[str, str]] = []
    executed: list[str] = []
    autocommit_calls: list[str] = []

    @contextmanager
    def _autocommit() -> Any:
        """Record autocommit_block entry during upgrade/downgrade."""
        autocommit_calls.append("enter")
        yield

    def _create_table(name: str, *items: Any, **kw: Any) -> sa.Table:
        """Register each created table on *scratch* and enforce replay-safe DDL."""
        assert kw.get("if_not_exists") is True, f"{name} missing if_not_exists=True"
        created_tables.append(name)
        return sa.Table(name, scratch, *items)

    fake_ctx = MagicMock()
    fake_ctx.autocommit_block.side_effect = _autocommit

    monkeypatch.setattr(alembic.op, "create_table", _create_table)
    monkeypatch.setattr(
        alembic.op,
        "create_index",
        lambda name, table, cols, **kw: created_indexes.append(
            (name, table, list(cols), bool(kw.get("if_not_exists")))
        ),
    )
    monkeypatch.setattr(
        alembic.op,
        "add_column",
        lambda table, col, **kw: added_cols.append(
            (table, col, bool(kw.get("if_not_exists")))
        ),
    )
    monkeypatch.setattr(
        alembic.op,
        "create_check_constraint",
        lambda name, table, cond, **kw: created_checks.append(
            (str(name), table, str(cond), bool(kw.get("postgresql_not_valid")))
        ),
    )
    monkeypatch.setattr(alembic.op, "f", lambda name: name)
    monkeypatch.setattr(alembic.op, "get_context", lambda: fake_ctx)
    monkeypatch.setattr(alembic.op, "execute", executed.append)
    monkeypatch.setattr(alembic.op, "drop_table", dropped_tables.append)
    monkeypatch.setattr(
        alembic.op,
        "drop_constraint",
        lambda name, table, **kw: dropped_checks.append(
            (str(name), table, str(kw.get("type_", "")))
        ),
    )
    monkeypatch.setattr(
        alembic.op,
        "drop_column",
        lambda table, name: dropped_cols.append((table, name)),
    )

    module.upgrade()
    # The seat's key turned nullable later (STA-1072); its migration runs on *scratch*.
    monkeypatch.setattr(
        alembic.op,
        "alter_column",
        lambda table, name, **kw: (
            setattr(scratch.tables[table].columns[name], "nullable", kw["nullable"])
            if table in scratch.tables
            else None
        ),
    )
    _load_migration(_OWNER_PAID_MIGRATION).upgrade()
    # The effort an agent ran at came later still (STA-1591).
    with monkeypatch.context() as later_op:
        later_op.setattr(alembic.op, "execute", lambda _statement: None)
        later_op.setattr(
            alembic.op,
            "add_column",
            lambda table, col: scratch.tables[table].append_column(col),
        )
        _load_migration(_EFFORTS_MIGRATION).upgrade()
    # Member labels arrived in STA-1836 across all three seat tables.
    with monkeypatch.context() as labels_op:
        labels_ctx = MagicMock()
        labels_ctx.autocommit_block.side_effect = _autocommit
        labels_op.setattr(alembic.op, "get_context", lambda: labels_ctx)
        labels_op.setattr(alembic.op, "execute", lambda _statement: None)
        labels_op.setattr(
            alembic.op,
            "add_column",
            lambda table, col, **_kw: scratch.tables[table].append_column(col),
        )
        labels_op.setattr(
            alembic.op,
            "create_check_constraint",
            lambda name, table, cond, **_kw: scratch.tables[table].append_constraint(
                sa.CheckConstraint(cond, name=sa.sql.elements.conv(str(name)))
            ),
        )
        _load_migration(_LABELS_MIGRATION).upgrade()
    autocommit_calls.pop()
    # Apply the later root-activity additions before comparing to today's ORM.
    with monkeypatch.context() as activity_op:
        activity_ctx = MagicMock()
        activity_ctx.autocommit_block.side_effect = _autocommit
        activity_op.setattr(alembic.op, "get_context", lambda: activity_ctx)
        activity_op.setattr(alembic.op, "execute", lambda _statement: None)
        activity_op.setattr(alembic.op, "create_table", lambda *_args, **_kw: None)
        activity_op.setattr(
            alembic.op,
            "add_column",
            lambda table, col, **_kw: scratch.tables[table].append_column(col),
        )
        activity_op.setattr(
            alembic.op,
            "create_check_constraint",
            lambda name, table, cond, **_kw: scratch.tables[table].append_constraint(
                sa.CheckConstraint(cond, name=sa.sql.elements.conv(str(name)))
            ),
        )
        _load_migration(_SEAT_GRADES_MIGRATION).upgrade()
    autocommit_calls.pop()
    assert created_tables == [
        "run_group_team_target_seats",
        "job_team_lineups",
        "job_team_seats",
        "job_seat_credentials",
        "trial_team_members",
    ]
    # Diff every created table's columns, PKs, FKs, and CHECKs directly against ORM.
    for table_name in created_tables:
        mig_tbl = scratch.tables[table_name]
        orm_tbl = Base.metadata.tables[table_name]
        later = {"binding"} if table_name == "job_seat_credentials" else set()
        assert {c.name: bool(c.nullable) for c in mig_tbl.columns} == {
            c.name: bool(c.nullable) for c in orm_tbl.columns if c.name not in later
        }, table_name
        assert [c.name for c in mig_tbl.primary_key] == [
            c.name for c in orm_tbl.primary_key
        ], table_name
        mig_fks = {
            (
                tuple(c.name for c in fk.columns),
                tuple(f"{el.column.table.name}.{el.column.name}" for el in fk.elements),
                (fk.ondelete or "").upper(),
            )
            for fk in mig_tbl.foreign_key_constraints
        }
        orm_fks = {
            (
                tuple(c.name for c in fk.columns),
                tuple(f"{el.column.table.name}.{el.column.name}" for el in fk.elements),
                (fk.ondelete or "").upper(),
            )
            for fk in orm_tbl.foreign_key_constraints
        }
        assert mig_fks == orm_fks, table_name
        mig_checks = {
            str(c.name): " ".join(str(c.sqltext).split())
            for c in mig_tbl.constraints
            if isinstance(c, sa.CheckConstraint)
        }
        orm_checks = {
            str(c.name): " ".join(str(c.sqltext).split())
            for c in orm_tbl.constraints
            if isinstance(c, sa.CheckConstraint)
            and not (later and c.name == _BINDING_CHECK)
        }
        assert mig_checks == orm_checks, table_name

    assert created_indexes == [
        (
            "ix_job_seat_credentials_credential_id",
            "job_seat_credentials",
            ["credential_id"],
            True,
        )
    ]
    # Diff every added column and existing-table CHECK directly against ORM tables.
    assert len(added_cols) == 7
    for table_name, col, if_not_exists in added_cols:
        assert if_not_exists is True, f"{table_name}.{col.name}"
        orm_col = Base.metadata.tables[table_name].columns[col.name]
        assert bool(col.nullable) is True
        assert bool(orm_col.nullable) is True
    assert len(created_checks) == 4
    for name, table_name, cond, not_valid in created_checks:
        assert not_valid is True
        orm_checks = {
            str(c.name): " ".join(str(c.sqltext).split())
            for c in Base.metadata.tables[table_name].constraints
            if isinstance(c, sa.CheckConstraint)
        }
        assert orm_checks[name] == " ".join(cond.split())
    assert len(autocommit_calls) == 1
    expected_drops = [
        f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {name}"
        for name, table, _, _ in created_checks
    ]
    expected_validates = [
        f"ALTER TABLE {table} VALIDATE CONSTRAINT {name}"
        for name, table, _, _ in created_checks
    ]
    assert executed == expected_drops + expected_validates

    autocommit_calls.clear()
    executed.clear()
    module.downgrade()
    assert autocommit_calls == []
    assert dropped_tables == [
        "trial_team_members",
        "job_seat_credentials",
        "job_team_seats",
        "job_team_lineups",
        "run_group_team_target_seats",
    ]
    assert len(dropped_checks) == 4
    assert {
        (name, table) for name, table, kind in dropped_checks if kind == "check"
    } == {(name, table) for name, table, _, _ in created_checks}
    assert set(dropped_cols) == {(table, col.name) for table, col, _ in added_cols}


def test_the_efforts_migration_installs_the_ask_the_run_list_registers() -> None:
    """The original ask and added capture together cover the registered columns."""
    table, seeds, columns = next(
        ask for ask in run_list_rows.ASK_TABLES if ask[0] == "trial_team_members"
    )
    module = _load_migration(_EFFORTS_MIGRATION)
    original = tuple(column for column in columns if column != "activity_state")
    built = run_list_rows.ask_sql(table, run_list_rows.ask_key(table), seeds, original)
    assert (module.FUNCTION, *module.TRIGGERS) == built
    capture = _load_migration(
        _MIGRATION.with_name("20261231_trial_seat_score_parts.py")
    )
    source = next(source for source in capture.SOURCES if source[0] == table)
    assert source == (table, run_list_rows.ask_key(table), seeds, columns)


def test_run_list_asks_watch_seat_score_inputs() -> None:
    """Seat activity and grade changes ask the same lineage to refresh."""
    watched = {
        table: set(columns) for table, _seeds, columns in run_list_rows.ASK_TABLES
    }
    assert "activity_state" in watched["trial_team_members"]
    assert "grade_status" in watched["trials"]
    assert {"contract_version", "status"} <= watched["trial_seat_grade_reports"]
    assert {"score", "grader_not_used"} <= watched["trial_seat_grades"]


def test_the_binding_migration_matches_the_orm_and_scans_without_a_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The column and check are the ORM's; the check is validated only after the lock
    is released, and a rerun repeats every step safely."""
    from ge_api.db.tables import JobSeatCredential

    module = _load_migration(_BINDING_MIGRATION)
    steps: list[tuple[str, Any]] = []

    @contextmanager
    def autocommit() -> Any:
        """Record when the migration's transaction ends."""
        steps.append(("commit", None))
        yield

    def add_column(table: str, column: sa.Column[Any], **options: Any) -> None:
        """Compare the column with the ORM's."""
        orm = _table(JobSeatCredential).columns[column.name]
        assert (table, options) == ("job_seat_credentials", {"if_not_exists": True})
        assert column.nullable is orm.nullable is True
        assert isinstance(column.type, type(orm.type))
        steps.append(("add", column.name))

    def add_check(name: str, table: str, condition: str, **options: Any) -> None:
        """Compare the check with the ORM's."""
        assert (table, options) == (
            "job_seat_credentials",
            {"postgresql_not_valid": True},
        )
        assert condition == _check_map(JobSeatCredential)[name]
        steps.append(("check", name))

    context = MagicMock()
    context.autocommit_block.side_effect = autocommit
    for name, value in {
        "add_column": add_column,
        "create_check_constraint": add_check,
        "f": lambda name: name,
        "get_context": lambda: context,
        "execute": lambda sql: steps.append(("sql", sql)),
        "drop_constraint": lambda name, table, **_: steps.append(("drop", name)),
        "drop_column": lambda table, name: steps.append(("drop", name)),
    }.items():
        monkeypatch.setattr(alembic.op, name, value)
    module.upgrade()
    alter = "ALTER TABLE job_seat_credentials"
    assert steps == [
        ("add", "binding"),
        ("sql", f"{alter} DROP CONSTRAINT IF EXISTS {_BINDING_CHECK}"),
        ("check", _BINDING_CHECK),
        ("commit", None),
        ("sql", f"{alter} VALIDATE CONSTRAINT {_BINDING_CHECK}"),
    ]
    steps.clear()
    module.downgrade()
    assert steps == [("drop", _BINDING_CHECK), ("drop", "binding")]


def test_a_seat_with_no_saved_key_can_be_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The columns the migration loosens are the ORM's nullable key columns, and a
    downgrade tightens the same ones."""
    from ge_api.db.tables import JobSeatCredential, PluginRunGatewayRoute

    changed: dict[tuple[str, str], bool] = {}

    def alter(table: str, column: str, *, existing_type: Any, nullable: bool) -> None:
        """Compare the column's type with the ORM's and keep its new nullability."""
        model = {
            "job_seat_credentials": JobSeatCredential,
            "plugin_run_gateway_routes": PluginRunGatewayRoute,
        }[table]
        assert isinstance(_table(model).columns[column].type, type(existing_type))
        changed[table, column] = nullable

    monkeypatch.setattr(alembic.op, "alter_column", alter)
    module = _load_migration(_OWNER_PAID_MIGRATION)
    module.upgrade()
    assert changed == {
        (model.__tablename__, name): bool(_table(model).columns[name].nullable)
        for model, names in (
            (JobSeatCredential, ["credential_id"]),
            (
                PluginRunGatewayRoute,
                ["credential_id", "credential_secret_ref", "catalog_observed_at"],
            ),
        )
        for name in names
    }
    assert set(changed.values()) == {True}
    loosened = set(changed)
    module.downgrade()
    assert changed == dict.fromkeys(loosened, False)


def test_the_labels_migration_matches_the_orm_and_validates_without_locking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Labels DDL matches ORM on all three seat tables and validates after commit."""
    from ge_api.db.tables import JobTeamSeat, RunGroupTeamTargetSeat, TrialTeamMember

    models = {
        "run_group_team_target_seats": RunGroupTeamTargetSeat,
        "job_team_seats": JobTeamSeat,
        "trial_team_members": TrialTeamMember,
    }
    module = _load_migration(_LABELS_MIGRATION)
    steps: list[tuple[Any, ...]] = []

    @contextmanager
    def autocommit() -> Any:
        """Record transaction boundary before VALIDATE CONSTRAINT."""
        steps.append(("commit", None))
        yield

    def add_column(table: str, column: sa.Column[Any], **options: Any) -> None:
        """Compare the added labels column with the ORM definition."""
        orm = _table(models[table]).columns[column.name]
        assert options == {"if_not_exists": True}
        assert column.nullable is orm.nullable is False
        assert isinstance(column.type, type(orm.type))
        steps.append(("add", table, column.name))

    def add_check(name: str, table: str, condition: str, **options: Any) -> None:
        """Compare the NOT VALID labels CHECK constraint with the ORM."""
        assert options == {"postgresql_not_valid": True}
        assert condition == _check_map(models[table])[name]
        steps.append(("check", table, name))

    context = MagicMock()
    context.autocommit_block.side_effect = autocommit
    for name, value in {
        "add_column": add_column,
        "create_check_constraint": add_check,
        "f": lambda name: name,
        "get_context": lambda: context,
        "execute": lambda sql: steps.append(("sql", sql)),
        "drop_constraint": lambda name, table, **_: steps.append(
            ("drop_ck", table, name)
        ),
        "drop_column": lambda table, name: steps.append(("drop_col", table, name)),
    }.items():
        monkeypatch.setattr(alembic.op, name, value)

    module.upgrade()
    expected_upgrade: list[tuple[Any, ...]] = [("sql", "SET LOCAL lock_timeout = '2s'")]
    for table in models:
        ck = f"ck_{table}_labels_is_object"
        expected_upgrade.extend(
            [
                ("add", table, "labels"),
                ("sql", f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {ck}"),
                ("check", table, ck),
            ]
        )
    expected_upgrade.extend(
        [
            (
                "sql",
                "DROP TRIGGER IF EXISTS score_refresh_update ON trial_team_members",
            ),
            (
                "sql",
                module._CREATE_SCORE_TRIGGER(
                    "trial_team_members",
                    "UPDATE",
                    module._UPDATE_ROWS,
                    module._TRIAL_JOB,
                    module._NEW_SCORE_COLUMNS,
                ),
            ),
            ("sql", "DROP TRIGGER IF EXISTS live_change_update ON trial_team_members"),
            ("sql", module._live_update_trigger(module._NEW_LIVE_COLUMNS)),
        ]
    )
    expected_upgrade.append(("commit", None))
    for table in models:
        ck = f"ck_{table}_labels_is_object"
        expected_upgrade.append(
            ("sql", f"ALTER TABLE {table} VALIDATE CONSTRAINT {ck}")
        )
    assert steps == expected_upgrade

    steps.clear()
    module.downgrade()
    expected_downgrade: list[tuple[Any, ...]] = [
        ("sql", "SET LOCAL lock_timeout = '2s'"),
        ("sql", "DROP TRIGGER IF EXISTS live_change_update ON trial_team_members"),
        ("sql", module._live_update_trigger(module._OLD_LIVE_COLUMNS)),
        ("sql", "DROP TRIGGER IF EXISTS score_refresh_update ON trial_team_members"),
        (
            "sql",
            module._CREATE_SCORE_TRIGGER(
                "trial_team_members",
                "UPDATE",
                module._UPDATE_ROWS,
                module._TRIAL_JOB,
                module._OLD_SCORE_COLUMNS,
            ),
        ),
    ]
    for table in reversed(tuple(models)):
        expected_downgrade.extend(
            [
                ("drop_ck", table, f"ck_{table}_labels_is_object"),
                ("drop_col", table, "labels"),
            ]
        )
    assert steps == expected_downgrade
