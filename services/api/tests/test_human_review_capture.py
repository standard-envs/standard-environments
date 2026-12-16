"""Mocked registry, schema, privacy, and migration-parity tests for STA-859B."""

from __future__ import annotations

import ast
import importlib.util
import json
import re
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import ge_api.db.tables as db_tables
from ge_api.db.base import Base

REPO_ROOT = Path(__file__).resolve().parents[3]
MIGRATION_PATH = (
    REPO_ROOT / "services/api/migrations/versions/20261216_human_review_capture.py"
)
ZERO_PUBLICATION_PATH = REPO_ROOT / "services/zero/publication.json"

EXPECTED_TABLES = {
    "job_submissions",
    "run_group_attempt_executions",
    "run_group_jobs",
    "run_group_attempt_current_executions",
    "run_group_tasks",
    "run_groups",
    "run_group_task_revisions",
    "human_review_collections",
    "tasks",
}


def _load_migration() -> Any:
    """Import the STA-859B capture migration module directly from disk."""
    spec = importlib.util.spec_from_file_location(MIGRATION_PATH.stem, MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_registry_covers_all_nine_tables_real_columns_and_predicates() -> None:
    """One registry drives DDL for all nine source tables with real columns, no
    deferred settle triggers, and targeted update predicates."""
    from ge_api.services.human_review_capture import (
        CAPTURE_REGISTRY,
        COLLECTION_UPDATE_TRIGGER,
        DUE_RESET_TRIGGER,
        JOB_UPDATE_TRIGGER,
        ROUTE_TOKEN_TRIGGER,
        ROW_TRIGGERS,
        TASK_UPDATE_TRIGGER,
        capture_sql,
    )

    assert {entry.table for entry in CAPTURE_REGISTRY} == EXPECTED_TABLES
    for entry in CAPTURE_REGISTRY:
        real_cols = set(Base.metadata.tables[entry.table].columns.keys())
        assert set(entry.pk_columns) <= real_cols
        assert set(entry.watched_columns) <= real_cols
        assert entry.events
    for row_trg in ROW_TRIGGERS:
        real_cols = set(Base.metadata.tables[row_trg.table].columns.keys())
        assert set(row_trg.update_of) <= real_cols

    assert ROUTE_TOKEN_TRIGGER.table == "job_submissions"
    assert "OLD.deployment IS DISTINCT FROM NEW.deployment" in ROUTE_TOKEN_TRIGGER.when
    assert JOB_UPDATE_TRIGGER.table == "job_submissions"
    assert JOB_UPDATE_TRIGGER.update_of == ("finished_at", "deployment", "job_id")
    assert TASK_UPDATE_TRIGGER.table == "run_group_tasks"
    assert set(TASK_UPDATE_TRIGGER.update_of) == {
        "group_id",
        "ordinal",
        "task_id",
        "task_digest",
        "review_snapshot",
    }
    assert DUE_RESET_TRIGGER.table == "run_group_tasks"
    assert DUE_RESET_TRIGGER.update_of == ("review_prepared_at",)
    assert (
        "NEW.review_snapshot IS NOT NULL AND NEW.review_prepared_at IS NULL"
        in DUE_RESET_TRIGGER.when
    )
    assert COLLECTION_UPDATE_TRIGGER.table == "human_review_collections"
    assert set(COLLECTION_UPDATE_TRIGGER.update_of) == {
        "collection_id",
        "artifacts_pending",
        "scope_key",
        "task_org",
        "task_name",
        "task_id",
    }

    rendered = "\n".join(capture_sql())
    # No deferred settle pass, no advisory locks, no cross-transaction conflict targets.
    assert "DEFERRABLE" not in rendered
    assert "CONSTRAINT TRIGGER" not in rendered
    assert "pg_advisory" not in rendered
    assert "ON CONFLICT" not in rendered
    assert "UPDATE run_group_tasks" not in rendered

    # Every trigger function runs with JIT off.
    created_fns = re.findall(r"CREATE FUNCTION (\w+)\(\) RETURNS trigger", rendered)
    jit_off_fns = re.findall(r"ALTER FUNCTION (\w+)\(\) SET jit = off", rendered)
    assert created_fns
    assert set(created_fns) == set(jit_off_fns)

    # Route token generation and distinct retag vs finish rules on job_submissions.
    assert "NEW.review_route_token := gen_random_uuid()" in rendered
    assert "NEW.finished_at IS NOT NULL" in rendered
    assert "NEW.deployment IS DISTINCT FROM OLD.deployment" in rendered
    assert "OLD.review_route_token" in rendered
    assert "NEW.review_route_token" in rendered

    # Retained predecessor retries captured without restricting to current execution.
    exec_entry = next(
        e for e in CAPTURE_REGISTRY if e.table == "run_group_attempt_executions"
    )
    assert {"automatic_retry_evaluated_at", "automatic_retry_decision"} <= set(
        exec_entry.watched_columns
    )
    assert "run_group_attempt_current_executions" not in "\n".join(
        stmt for stmt in capture_sql() if "hr_cap_run_group_attempt_executions" in stmt
    )

    # Ordinary coverage writes on human_review_collections do not enqueue capture rows;
    # task_id is watched because a non-ready round refresh can repoint it.
    coll_entry = next(
        e for e in CAPTURE_REGISTRY if e.table == "human_review_collections"
    )
    assert set(coll_entry.watched_columns) == {
        "artifacts_pending",
        "scope_key",
        "task_org",
        "task_name",
        "task_id",
    }
    coll_update_sql = "\n".join(
        stmt
        for stmt in capture_sql()
        if "hr_cap_human_review_collections_update" in stmt
    )
    assert "task_id" in coll_update_sql
    assert "'old_task_id', OLD.task_id" in coll_update_sql
    for ignored in (
        "coverage",
        "state",
        "inventory_digest",
        "intended_count",
        "updated_at",
    ):
        assert ignored not in coll_entry.watched_columns

    # Current-execution updates ignore updated_at-only writes.
    curr_entry = next(
        e for e in CAPTURE_REGISTRY if e.table == "run_group_attempt_current_executions"
    )
    assert set(curr_entry.watched_columns) == {"attempt_number", "job_id"}

    # Task-family delete and rename preserve OLD coordinates; pins cover every task.
    tasks_entry = next(e for e in CAPTURE_REGISTRY if e.table == "tasks")
    assert set(tasks_entry.events) == {"UPDATE", "DELETE"}
    assert set(tasks_entry.watched_columns) == {"org", "name"}
    pins_entry = next(
        e for e in CAPTURE_REGISTRY if e.table == "run_group_task_revisions"
    )
    assert set(pins_entry.events) == {"INSERT", "UPDATE", "DELETE"}


def test_private_tables_and_tokens_are_fk_free_exported_and_out_of_zero() -> None:
    """New tables are exported, FK-free, indexed, and excluded from Zero publication,
    and both token columns are nullable UUIDs with no rewrite default."""
    for name in (
        "HumanReviewRequest",
        "HumanReviewRecipient",
        "HumanReviewCaptureState",
    ):
        assert hasattr(db_tables, name)
        assert name in db_tables.__all__

    for table_name in (
        "human_review_requests",
        "human_review_recipients",
        "human_review_capture_state",
    ):
        table = Base.metadata.tables[table_name]
        assert not table.foreign_keys

    req_indexes = {
        ix.name for ix in Base.metadata.tables["human_review_requests"].indexes
    }
    assert {
        "ix_human_review_requests_attempt_order",
        "ix_human_review_requests_new_deployment",
        "ix_human_review_requests_old_deployment",
        "ix_human_review_requests_unrouted",
    } <= req_indexes

    rec_indexes = {
        ix.name for ix in Base.metadata.tables["human_review_recipients"].indexes
    }
    assert {
        "ix_human_review_recipients_deployment_owner",
        "ix_human_review_recipients_scope_family",
        "ix_human_review_recipients_source_job",
    } <= rec_indexes

    route_col = Base.metadata.tables["job_submissions"].columns["review_route_token"]
    assert route_col.nullable is True
    assert route_col.server_default is None
    claim_col = Base.metadata.tables["run_group_tasks"].columns["review_claim_token"]
    assert claim_col.nullable is True
    assert claim_col.server_default is None

    pub = json.loads(ZERO_PUBLICATION_PATH.read_text())
    published_tables = {
        entry["table"]: set(entry["columns"]) for entry in pub["tables"]
    }
    for private_table in (
        "human_review_requests",
        "human_review_recipients",
        "human_review_capture_state",
    ):
        assert private_table not in published_tables
    assert "review_route_token" not in published_tables.get("job_submissions", set())
    assert "review_claim_token" not in published_tables.get("run_group_tasks", set())


def test_migration_upgrade_and_downgrade_are_exact_inverses() -> None:
    """Migration upgrade installs every registry DDL statement and downgrade drops
    every trigger, function, index, table, and column cleanly."""
    from ge_api.services.human_review_capture import (
        capture_downgrade_sql,
        capture_sql,
    )

    up_sql = list(capture_sql())
    down_sql = list(capture_downgrade_sql())

    created_triggers = [
        m.groups()
        for stmt in up_sql
        if (
            m := re.search(
                r"CREATE TRIGGER (\w+)\s+(?:BEFORE|AFTER)\s+.+?\s+ON\s+(\w+)",
                stmt,
                re.DOTALL,
            )
        )
    ]
    dropped_triggers = [
        m.groups()
        for stmt in down_sql
        if (m := re.fullmatch(r"DROP TRIGGER IF EXISTS (\w+) ON (\w+)", stmt.strip()))
    ]
    assert created_triggers
    assert set(created_triggers) == set(dropped_triggers)
    assert len(created_triggers) == len(dropped_triggers)

    created_fns = [
        m.group(1)
        for stmt in up_sql
        if (m := re.search(r"CREATE FUNCTION (\w+)\(\) RETURNS trigger", stmt))
    ]
    dropped_fns = [
        m.group(1)
        for stmt in down_sql
        if (m := re.fullmatch(r"DROP FUNCTION IF EXISTS (\w+)\(\)", stmt.strip()))
    ]
    assert created_fns
    assert set(created_fns) == set(dropped_fns)
    assert len(created_fns) == len(dropped_fns)

    migration_text = MIGRATION_PATH.read_text()
    imported_modules = {
        *(
            node.module or ""
            for node in ast.walk(ast.parse(migration_text))
            if isinstance(node, ast.ImportFrom)
        ),
        *(
            alias.name
            for node in ast.walk(ast.parse(migration_text))
            if isinstance(node, ast.Import)
            for alias in node.names
        ),
    }
    assert all("human_review_capture" not in mod for mod in imported_modules)
    assert "`test_migration_upgrade_and_downgrade_are_exact_inverses`" in migration_text

    migration = _load_migration()
    migration.op = MagicMock()
    migration.upgrade()
    ran_up = [call.args[0] for call in migration.op.execute.call_args_list]
    assert ran_up == ["SET LOCAL lock_timeout = '2s'", *up_sql]
    created_tables = [call.args[0] for call in migration.op.create_table.call_args_list]
    assert created_tables == [
        "human_review_requests",
        "human_review_recipients",
        "human_review_capture_state",
    ]
    added_cols = [
        (call.args[0], call.args[1].name)
        for call in migration.op.add_column.call_args_list
    ]
    assert added_cols == [
        ("job_submissions", "review_route_token"),
        ("run_group_tasks", "review_claim_token"),
    ]

    migration.op = MagicMock()
    migration.downgrade()
    ran_down = [call.args[0] for call in migration.op.execute.call_args_list]
    assert ran_down == ["SET LOCAL lock_timeout = '2s'", *down_sql]
    dropped_tables = [call.args[0] for call in migration.op.drop_table.call_args_list]
    assert dropped_tables == [
        "human_review_capture_state",
        "human_review_recipients",
        "human_review_requests",
    ]
    dropped_cols = [
        (call.args[0], call.args[1]) for call in migration.op.drop_column.call_args_list
    ]
    assert dropped_cols == [
        ("run_group_tasks", "review_claim_token"),
        ("job_submissions", "review_route_token"),
    ]
