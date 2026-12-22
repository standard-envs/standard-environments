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


def _load_migration() -> Any:
    """Load the STA-1075A migration module directly from disk."""
    spec = importlib_util.spec_from_file_location("m_20261222_team_lineups", _MIGRATION)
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

    assert set(_table(JobSeatCredential).columns.keys()) == {
        "job_id",
        "seat_name",
        "credential_id",
        "created_at",
    }
    assert "ck_job_seat_credentials_seat_name_nonempty" in _check_map(JobSeatCredential)

    assert set(_table(TrialTeamMember).columns.keys()) == {
        "trial_id",
        "seat_name",
        "role",
        "planned_cli",
        "planned_model",
        "planned_reasoning",
        "observed_cli",
        "observed_model",
        "observed_version",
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
    }
    member_checks = _check_map(TrialTeamMember)
    assert PG_DIGEST_REGEX in member_checks["ck_trial_team_members_trace_digest_format"]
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
    """Upgrade creates 5 tables + NOT VALID checks; downgrade stays single-tx."""
    module = _load_migration()
    assert module.down_revision == "09b73d1ee5c8"
    assert Path(API_ROOT / "migrations" / "HEAD").read_text().strip() == module.revision

    created_tables: list[str] = []
    created_indexes: list[tuple[str, str, list[str]]] = []
    added_cols: list[tuple[str, str, bool]] = []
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

    fake_ctx = MagicMock()
    fake_ctx.autocommit_block.side_effect = _autocommit

    monkeypatch.setattr(
        alembic.op,
        "create_table",
        lambda name, *args, **kw: created_tables.append(name),
    )
    monkeypatch.setattr(
        alembic.op,
        "create_index",
        lambda name, table, cols, **kw: created_indexes.append(
            (name, table, list(cols))
        ),
    )
    monkeypatch.setattr(
        alembic.op,
        "add_column",
        lambda table, col, **kw: added_cols.append(
            (table, col.name, bool(col.nullable))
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
    assert created_tables == [
        "run_group_team_target_seats",
        "job_team_lineups",
        "job_team_seats",
        "job_seat_credentials",
        "trial_team_members",
    ]
    assert created_indexes == [
        (
            "ix_job_seat_credentials_credential_id",
            "job_seat_credentials",
            ["credential_id"],
        )
    ]
    assert added_cols == [
        ("run_group_targets", "lineup_digest", True),
        ("run_group_targets", "lineup_label", True),
        ("trials", "grader_task_digest", True),
        ("trials", "rubric_revision", True),
        ("trials", "grade_status", True),
        ("trial_grades", "grader_task_digest", True),
        ("trial_grades", "rubric_revision", True),
    ]
    assert len(created_checks) == 4
    assert all(not_valid for _, _, _, not_valid in created_checks)
    assert len(autocommit_calls) == 1
    assert executed == [
        f"ALTER TABLE {table} VALIDATE CONSTRAINT {name}"
        for name, table, _, _ in created_checks
    ]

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
    assert set(dropped_cols) == {(table, col) for table, col, _ in added_cols}
