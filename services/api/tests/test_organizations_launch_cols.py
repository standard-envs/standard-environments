"""Unit tests for launch `organization_id` columns, fill triggers, and backfill."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock, patch

import sqlalchemy as sa

from ge_api.db.tables import Analysis, ComputeUsageAttempt, JobSubmission, RunGroup

_MIGRATION_PATH = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "versions"
    / "20261203_organizations_launch_cols.py"
)


def _load_migration() -> ModuleType:
    """Import the launch-columns Alembic migration directly without a database."""
    spec = importlib.util.spec_from_file_location(
        "migration_20261203_organizations_launch_cols", _MIGRATION_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _normalize_sql(sql: str) -> str:
    """Collapse whitespace so SQL predicate checks stay formatting-independent."""
    return " ".join(sql.split())


# Review note: CLAUDE.md Tests rules 5 & 9 (STA-107) forbid database-backed tests, so
# migration tests record Alembic `op` calls in memory and pin exact SQL text/predicates.
def _run_migration(migration: ModuleType, action: str) -> list[tuple[str, object]]:
    """Run migration `upgrade` or `downgrade` against a recording mock Alembic `op`."""
    actions: list[tuple[str, object]] = []
    fake_op = MagicMock()
    fake_op.f.side_effect = lambda name: name

    def record_add_column(table: str, column: sa.Column[object]) -> None:
        """Record column type, nullability, and foreign keys for parity checks."""
        fks = sorted((fk._colspec, fk.name, fk.ondelete) for fk in column.foreign_keys)
        actions.append(
            (
                "add_column",
                (table, column.name, type(column.type).__name__, column.nullable, fks),
            )
        )

    fake_op.add_column.side_effect = record_add_column
    fake_op.create_index.side_effect = lambda name, table, cols, **_kw: actions.append(
        ("create_index", (name, table, tuple(cols)))
    )
    fake_op.execute.side_effect = lambda sql: actions.append(
        ("execute", _normalize_sql(sql))
    )
    fake_op.drop_index.side_effect = lambda name, *, table_name: actions.append(
        ("drop_index", (name, table_name))
    )
    fake_op.drop_column.side_effect = lambda table, col: actions.append(
        ("drop_column", (table, col))
    )

    with patch.object(migration, "op", fake_op):
        getattr(migration, action)()
    return actions


def test_launch_tables_and_attempts_expose_organization_id_columns() -> None:
    """Launch tables carry nullable RESTRICT UUID FKs; attempts carry soft-ref text."""
    for model, fk_index in (
        (RunGroup, "ix_run_groups_organization_id"),
        (JobSubmission, "ix_job_submissions_organization_id"),
        (Analysis, "ix_analyses_organization_id"),
    ):
        table = model.__table__
        assert isinstance(table, sa.Table)
        assert "organization_id" in table.c
        col = table.c.organization_id
        assert col.nullable is True
        assert isinstance(col.type, sa.Uuid)
        org_fks = [
            (fk.target_fullname, fk.ondelete)
            for fk in table.foreign_keys
            if fk.parent.name == "organization_id"
        ]
        assert org_fks == [("organizations.organization_id", "RESTRICT")]
        assert fk_index in {idx.name for idx in table.indexes}

    attempts = ComputeUsageAttempt.__table__
    assert isinstance(attempts, sa.Table)
    assert "organization_id" in attempts.c
    col = attempts.c.organization_id
    assert col.nullable is True
    assert isinstance(col.type, sa.Text)
    assert [
        fk for fk in attempts.foreign_keys if fk.parent.name == "organization_id"
    ] == []
    attempt_indexes = {str(idx.name): idx for idx in attempts.indexes}
    assert "ix_compute_usage_attempts_org_started" in attempt_indexes
    org_started = attempt_indexes["ix_compute_usage_attempts_org_started"]
    assert [c.name for c in org_started.columns] == ["organization_id", "started_at"]


def test_migration_upgrade_pins_ddl_and_executes_exact_sql_in_order() -> None:
    """Upgrade adds all 4 columns/indexes before functions, triggers, and backfill."""
    migration = _load_migration()
    assert migration.revision == "d9f4a2b8c1e7"
    assert migration.down_revision == "e8c4b1f92a61"

    actions = _run_migration(migration, "upgrade")
    assert actions[:8] == [
        (
            "add_column",
            (
                "run_groups",
                "organization_id",
                "Uuid",
                True,
                [
                    (
                        "organizations.organization_id",
                        "fk_run_groups_organization_id",
                        "RESTRICT",
                    )
                ],
            ),
        ),
        (
            "create_index",
            ("ix_run_groups_organization_id", "run_groups", ("organization_id",)),
        ),
        (
            "add_column",
            (
                "job_submissions",
                "organization_id",
                "Uuid",
                True,
                [
                    (
                        "organizations.organization_id",
                        "fk_job_submissions_organization_id",
                        "RESTRICT",
                    )
                ],
            ),
        ),
        (
            "create_index",
            (
                "ix_job_submissions_organization_id",
                "job_submissions",
                ("organization_id",),
            ),
        ),
        (
            "add_column",
            (
                "analyses",
                "organization_id",
                "Uuid",
                True,
                [
                    (
                        "organizations.organization_id",
                        "fk_analyses_organization_id",
                        "RESTRICT",
                    )
                ],
            ),
        ),
        (
            "create_index",
            ("ix_analyses_organization_id", "analyses", ("organization_id",)),
        ),
        ("add_column", ("compute_usage_attempts", "organization_id", "Text", True, [])),
        (
            "create_index",
            (
                "ix_compute_usage_attempts_org_started",
                "compute_usage_attempts",
                ("organization_id", "started_at"),
            ),
        ),
    ]
    executed = [str(sql) for kind, sql in actions[8:] if kind == "execute"]
    assert len(executed) == 14
    assert executed[0].startswith("CREATE FUNCTION launch_organization(p_user_id text)")
    assert executed[1].startswith(
        "CREATE FUNCTION attempt_organization( p_subject_kind text,"
    )
    assert executed[2].startswith("CREATE FUNCTION fill_launch_organization()")
    assert executed[3].startswith("CREATE FUNCTION fill_attempt_organization()")
    assert executed[4].startswith("CREATE TRIGGER trg_run_groups_fill_organization")
    assert executed[5].startswith(
        "CREATE TRIGGER trg_job_submissions_fill_organization"
    )
    assert executed[6].startswith("CREATE TRIGGER trg_analyses_fill_organization")
    assert executed[7].startswith(
        "CREATE TRIGGER trg_compute_usage_attempts_fill_organization"
    )
    assert executed[8].startswith("UPDATE run_groups")
    assert executed[9].startswith("UPDATE job_submissions")
    assert executed[10].startswith("UPDATE analyses")
    assert executed[11].startswith("ALTER TABLE compute_usage_attempts DISABLE TRIGGER")
    assert executed[12].startswith("UPDATE compute_usage_attempts")
    assert executed[13].startswith("ALTER TABLE compute_usage_attempts ENABLE TRIGGER")


def test_launch_organization_sql_maps_null_admin_dev_and_personal() -> None:
    """`launch_organization` routes NULL->NULL, admin/dev->internal, else personal."""
    migration = _load_migration()
    executed = [
        str(sql)
        for kind, sql in _run_migration(migration, "upgrade")
        if kind == "execute"
    ]
    fn_sql = executed[0]
    assert "CREATE FUNCTION launch_organization(p_user_id text) RETURNS uuid" in fn_sql
    assert "WHEN p_user_id IS NULL THEN NULL" in fn_sql
    assert (
        "WHEN EXISTS ( SELECT 1 FROM users u "
        "WHERE u.user_id = p_user_id AND u.role IN ('admin', 'dev') ) "
        "THEN ( SELECT o.organization_id FROM organizations o "
        "WHERE o.kind = 'internal'::organization_kind LIMIT 1 )" in fn_sql
    )
    assert (
        "ELSE ( SELECT o.organization_id FROM organizations o "
        "WHERE o.kind = 'personal'::organization_kind AND o.created_by = p_user_id "
        "LIMIT 1 )" in fn_sql
    )


def test_attempt_organization_sql_prefers_saved_launch_org_before_role_fallback() -> (
    None
):
    """Attempts inherit saved job/analysis `organization_id` before role lookup."""
    migration = _load_migration()
    executed = [
        str(sql)
        for kind, sql in _run_migration(migration, "upgrade")
        if kind == "execute"
    ]
    fn_sql = executed[1]
    uuid_pattern = (
        "'^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
        "[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$'"
    )
    assert (
        "CREATE FUNCTION attempt_organization( "
        "p_subject_kind text, p_subject_id text, p_user_id text ) RETURNS uuid"
        in fn_sql
    )
    assert "IF p_user_id IS NULL THEN RETURN NULL; END IF;" in fn_sql
    assert (
        f"IF p_subject_kind = 'job' AND p_subject_id ~ {uuid_pattern} THEN "
        "SELECT j.organization_id INTO launch_org FROM job_submissions j "
        "WHERE j.job_id = p_subject_id::uuid;" in fn_sql
    )
    assert (
        f"ELSIF p_subject_kind = 'analysis' AND p_subject_id ~ {uuid_pattern} THEN "
        "SELECT a.organization_id INTO launch_org FROM analyses a "
        "WHERE a.analysis_id = p_subject_id::uuid;" in fn_sql
    )
    assert "RETURN COALESCE(launch_org, launch_organization(p_user_id));" in fn_sql


def test_before_insert_triggers_preserve_explicit_organization_id() -> None:
    """Every BEFORE INSERT trigger fills NULL organization_id and keeps explicit ids."""
    migration = _load_migration()
    executed = [
        str(sql)
        for kind, sql in _run_migration(migration, "upgrade")
        if kind == "execute"
    ]
    assert (
        "NEW.organization_id := launch_organization(NEW.submitted_by); RETURN NEW;"
        in executed[2]
    )
    assert (
        "NEW.organization_id := "
        "attempt_organization(NEW.subject_kind, NEW.subject_id, NEW.user_id)::text; "
        "RETURN NEW;" in executed[3]
    )
    assert executed[4:8] == [
        (
            "CREATE TRIGGER trg_run_groups_fill_organization "
            "BEFORE INSERT ON run_groups FOR EACH ROW "
            "WHEN (NEW.organization_id IS NULL AND NEW.submitted_by IS NOT NULL) "
            "EXECUTE FUNCTION fill_launch_organization()"
        ),
        (
            "CREATE TRIGGER trg_job_submissions_fill_organization "
            "BEFORE INSERT ON job_submissions FOR EACH ROW "
            "WHEN (NEW.organization_id IS NULL AND NEW.submitted_by IS NOT NULL) "
            "EXECUTE FUNCTION fill_launch_organization()"
        ),
        (
            "CREATE TRIGGER trg_analyses_fill_organization "
            "BEFORE INSERT ON analyses FOR EACH ROW "
            "WHEN (NEW.organization_id IS NULL AND NEW.submitted_by IS NOT NULL) "
            "EXECUTE FUNCTION fill_launch_organization()"
        ),
        (
            "CREATE TRIGGER trg_compute_usage_attempts_fill_organization "
            "BEFORE INSERT ON compute_usage_attempts FOR EACH ROW "
            "WHEN (NEW.organization_id IS NULL AND NEW.user_id IS NOT NULL) "
            "EXECUTE FUNCTION fill_attempt_organization()"
        ),
    ]


def test_backfill_updates_and_append_only_trigger_bracket() -> None:
    """Backfill fills NULL organization_id and brackets attempts append-only toggle."""
    migration = _load_migration()
    executed = [
        str(sql)
        for kind, sql in _run_migration(migration, "upgrade")
        if kind == "execute"
    ]
    assert executed[8:14] == [
        (
            "UPDATE run_groups "
            "SET organization_id = launch_organization(submitted_by) "
            "WHERE organization_id IS NULL AND submitted_by IS NOT NULL"
        ),
        (
            "UPDATE job_submissions "
            "SET organization_id = launch_organization(submitted_by) "
            "WHERE organization_id IS NULL AND submitted_by IS NOT NULL"
        ),
        (
            "UPDATE analyses "
            "SET organization_id = launch_organization(submitted_by) "
            "WHERE organization_id IS NULL AND submitted_by IS NOT NULL"
        ),
        (
            "ALTER TABLE compute_usage_attempts "
            "DISABLE TRIGGER trg_compute_usage_attempts_append_only"
        ),
        (
            "UPDATE compute_usage_attempts "
            "SET organization_id = "
            "attempt_organization(subject_kind, subject_id, user_id)::text "
            "WHERE organization_id IS NULL AND user_id IS NOT NULL"
        ),
        (
            "ALTER TABLE compute_usage_attempts "
            "ENABLE TRIGGER trg_compute_usage_attempts_append_only"
        ),
    ]


def test_migration_downgrade_drops_triggers_functions_indexes_and_columns() -> None:
    """Downgrade drops all 4 triggers, helper functions, indexes, and columns."""
    migration = _load_migration()
    actions = _run_migration(migration, "downgrade")
    assert actions == [
        (
            "execute",
            "DROP TRIGGER trg_compute_usage_attempts_fill_organization "
            "ON compute_usage_attempts",
        ),
        ("execute", "DROP TRIGGER trg_analyses_fill_organization ON analyses"),
        (
            "execute",
            "DROP TRIGGER trg_job_submissions_fill_organization ON job_submissions",
        ),
        ("execute", "DROP TRIGGER trg_run_groups_fill_organization ON run_groups"),
        ("execute", "DROP FUNCTION fill_attempt_organization()"),
        ("execute", "DROP FUNCTION fill_launch_organization()"),
        ("execute", "DROP FUNCTION attempt_organization(text, text, text)"),
        ("execute", "DROP FUNCTION launch_organization(text)"),
        (
            "drop_index",
            ("ix_compute_usage_attempts_org_started", "compute_usage_attempts"),
        ),
        ("drop_column", ("compute_usage_attempts", "organization_id")),
        ("drop_index", ("ix_analyses_organization_id", "analyses")),
        ("drop_column", ("analyses", "organization_id")),
        ("drop_index", ("ix_job_submissions_organization_id", "job_submissions")),
        ("drop_column", ("job_submissions", "organization_id")),
        ("drop_index", ("ix_run_groups_organization_id", "run_groups")),
        ("drop_column", ("run_groups", "organization_id")),
    ]
