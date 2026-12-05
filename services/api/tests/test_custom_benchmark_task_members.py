"""Custom benchmark member projection: ORM shape, statement triggers, rollback,
and exact Zero publication pins (no database, <1s each)."""

from __future__ import annotations

import json
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from unittest.mock import MagicMock, patch

from ge_api.db.tables import CustomBenchmarkTaskMember

MIGRATION_PATH = (
    Path(__file__).parents[1]
    / "migrations"
    / "versions"
    / "20261204_custom_benchmark_task_members.py"
)
ZERO_PUBLICATION = Path(__file__).parents[2] / "zero" / "publication.json"

EXPECTED_COLUMNS = [
    "app_slugs",
    "benchmark_id",
    "category",
    "contributor_id",
    "created_at",
    "difficulty",
    "digest",
    "domain",
    "forked_from_digest",
    "name",
    "ordinal",
    "org",
    "primary_capability_key",
    "primary_domain_key",
    "provenance",
    "state",
    "tags",
    "task_digest",
    "task_id",
    "title",
    "version",
    "visibility",
]
#: Counts and readiness STA-374 stores per row; the signed-out counts stay unpublished.
STORED_FACTS = ["public_graded_trial_count", "public_run_count"]
PUBLISHED_FACTS = [
    "run_readiness",
    "signed_in_graded_trial_count",
    "signed_in_run_count",
]

# Review note: CLAUDE.md Tests rule 5 forbids database-backed tests, so migration
# contracts are pinned offline by capturing mocked Alembic DDL statements.


