"""Registry, DDL, migration parity, and FK-free model checks for `campaign_viewers`."""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock

import sqlalchemy as sa

from ge_api.db.tables import CampaignViewer, CampaignViewerMarker, CampaignViewerPending
from ge_api.services.campaign_viewers import (
    VIEWER_LOCK_CLASS,
    VIEWER_PASS_STAGE,
    VIEWER_SOURCES,
    campaign_viewers_downgrade_sql,
    campaign_viewers_sql,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
MIGRATION = (
    REPO_ROOT
    / "services/api/migrations/versions/20261216_campaign_viewers_commit_projection.py"
)
PUBLICATION = REPO_ROOT / "services/zero/publication.json"


def _load_migration() -> Any:
    """Import the campaign-viewers commit-projection migration module directly."""
    spec = importlib.util.spec_from_file_location(MIGRATION.stem, MIGRATION)
    assert spec is not None and spec.loader is not None
    module: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_viewer_sources_registry_covers_all_participant_and_delete_sources() -> None:
    """`VIEWER_SOURCES` declares every participant arm and pre-repair delete prune."""
    assert VIEWER_LOCK_CLASS == 1528
    assert VIEWER_PASS_STAGE == 4

    by_table = {source.table: source for source in VIEWER_SOURCES}
    assert set(by_table) == {"campaigns", "run_groups", "campaign_tasks", "users"}

    campaigns_src = by_table["campaigns"]
    assert campaigns_src.events == ("INSERT", "UPDATE", "DELETE")
    assert campaigns_src.campaign_column == "campaign_id"
    assert campaigns_src.user_column == "started_by"
    assert campaigns_src.key_columns == ("campaign_id", "started_by")
    assert campaigns_src.where_clause is None
    assert campaigns_src.prune_stored_by == "campaign_id"

    groups_src = by_table["run_groups"]
    assert groups_src.events == ("INSERT", "UPDATE", "DELETE")
    assert groups_src.campaign_column == "campaign_id"
    assert groups_src.user_column == "submitted_by"
    assert groups_src.key_columns == ("group_id", "campaign_id", "submitted_by")
    assert groups_src.where_clause == "campaign_id IS NOT NULL"
    assert groups_src.prune_stored_by is None

    tasks_src = by_table["campaign_tasks"]
    assert tasks_src.events == ("INSERT", "UPDATE", "DELETE")
    assert tasks_src.campaign_column == "campaign_id"
    assert tasks_src.user_column == "contributor_user_id"
    assert tasks_src.key_columns == ("campaign_id", "task_id", "contributor_user_id")
    assert tasks_src.where_clause == "contributor_user_id IS NOT NULL"
    assert tasks_src.prune_stored_by is None

    users_src = by_table["users"]
    assert users_src.events == ("DELETE",)
    assert users_src.campaign_column is None
    assert users_src.user_column == "user_id"
    assert users_src.key_columns == ()
    assert users_src.where_clause is None
    assert users_src.prune_stored_by == "user_id"


def test_rendered_sql_uses_transition_tables_except_jit_off_and_pass4() -> None:
    """Rendered DDL installs transition-table EXCEPT triggers, jit=off, rolling bridge,
    and ADR-0054 pass-4 settlement with sorted 1528 advisory locks."""
    statements = campaign_viewers_sql()
    joined = "\n".join(statements)

    created_fns = re.findall(
        r"CREATE\s+(?:OR\s+REPLACE\s+)?FUNCTION\s+([a-z0-9_]+)\(\)",
        joined,
    )
    jit_off_fns = re.findall(
        r"ALTER\s+FUNCTION\s+([a-z0-9_]+)\(\)\s+SET\s+jit\s*=\s*off",
        joined,
    )
    assert created_fns, "expected trigger functions in campaign_viewers_sql()"
    assert set(created_fns) == set(jit_off_fns)

    # Every source table gets statement-level triggers with transition tables.
    for source in VIEWER_SOURCES:
        for event in source.events:
            trigger_name = f"{source.trigger_prefix}_{event.lower()}"
            matching = [s for s in statements if f"CREATE TRIGGER {trigger_name} " in s]
            assert len(matching) == 1, f"missing trigger {trigger_name}"
            trg = matching[0]
            assert f"AFTER {event} ON {source.table}" in trg
            assert "FOR EACH STATEMENT" in trg
            if event == "INSERT":
                assert "NEW TABLE AS cv_new_rows" in trg
            elif event == "DELETE":
                assert "OLD TABLE AS cv_old_rows" in trg
            else:
                assert "OLD TABLE AS cv_old_rows" in trg
                assert "NEW TABLE AS cv_new_rows" in trg

        fn_stmt = next(
            s for s in statements if f"FUNCTION {source.function_name}()" in s
        )
        if "UPDATE" in source.events:
            assert "EXCEPT" in fn_stmt
            assert "UNION ALL" in fn_stmt
        if source.prune_stored_by is not None:
            assert "FROM campaign_viewers cv" in fn_stmt
            assert (
                f"o.{source.prune_stored_by} = cv.{source.prune_stored_by}" in fn_stmt
            )

    # Rolling-version bridge intercepts top-level inserts before ON CONFLICT locks.
    bridge_trg = next(
        s for s in statements if "CREATE TRIGGER cv_campaign_viewers_legacy_bridge" in s
    )
    assert "BEFORE INSERT ON campaign_viewers" in bridge_trg
    assert "FOR EACH ROW" in bridge_trg
    assert "WHEN (pg_trigger_depth() = 0)" in bridge_trg

    bridge_fn = next(
        s for s in statements if "FUNCTION campaign_viewer_bridge_insert()" in s
    )
    assert "INSERT INTO campaign_viewer_pending" in bridge_fn
    assert "INSERT INTO campaign_viewer_markers" in bridge_fn
    assert "RETURN NULL;" in bridge_fn

    # Terminal pass-4 constraint trigger and settlement function.
    settle_trg = next(
        s
        for s in statements
        if "CREATE CONSTRAINT TRIGGER campaign_viewer_marker_step" in s
    )
    assert "AFTER INSERT ON campaign_viewer_markers" in settle_trg
    assert "DEFERRABLE INITIALLY DEFERRED" in settle_trg
    assert "EXECUTE FUNCTION settle_campaign_viewers()" in settle_trg

    settle_fn = next(s for s in statements if "FUNCTION settle_campaign_viewers()" in s)
    assert "IF NEW.stage < 4 THEN" in settle_fn
    assert "DELETE FROM campaign_viewer_pending" in settle_fn
    assert "pg_advisory_xact_lock(1528, ordered.lock_key)" in settle_fn
    assert "SELECT DISTINCT hashtext(" in settle_fn
    assert "p.campaign_id::text || ':' || p.user_id" in settle_fn
    assert "ORDER BY lock_key\n        OFFSET 0" in settle_fn
    assert "sha256(convert_to(" in settle_fn
    assert "c.campaign_id::text || ':' || t.user_id, 'UTF8'" in settle_fn
    assert "jsonb_agg(g.group_id::text ORDER BY g.group_id)" in settle_fn
    assert "IS DISTINCT FROM" in settle_fn
    assert "DELETE FROM campaign_viewers cv" in settle_fn
    # Advisory locks must precede the fresh READ COMMITTED recompute statement.
    assert settle_fn.index(
        "pg_advisory_xact_lock(1528, ordered.lock_key)"
    ) < settle_fn.index("WITH targets(campaign_id, user_id) AS")


def test_migration_matches_campaign_viewers_registry_sql_and_exact_downgrade() -> None:
    """Migration upgrade/downgrade executes the registry SQL byte-for-byte, drops and
    restores both viewer FKs, and creates/drops private tables cleanly."""
    migration = _load_migration()
    guard = test_migration_matches_campaign_viewers_registry_sql_and_exact_downgrade
    assert f"`{guard.__name__}`" in MIGRATION.read_text()

    migration.op = MagicMock()
    migration.op.f.side_effect = lambda name: name
    migration.upgrade()

    created_tables = [c.args[0] for c in migration.op.create_table.call_args_list]
    assert created_tables == ["campaign_viewer_pending", "campaign_viewer_markers"]
    dropped_fks = [
        (c.args[0], c.args[1], c.kwargs.get("type_"))
        for c in migration.op.drop_constraint.call_args_list
    ]
    assert dropped_fks == [
        ("fk_campaign_viewers_campaign_id", "campaign_viewers", "foreignkey"),
        ("fk_campaign_viewers_user_id", "campaign_viewers", "foreignkey"),
    ]
    ran_up = [c.args[0] for c in migration.op.execute.call_args_list]
    assert ran_up == list(campaign_viewers_sql())

    migration.op = MagicMock()
    migration.op.f.side_effect = lambda name: name
    migration.downgrade()

    ran_down = [c.args[0] for c in migration.op.execute.call_args_list]
    assert ran_down == list(campaign_viewers_downgrade_sql())
    restored_fks = [
        (
            c.args[0],
            c.args[1],
            c.args[2],
            c.args[3],
            c.args[4],
            c.kwargs.get("ondelete"),
        )
        for c in migration.op.create_foreign_key.call_args_list
    ]
    assert restored_fks == [
        (
            "fk_campaign_viewers_campaign_id",
            "campaign_viewers",
            "campaigns",
            ["campaign_id"],
            ["campaign_id"],
            "CASCADE",
        ),
        (
            "fk_campaign_viewers_user_id",
            "campaign_viewers",
            "users",
            ["user_id"],
            ["user_id"],
            "CASCADE",
        ),
    ]
    dropped_tables = [c.args[0] for c in migration.op.drop_table.call_args_list]
    assert dropped_tables == ["campaign_viewer_markers", "campaign_viewer_pending"]


def test_campaign_viewer_orm_models_are_fk_free_and_private_tables_unpublished() -> (
    None
):
    """`CampaignViewer`, `CampaignViewerPending`, and `CampaignViewerMarker` hold no
    FKs; Zero still publishes only `campaign_viewers`'s five columns."""
    viewers_table = cast(sa.Table, CampaignViewer.__table__)
    pending_table = cast(sa.Table, CampaignViewerPending.__table__)
    markers_table = cast(sa.Table, CampaignViewerMarker.__table__)

    assert not viewers_table.foreign_keys
    assert [c.name for c in viewers_table.primary_key.columns] == [
        "campaign_id",
        "user_id",
    ]
    assert {idx.name for idx in viewers_table.indexes} == {"ix_campaign_viewers_user"}

    assert not pending_table.foreign_keys
    assert [c.name for c in pending_table.primary_key.columns] == [
        "txid",
        "campaign_id",
        "user_id",
    ]
    assert str(pending_table.c.txid.type) == "xid8"

    assert not markers_table.foreign_keys
    assert [c.name for c in markers_table.primary_key.columns] == [
        "txid",
        "stage",
    ]
    assert str(markers_table.c.txid.type) == "xid8"

    published_tables = {
        entry["table"] for entry in json.loads(PUBLICATION.read_text())["tables"]
    }
    assert "campaign_viewers" in published_tables
    assert "campaign_viewer_pending" not in published_tables
    assert "campaign_viewer_markers" not in published_tables