def _load_migration():
    """Load the custom member projection migration outside Alembic's runner."""
    spec = spec_from_file_location("custom_benchmark_task_members", MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _capture_upgrade() -> tuple[MagicMock, str, str]:
    """Run upgrade() on a mocked Alembic op and return (op, raw_sql, normalized)."""
    module = _load_migration()
    up = MagicMock()
    with patch.object(module, "op", up):
        module.upgrade()
    raw = "\n".join(call.args[0] for call in up.execute.call_args_list)
    return up, raw, " ".join(raw.split())


def test_orm_model_has_no_foreign_keys_and_matches_published_columns() -> None:
    """No FK keeps `tasks` UPDATE triggers from locking `custom_benchmarks`, and the
    ORM columns are the projection plus its stored counts and readiness."""
    table = CustomBenchmarkTaskMember.__table__
    assert table.name == "custom_benchmark_task_members"
    assert not table.foreign_keys
    assert [col.name for col in table.primary_key.columns] == [
        "benchmark_id",
        "ordinal",
    ]
    assert sorted(col.name for col in table.columns) == sorted(
        EXPECTED_COLUMNS + STORED_FACTS + PUBLISHED_FACTS
    )


def test_migration_creates_table_index_and_pins_projection_mapping() -> None:
    """Upgrade creates the table and index, and pins all 22 projected columns,
    exact digest join, and conflict update assignments."""
    up, raw, normalized = _capture_upgrade()
    assert any(
        call.args[0] == "custom_benchmark_task_members"
        for call in up.create_table.call_args_list
    )
    assert any(
        call.args[0] == "ix_custom_benchmark_task_members_task"
        for call in up.create_index.call_args_list
    )
    expected_projection = (
        "INSERT INTO custom_benchmark_task_members ( "
        "benchmark_id, ordinal, task_id, task_digest, contributor_id, org, name, "
        "title, domain, category, difficulty, tags, app_slugs, primary_domain_key, "
        "primary_capability_key, visibility, provenance, state, version, digest, "
        "forked_from_digest, created_at ) "
        "SELECT m.benchmark_id, m.ordinal, m.task_id, m.task_digest, "
        "t.contributor_id, t.org, t.name, t.title, t.domain, t.category, "
        "t.difficulty, to_jsonb(t.tags), to_jsonb(t.app_slugs), "
        "(SELECT a.term_key FROM task_taxonomy_assignments a "
        "WHERE a.task_id = t.task_id AND a.axis = 'domain' AND a.is_primary "
        "ORDER BY a.taxonomy_version DESC LIMIT 1), "
        "(SELECT a.term_key FROM task_taxonomy_assignments a "
        "WHERE a.task_id = t.task_id AND a.axis = 'capability' AND a.is_primary "
        "ORDER BY a.taxonomy_version DESC LIMIT 1), "
        "t.visibility::text, t.provenance::text, t.state::text, t.version, "
        "t.digest, t.forked_from_digest, t.created_at "
        "FROM custom_benchmark_tasks m "
        "JOIN tasks t ON t.task_id = m.task_id AND t.digest = m.task_digest"
    )
    assert normalized.count(expected_projection) == 2
    assert (
        "ON CONFLICT (benchmark_id, ordinal) DO UPDATE SET "
        "task_id = EXCLUDED.task_id, task_digest = EXCLUDED.task_digest, "
        "contributor_id = EXCLUDED.contributor_id, org = EXCLUDED.org, "
        "name = EXCLUDED.name, title = EXCLUDED.title, domain = EXCLUDED.domain, "
        "category = EXCLUDED.category, difficulty = EXCLUDED.difficulty, "
        "tags = EXCLUDED.tags, app_slugs = EXCLUDED.app_slugs, "
        "primary_domain_key = EXCLUDED.primary_domain_key, "
        "primary_capability_key = EXCLUDED.primary_capability_key, "
        "visibility = EXCLUDED.visibility, provenance = EXCLUDED.provenance, "
        "state = EXCLUDED.state, version = EXCLUDED.version, "
        "digest = EXCLUDED.digest, "
        "forked_from_digest = EXCLUDED.forked_from_digest, "
        "created_at = EXCLUDED.created_at" in normalized
    )
    assert "ORDER BY m.benchmark_id, m.ordinal" in raw
    assert "ON CONFLICT (benchmark_id, ordinal) DO NOTHING" in raw


def test_migration_locks_pruning_and_task_update_comparison() -> None:
    """Refresh helpers enforce global lock ordering, prune removed memberships,
    and compare every mutable projected task column on UPDATE."""
    _, raw, normalized = _capture_upgrade()
    assert "pg_advisory_xact_lock" not in raw
    assert "c.task_digest = m.task_digest" in raw
    assert (
        "WHERE (n.contributor_id, n.org, n.name, n.title, n.domain, n.category, "
        "n.difficulty, n.tags, n.app_slugs, n.visibility, n.provenance, "
        "n.state, n.version, n.digest, n.forked_from_digest) IS DISTINCT FROM "
        "(o.contributor_id, o.org, o.name, o.title, o.domain, o.category, "
        "o.difficulty, o.tags, o.app_slugs, o.visibility, o.provenance, "
        "o.state, o.version, o.digest, o.forked_from_digest);" in normalized
    )
    assert (
        "PERFORM 1 FROM tasks WHERE task_id = ANY(targets) "
        "ORDER BY task_id FOR NO KEY UPDATE;" in normalized
    )
    assert (
        normalized.count(
            "PERFORM 1 FROM task_keys WHERE task_id = ANY(targets) "
            "AND key = 'audience:evidence' ORDER BY task_id FOR UPDATE;"
        )
        == 2
    )
    assert (
        normalized.index("ORDER BY task_id FOR NO KEY UPDATE;")
        < normalized.index("ORDER BY task_id FOR UPDATE;")
        < normalized.index("ON CONFLICT (benchmark_id, ordinal) DO UPDATE")
    )
    assert (
        normalized.count(
            "refresh_custom_benchmark_member_tasks( targets, prune => false, "
            "lock_tasks => true );"
        )
        == 3
    )
    assert (
        normalized.count(
            "refresh_custom_benchmark_member_tasks( targets, prune => false, "
            "lock_tasks => false );"
        )
        == 2
    )
    assert (
        "refresh_custom_benchmark_member_tasks( targets, prune => true, "
        "lock_tasks => false );" in normalized
    )
    assert (
        "DELETE FROM custom_benchmark_task_members m "
        "USING (SELECT DISTINCT benchmark_id, ordinal FROM old_rows) gone "
        "WHERE m.benchmark_id = gone.benchmark_id AND m.ordinal = gone.ordinal "
        "AND NOT EXISTS ( SELECT 1 FROM custom_benchmark_tasks c "
        "WHERE c.benchmark_id = m.benchmark_id AND c.ordinal = m.ordinal );"
        in normalized
    )


def test_migration_trigger_order_seed_sequence_and_downgrade() -> None:
    """Trigger prefixes enforce lock ordering before seeding, and downgrade drops
    every installed trigger, function, index, and table."""
    _, raw, normalized = _capture_upgrade()
    assert raw.count("FOR EACH STATEMENT") == 7
    assert raw.count("REFERENCING") == 7
    taxonomy_triggers = (
        "a_custom_benchmark_member_statement_taxonomy_insert",
        "a_custom_benchmark_member_statement_taxonomy_update",
        "a_custom_benchmark_member_statement_taxonomy_delete",
    )
    for name in taxonomy_triggers:
        assert name < "benchmark_facets_"
        assert name < "canonical_member_"
        assert len(name) <= 63
    late_triggers = (
        "z_custom_benchmark_member_statement_task",
        "z_custom_benchmark_member_statement_membership_insert",
        "z_custom_benchmark_member_statement_membership_update",
        "z_custom_benchmark_member_statement_membership_delete",
    )
    for name in late_triggers:
        assert name > "custom_benchmark_task_counts_"
        assert name > "task_keys_"
        assert len(name) <= 63
    for trigger_spec in (
        "CREATE TRIGGER z_custom_benchmark_member_statement_task "
        "AFTER UPDATE ON tasks REFERENCING OLD TABLE AS old_rows "
        "NEW TABLE AS new_rows FOR EACH STATEMENT "
        "EXECUTE FUNCTION refresh_custom_benchmark_members_task_update();",
        "CREATE TRIGGER a_custom_benchmark_member_statement_taxonomy_insert "
        "AFTER INSERT ON task_taxonomy_assignments REFERENCING NEW TABLE AS new_rows "
        "FOR EACH STATEMENT "
        "EXECUTE FUNCTION refresh_custom_benchmark_members_taxonomy_new();",
        "CREATE TRIGGER a_custom_benchmark_member_statement_taxonomy_update "
        "AFTER UPDATE ON task_taxonomy_assignments REFERENCING OLD TABLE AS old_rows "
        "NEW TABLE AS new_rows FOR EACH STATEMENT "
        "EXECUTE FUNCTION refresh_custom_benchmark_members_taxonomy_changed();",
        "CREATE TRIGGER a_custom_benchmark_member_statement_taxonomy_delete "
        "AFTER DELETE ON task_taxonomy_assignments REFERENCING OLD TABLE AS old_rows "
        "FOR EACH STATEMENT "
        "EXECUTE FUNCTION refresh_custom_benchmark_members_taxonomy_old();",
        "CREATE TRIGGER z_custom_benchmark_member_statement_membership_insert "
        "AFTER INSERT ON custom_benchmark_tasks REFERENCING NEW TABLE AS new_rows "
        "FOR EACH STATEMENT "
        "EXECUTE FUNCTION refresh_custom_benchmark_members_new();",
        "CREATE TRIGGER z_custom_benchmark_member_statement_membership_update "
        "AFTER UPDATE ON custom_benchmark_tasks REFERENCING OLD TABLE AS old_rows "
        "NEW TABLE AS new_rows FOR EACH STATEMENT "
        "EXECUTE FUNCTION refresh_custom_benchmark_members_membership_changed();",
        "CREATE TRIGGER z_custom_benchmark_member_statement_membership_delete "
        "AFTER DELETE ON custom_benchmark_tasks REFERENCING OLD TABLE AS old_rows "
        "FOR EACH STATEMENT "
        "EXECUTE FUNCTION refresh_custom_benchmark_members_membership_delete();",
    ):
        assert trigger_spec in normalized
    # Seed runs after triggers are live so concurrent commits are never overwritten.
    assert raw.index("CREATE TRIGGER z_custom_benchmark_member_statement_task") < (
        raw.index("ON CONFLICT (benchmark_id, ordinal) DO NOTHING")
    )

    module = _load_migration()
    down = MagicMock()
    with patch.object(module, "op", down):
        module.downgrade()
    downgraded = "\n".join(call.args[0] for call in down.execute.call_args_list)
    for trigger in (*taxonomy_triggers, *late_triggers):
        assert f"DROP TRIGGER IF EXISTS {trigger}" in downgraded
    assert (
        "DROP FUNCTION IF EXISTS "
        "refresh_custom_benchmark_member_tasks(uuid[], boolean, boolean)" in downgraded
    )
    for fn in (
        "refresh_custom_benchmark_members_task_update()",
        "refresh_custom_benchmark_members_membership_delete()",
        "refresh_custom_benchmark_members_membership_changed()",
        "refresh_custom_benchmark_members_taxonomy_changed()",
        "refresh_custom_benchmark_members_taxonomy_old()",
        "refresh_custom_benchmark_members_taxonomy_new()",
        "refresh_custom_benchmark_members_new()",
    ):
        assert f"DROP FUNCTION IF EXISTS {fn}" in downgraded
    assert any(
        call.args[0] == "ix_custom_benchmark_task_members_task"
        for call in down.drop_index.call_args_list
    )
    assert any(
        call.args[0] == "custom_benchmark_task_members"
        for call in down.drop_table.call_args_list
    )


def test_zero_publication_publishes_member_projection_without_raw_memberships() -> None:
    """Zero publishes the 22 projected columns with the signed-in counts and readiness,
    and keeps raw custom_benchmark_tasks and the signed-out counts unpublished."""
    published = json.loads(ZERO_PUBLICATION.read_text(encoding="utf-8"))
    by_name = {entry["table"]: entry["columns"] for entry in published["tables"]}
    assert "custom_benchmark_tasks" not in by_name
    assert sorted(by_name["custom_benchmark_task_members"]) == sorted(
        EXPECTED_COLUMNS + PUBLISHED_FACTS
    )
    assert by_name["task_run_keys"] == ["key", "task_id"]
