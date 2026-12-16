"""Maintain sparse `campaign_viewers` at commit in ADR-0054 pass 4 (STA-1024-A,
ADR-0059). Revision ID: 1024a7c3e9b1.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy.types import UserDefinedType

revision: str = "1024a7c3e9b1"
down_revision: str | Sequence[str] | None = "2af575335cb5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


class _Xid8(UserDefinedType[int]):
    """PostgreSQL 64-bit transaction id (`xid8`), matching `pg_current_xact_id()`."""

    cache_ok = True

    def get_col_spec(self, **kw: Any) -> str:
        """Render the native PostgreSQL `xid8` type name."""
        del kw
        return "xid8"


# Frozen copy of `campaign_viewers_sql()` / `campaign_viewers_downgrade_sql()`, held by
# `test_migration_matches_campaign_viewers_registry_sql_and_exact_downgrade`.
_UPGRADE_DDL: tuple[str, ...] = (
    "CREATE OR REPLACE FUNCTION settle_campaign_viewers() RETURNS trigger\n"
    "LANGUAGE plpgsql AS $$\n"
    "DECLARE\n"
    "    v_campaigns uuid[];\n"
    "    v_users text[];\n"
    "BEGIN\n"
    "    DELETE FROM campaign_viewer_markers\n"
    "    WHERE txid = NEW.txid AND stage = NEW.stage;\n"
    "    IF NOT FOUND THEN\n"
    "        RETURN NULL;\n"
    "    END IF;\n"
    "    IF NEW.stage < 4 THEN\n"
    "        INSERT INTO campaign_viewer_markers (txid, stage)\n"
    "        VALUES (NEW.txid, NEW.stage + 1)\n"
    "        ON CONFLICT DO NOTHING;\n"
    "        RETURN NULL;\n"
    "    END IF;\n"
    "    WITH drained AS (\n"
    "        DELETE FROM campaign_viewer_pending\n"
    "        WHERE txid = NEW.txid\n"
    "        RETURNING campaign_id, user_id\n"
    "    )\n"
    "    SELECT array_agg(campaign_id ORDER BY campaign_id, user_id),\n"
    "           array_agg(user_id ORDER BY campaign_id, user_id)\n"
    "    INTO v_campaigns, v_users\n"
    "    FROM drained;\n"
    "    IF v_campaigns IS NULL THEN\n"
    "        RETURN NULL;\n"
    "    END IF;\n"
    "    PERFORM pg_advisory_xact_lock(1528, ordered.lock_key)\n"
    "    FROM (\n"
    "        SELECT DISTINCT hashtext(\n"
    "            p.campaign_id::text || ':' || p.user_id\n"
    "        ) AS lock_key\n"
    "        FROM unnest(v_campaigns, v_users) AS p(campaign_id, user_id)\n"
    "        ORDER BY lock_key\n"
    "        OFFSET 0\n"
    "    ) ordered;\n"
    "    WITH targets(campaign_id, user_id) AS (\n"
    "        SELECT DISTINCT p.campaign_id, p.user_id\n"
    "        FROM unnest(v_campaigns, v_users) AS p(campaign_id, user_id)\n"
    "    ),\n"
    "    desired AS (\n"
    "        SELECT\n"
    "            c.campaign_id,\n"
    "            t.user_id,\n"
    "            left(\n"
    "                encode(\n"
    "                    sha256(convert_to(\n"
    "                        c.campaign_id::text || ':' || t.user_id, "
    "'UTF8'\n"
    "                    )),\n"
    "                    'hex'\n"
    "                ),\n"
    "                16\n"
    "            ) AS contributor_ref,\n"
    "            COALESCE((\n"
    "                SELECT jsonb_agg(g.group_id::text ORDER BY "
    "g.group_id)\n"
    "                FROM run_groups g\n"
    "                WHERE g.campaign_id = c.campaign_id\n"
    "                  AND g.submitted_by = t.user_id\n"
    "            ), '[]'::jsonb) AS group_ids,\n"
    "            (t.user_id = c.started_by) AS is_starter\n"
    "        FROM targets t\n"
    "        JOIN campaigns c ON c.campaign_id = t.campaign_id\n"
    "        WHERE t.user_id = c.started_by\n"
    "           OR EXISTS (\n"
    "               SELECT 1 FROM run_groups g\n"
    "               WHERE g.campaign_id = c.campaign_id\n"
    "                 AND g.submitted_by = t.user_id\n"
    "           )\n"
    "           OR EXISTS (\n"
    "               SELECT 1 FROM campaign_tasks ct\n"
    "               WHERE ct.campaign_id = c.campaign_id\n"
    "                 AND ct.contributor_user_id = t.user_id\n"
    "           )\n"
    "    ),\n"
    "    upserted AS (\n"
    "        INSERT INTO campaign_viewers (\n"
    "            campaign_id, user_id, contributor_ref, group_ids, "
    "is_starter\n"
    "        )\n"
    "        SELECT campaign_id, user_id, contributor_ref, group_ids, "
    "is_starter\n"
    "        FROM desired\n"
    "        ORDER BY campaign_id, user_id\n"
    "        ON CONFLICT (campaign_id, user_id) DO UPDATE\n"
    "        SET contributor_ref = EXCLUDED.contributor_ref,\n"
    "            group_ids = EXCLUDED.group_ids,\n"
    "            is_starter = EXCLUDED.is_starter\n"
    "        WHERE (\n"
    "            campaign_viewers.contributor_ref,\n"
    "            campaign_viewers.group_ids,\n"
    "            campaign_viewers.is_starter\n"
    "        ) IS DISTINCT FROM (\n"
    "            EXCLUDED.contributor_ref,\n"
    "            EXCLUDED.group_ids,\n"
    "            EXCLUDED.is_starter\n"
    "        )\n"
    "    )\n"
    "    DELETE FROM campaign_viewers cv\n"
    "    USING targets t\n"
    "    WHERE cv.campaign_id = t.campaign_id\n"
    "      AND cv.user_id = t.user_id\n"
    "      AND NOT EXISTS (\n"
    "          SELECT 1 FROM desired d\n"
    "          WHERE d.campaign_id = t.campaign_id\n"
    "            AND d.user_id = t.user_id\n"
    "      );\n"
    "    RETURN NULL;\n"
    "END;\n"
    "$$",
    "ALTER FUNCTION settle_campaign_viewers() SET jit = off",
    "CREATE CONSTRAINT TRIGGER campaign_viewer_marker_step\n"
    "    AFTER INSERT ON campaign_viewer_markers\n"
    "    DEFERRABLE INITIALLY DEFERRED\n"
    "    FOR EACH ROW EXECUTE FUNCTION settle_campaign_viewers()",
    "CREATE OR REPLACE FUNCTION campaign_viewer_bridge_insert() RETURNS "
    "trigger\n"
    "LANGUAGE plpgsql AS $$\n"
    "BEGIN\n"
    "    INSERT INTO campaign_viewer_pending (txid, campaign_id, user_id)\n"
    "    VALUES (pg_current_xact_id(), NEW.campaign_id, NEW.user_id)\n"
    "    ON CONFLICT DO NOTHING;\n"
    "    INSERT INTO campaign_viewer_markers (txid, stage)\n"
    "    VALUES (pg_current_xact_id(), 1)\n"
    "    ON CONFLICT DO NOTHING;\n"
    "    RETURN NULL;\n"
    "END;\n"
    "$$",
    "ALTER FUNCTION campaign_viewer_bridge_insert() SET jit = off",
    "CREATE TRIGGER cv_campaign_viewers_legacy_bridge\n"
    "    BEFORE INSERT ON campaign_viewers\n"
    "    FOR EACH ROW\n"
    "    WHEN (pg_trigger_depth() = 0)\n"
    "    EXECUTE FUNCTION campaign_viewer_bridge_insert()",
    "CREATE OR REPLACE FUNCTION campaign_viewer_capture_campaigns() RETURNS "
    "trigger\n"
    "LANGUAGE plpgsql AS $$\n"
    "BEGIN\n"
    "    IF TG_OP = 'INSERT' THEN\n"
    "        IF NOT EXISTS (SELECT 1 FROM cv_new_rows) THEN\n"
    "            RETURN NULL;\n"
    "        END IF;\n"
    "        WITH pairs(campaign_id, user_id) AS (SELECT DISTINCT "
    "campaign_id, started_by FROM cv_new_rows), queued AS (INSERT INTO "
    "campaign_viewer_pending (txid, campaign_id, user_id) SELECT "
    "pg_current_xact_id(), campaign_id, user_id FROM pairs ON CONFLICT DO "
    "NOTHING RETURNING campaign_id) INSERT INTO campaign_viewer_markers "
    "(txid, stage) SELECT pg_current_xact_id(), 1 WHERE EXISTS (SELECT 1 "
    "FROM queued) ON CONFLICT DO NOTHING;\n"
    "    ELSIF TG_OP = 'DELETE' THEN\n"
    "        IF NOT EXISTS (SELECT 1 FROM cv_old_rows) THEN\n"
    "            RETURN NULL;\n"
    "        END IF;\n"
    "        WITH pairs(campaign_id, user_id) AS (SELECT campaign_id, "
    "started_by FROM cv_old_rows UNION SELECT cv.campaign_id, cv.user_id "
    "FROM campaign_viewers cv JOIN cv_old_rows o ON o.campaign_id = "
    "cv.campaign_id), queued AS (INSERT INTO campaign_viewer_pending (txid, "
    "campaign_id, user_id) SELECT pg_current_xact_id(), campaign_id, "
    "user_id FROM pairs ON CONFLICT DO NOTHING RETURNING campaign_id) "
    "INSERT INTO campaign_viewer_markers (txid, stage) SELECT "
    "pg_current_xact_id(), 1 WHERE EXISTS (SELECT 1 FROM queued) ON "
    "CONFLICT DO NOTHING;\n"
    "    ELSE\n"
    "        IF NOT EXISTS (SELECT 1 FROM cv_new_rows) THEN\n"
    "            RETURN NULL;\n"
    "        END IF;\n"
    "        WITH changed AS ((SELECT campaign_id, started_by FROM "
    "cv_old_rows EXCEPT SELECT campaign_id, started_by FROM cv_new_rows) "
    "UNION ALL (SELECT campaign_id, started_by FROM cv_new_rows EXCEPT "
    "SELECT campaign_id, started_by FROM cv_old_rows)), pairs(campaign_id, "
    "user_id) AS (SELECT DISTINCT campaign_id, started_by FROM changed), "
    "queued AS (INSERT INTO campaign_viewer_pending (txid, campaign_id, "
    "user_id) SELECT pg_current_xact_id(), campaign_id, user_id FROM pairs "
    "ON CONFLICT DO NOTHING RETURNING campaign_id) INSERT INTO "
    "campaign_viewer_markers (txid, stage) SELECT pg_current_xact_id(), 1 "
    "WHERE EXISTS (SELECT 1 FROM queued) ON CONFLICT DO NOTHING;\n"
    "    END IF;\n"
    "    RETURN NULL;\n"
    "END;\n"
    "$$",
    "ALTER FUNCTION campaign_viewer_capture_campaigns() SET jit = off",
    "CREATE TRIGGER cv_campaigns_insert AFTER INSERT ON campaigns\n"
    "    REFERENCING NEW TABLE AS cv_new_rows\n"
    "    FOR EACH STATEMENT EXECUTE FUNCTION "
    "campaign_viewer_capture_campaigns()",
    "CREATE TRIGGER cv_campaigns_update AFTER UPDATE ON campaigns\n"
    "    REFERENCING OLD TABLE AS cv_old_rows NEW TABLE AS cv_new_rows\n"
    "    FOR EACH STATEMENT EXECUTE FUNCTION "
    "campaign_viewer_capture_campaigns()",
    "CREATE TRIGGER cv_campaigns_delete AFTER DELETE ON campaigns\n"
    "    REFERENCING OLD TABLE AS cv_old_rows\n"
    "    FOR EACH STATEMENT EXECUTE FUNCTION "
    "campaign_viewer_capture_campaigns()",
    "CREATE OR REPLACE FUNCTION campaign_viewer_capture_run_groups() "
    "RETURNS trigger\n"
    "LANGUAGE plpgsql AS $$\n"
    "BEGIN\n"
    "    IF TG_OP = 'INSERT' THEN\n"
    "        IF NOT EXISTS (SELECT 1 FROM cv_new_rows) THEN\n"
    "            RETURN NULL;\n"
    "        END IF;\n"
    "        WITH pairs(campaign_id, user_id) AS (SELECT DISTINCT "
    "campaign_id, submitted_by FROM cv_new_rows WHERE campaign_id IS NOT "
    "NULL), queued AS (INSERT INTO campaign_viewer_pending (txid, "
    "campaign_id, user_id) SELECT pg_current_xact_id(), campaign_id, "
    "user_id FROM pairs ON CONFLICT DO NOTHING RETURNING campaign_id) "
    "INSERT INTO campaign_viewer_markers (txid, stage) SELECT "
    "pg_current_xact_id(), 1 WHERE EXISTS (SELECT 1 FROM queued) ON "
    "CONFLICT DO NOTHING;\n"
    "    ELSIF TG_OP = 'DELETE' THEN\n"
    "        IF NOT EXISTS (SELECT 1 FROM cv_old_rows) THEN\n"
    "            RETURN NULL;\n"
    "        END IF;\n"
    "        WITH pairs(campaign_id, user_id) AS (SELECT DISTINCT "
    "campaign_id, submitted_by FROM cv_old_rows WHERE campaign_id IS NOT "
    "NULL), queued AS (INSERT INTO campaign_viewer_pending (txid, "
    "campaign_id, user_id) SELECT pg_current_xact_id(), campaign_id, "
    "user_id FROM pairs ON CONFLICT DO NOTHING RETURNING campaign_id) "
    "INSERT INTO campaign_viewer_markers (txid, stage) SELECT "
    "pg_current_xact_id(), 1 WHERE EXISTS (SELECT 1 FROM queued) ON "
    "CONFLICT DO NOTHING;\n"
    "    ELSE\n"
    "        IF NOT EXISTS (SELECT 1 FROM cv_new_rows) THEN\n"
    "            RETURN NULL;\n"
    "        END IF;\n"
    "        WITH changed AS ((SELECT group_id, campaign_id, submitted_by "
    "FROM cv_old_rows WHERE campaign_id IS NOT NULL EXCEPT SELECT group_id, "
    "campaign_id, submitted_by FROM cv_new_rows WHERE campaign_id IS NOT "
    "NULL) UNION ALL (SELECT group_id, campaign_id, submitted_by FROM "
    "cv_new_rows WHERE campaign_id IS NOT NULL EXCEPT SELECT group_id, "
    "campaign_id, submitted_by FROM cv_old_rows WHERE campaign_id IS NOT "
    "NULL)), pairs(campaign_id, user_id) AS (SELECT DISTINCT campaign_id, "
    "submitted_by FROM changed), queued AS (INSERT INTO "
    "campaign_viewer_pending (txid, campaign_id, user_id) SELECT "
    "pg_current_xact_id(), campaign_id, user_id FROM pairs ON CONFLICT DO "
    "NOTHING RETURNING campaign_id) INSERT INTO campaign_viewer_markers "
    "(txid, stage) SELECT pg_current_xact_id(), 1 WHERE EXISTS (SELECT 1 "
    "FROM queued) ON CONFLICT DO NOTHING;\n"
    "    END IF;\n"
    "    RETURN NULL;\n"
    "END;\n"
    "$$",
    "ALTER FUNCTION campaign_viewer_capture_run_groups() SET jit = off",
    "CREATE TRIGGER cv_run_groups_insert AFTER INSERT ON run_groups\n"
    "    REFERENCING NEW TABLE AS cv_new_rows\n"
    "    FOR EACH STATEMENT EXECUTE FUNCTION "
    "campaign_viewer_capture_run_groups()",
    "CREATE TRIGGER cv_run_groups_update AFTER UPDATE ON run_groups\n"
    "    REFERENCING OLD TABLE AS cv_old_rows NEW TABLE AS cv_new_rows\n"
    "    FOR EACH STATEMENT EXECUTE FUNCTION "
    "campaign_viewer_capture_run_groups()",
    "CREATE TRIGGER cv_run_groups_delete AFTER DELETE ON run_groups\n"
    "    REFERENCING OLD TABLE AS cv_old_rows\n"
    "    FOR EACH STATEMENT EXECUTE FUNCTION "
    "campaign_viewer_capture_run_groups()",
    "CREATE OR REPLACE FUNCTION campaign_viewer_capture_campaign_tasks() "
    "RETURNS trigger\n"
    "LANGUAGE plpgsql AS $$\n"
    "BEGIN\n"
    "    IF TG_OP = 'INSERT' THEN\n"
    "        IF NOT EXISTS (SELECT 1 FROM cv_new_rows) THEN\n"
    "            RETURN NULL;\n"
    "        END IF;\n"
    "        WITH pairs(campaign_id, user_id) AS (SELECT DISTINCT "
    "campaign_id, contributor_user_id FROM cv_new_rows WHERE "
    "contributor_user_id IS NOT NULL), queued AS (INSERT INTO "
    "campaign_viewer_pending (txid, campaign_id, user_id) SELECT "
    "pg_current_xact_id(), campaign_id, user_id FROM pairs ON CONFLICT DO "
    "NOTHING RETURNING campaign_id) INSERT INTO campaign_viewer_markers "
    "(txid, stage) SELECT pg_current_xact_id(), 1 WHERE EXISTS (SELECT 1 "
    "FROM queued) ON CONFLICT DO NOTHING;\n"
    "    ELSIF TG_OP = 'DELETE' THEN\n"
    "        IF NOT EXISTS (SELECT 1 FROM cv_old_rows) THEN\n"
    "            RETURN NULL;\n"
    "        END IF;\n"
    "        WITH pairs(campaign_id, user_id) AS (SELECT DISTINCT "
    "campaign_id, contributor_user_id FROM cv_old_rows WHERE "
    "contributor_user_id IS NOT NULL), queued AS (INSERT INTO "
    "campaign_viewer_pending (txid, campaign_id, user_id) SELECT "
    "pg_current_xact_id(), campaign_id, user_id FROM pairs ON CONFLICT DO "
    "NOTHING RETURNING campaign_id) INSERT INTO campaign_viewer_markers "
    "(txid, stage) SELECT pg_current_xact_id(), 1 WHERE EXISTS (SELECT 1 "
    "FROM queued) ON CONFLICT DO NOTHING;\n"
    "    ELSE\n"
    "        IF NOT EXISTS (SELECT 1 FROM cv_new_rows) THEN\n"
    "            RETURN NULL;\n"
    "        END IF;\n"
    "        WITH changed AS ((SELECT campaign_id, task_id, "
    "contributor_user_id FROM cv_old_rows WHERE contributor_user_id IS NOT "
    "NULL EXCEPT SELECT campaign_id, task_id, contributor_user_id FROM "
    "cv_new_rows WHERE contributor_user_id IS NOT NULL) UNION ALL (SELECT "
    "campaign_id, task_id, contributor_user_id FROM cv_new_rows WHERE "
    "contributor_user_id IS NOT NULL EXCEPT SELECT campaign_id, task_id, "
    "contributor_user_id FROM cv_old_rows WHERE contributor_user_id IS NOT "
    "NULL)), pairs(campaign_id, user_id) AS (SELECT DISTINCT campaign_id, "
    "contributor_user_id FROM changed), queued AS (INSERT INTO "
    "campaign_viewer_pending (txid, campaign_id, user_id) SELECT "
    "pg_current_xact_id(), campaign_id, user_id FROM pairs ON CONFLICT DO "
    "NOTHING RETURNING campaign_id) INSERT INTO campaign_viewer_markers "
    "(txid, stage) SELECT pg_current_xact_id(), 1 WHERE EXISTS (SELECT 1 "
    "FROM queued) ON CONFLICT DO NOTHING;\n"
    "    END IF;\n"
    "    RETURN NULL;\n"
    "END;\n"
    "$$",
    "ALTER FUNCTION campaign_viewer_capture_campaign_tasks() SET jit = off",
    "CREATE TRIGGER cv_campaign_tasks_insert AFTER INSERT ON "
    "campaign_tasks\n"
    "    REFERENCING NEW TABLE AS cv_new_rows\n"
    "    FOR EACH STATEMENT EXECUTE FUNCTION "
    "campaign_viewer_capture_campaign_tasks()",
    "CREATE TRIGGER cv_campaign_tasks_update AFTER UPDATE ON "
    "campaign_tasks\n"
    "    REFERENCING OLD TABLE AS cv_old_rows NEW TABLE AS cv_new_rows\n"
    "    FOR EACH STATEMENT EXECUTE FUNCTION "
    "campaign_viewer_capture_campaign_tasks()",
    "CREATE TRIGGER cv_campaign_tasks_delete AFTER DELETE ON "
    "campaign_tasks\n"
    "    REFERENCING OLD TABLE AS cv_old_rows\n"
    "    FOR EACH STATEMENT EXECUTE FUNCTION "
    "campaign_viewer_capture_campaign_tasks()",
    "CREATE OR REPLACE FUNCTION campaign_viewer_capture_users() RETURNS "
    "trigger\n"
    "LANGUAGE plpgsql AS $$\n"
    "BEGIN\n"
    "    IF TG_OP = 'DELETE' THEN\n"
    "        IF NOT EXISTS (SELECT 1 FROM cv_old_rows) THEN\n"
    "            RETURN NULL;\n"
    "        END IF;\n"
    "        WITH pairs(campaign_id, user_id) AS (SELECT DISTINCT "
    "cv.campaign_id, cv.user_id FROM campaign_viewers cv JOIN cv_old_rows o "
    "ON o.user_id = cv.user_id), queued AS (INSERT INTO "
    "campaign_viewer_pending (txid, campaign_id, user_id) SELECT "
    "pg_current_xact_id(), campaign_id, user_id FROM pairs ON CONFLICT DO "
    "NOTHING RETURNING campaign_id) INSERT INTO campaign_viewer_markers "
    "(txid, stage) SELECT pg_current_xact_id(), 1 WHERE EXISTS (SELECT 1 "
    "FROM queued) ON CONFLICT DO NOTHING;\n"
    "    END IF;\n"
    "    RETURN NULL;\n"
    "END;\n"
    "$$",
    "ALTER FUNCTION campaign_viewer_capture_users() SET jit = off",
    "CREATE TRIGGER cv_users_delete AFTER DELETE ON users\n"
    "    REFERENCING OLD TABLE AS cv_old_rows\n"
    "    FOR EACH STATEMENT EXECUTE FUNCTION "
    "campaign_viewer_capture_users()",
)

_DOWNGRADE_DDL: tuple[str, ...] = (
    "DROP TRIGGER IF EXISTS cv_users_delete ON users",
    "DROP FUNCTION IF EXISTS campaign_viewer_capture_users()",
    "DROP TRIGGER IF EXISTS cv_campaign_tasks_delete ON campaign_tasks",
    "DROP TRIGGER IF EXISTS cv_campaign_tasks_update ON campaign_tasks",
    "DROP TRIGGER IF EXISTS cv_campaign_tasks_insert ON campaign_tasks",
    "DROP FUNCTION IF EXISTS campaign_viewer_capture_campaign_tasks()",
    "DROP TRIGGER IF EXISTS cv_run_groups_delete ON run_groups",
    "DROP TRIGGER IF EXISTS cv_run_groups_update ON run_groups",
    "DROP TRIGGER IF EXISTS cv_run_groups_insert ON run_groups",
    "DROP FUNCTION IF EXISTS campaign_viewer_capture_run_groups()",
    "DROP TRIGGER IF EXISTS cv_campaigns_delete ON campaigns",
    "DROP TRIGGER IF EXISTS cv_campaigns_update ON campaigns",
    "DROP TRIGGER IF EXISTS cv_campaigns_insert ON campaigns",
    "DROP FUNCTION IF EXISTS campaign_viewer_capture_campaigns()",
    "DROP TRIGGER IF EXISTS cv_campaign_viewers_legacy_bridge ON campaign_viewers",
    "DROP FUNCTION IF EXISTS campaign_viewer_bridge_insert()",
    "DROP TRIGGER IF EXISTS campaign_viewer_marker_step ON campaign_viewer_markers",
    "DROP FUNCTION IF EXISTS settle_campaign_viewers()",
)


def upgrade() -> None:
    """Create private pending/marker tables, drop viewer FKs, and install triggers."""
    op.create_table(
        "campaign_viewer_pending",
        sa.Column(
            "txid",
            _Xid8(),
            nullable=False,
            server_default=sa.text("pg_current_xact_id()"),
        ),
        sa.Column("campaign_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint(
            "txid",
            "campaign_id",
            "user_id",
            name=op.f("pk_campaign_viewer_pending"),
        ),
    )
    op.create_table(
        "campaign_viewer_markers",
        sa.Column(
            "txid",
            _Xid8(),
            nullable=False,
            server_default=sa.text("pg_current_xact_id()"),
        ),
        sa.Column("stage", sa.SmallInteger(), nullable=False),
        sa.CheckConstraint(
            "stage IN (1, 2, 3, 4)",
            name=op.f("ck_campaign_viewer_markers_stage_valid"),
        ),
        sa.PrimaryKeyConstraint(
            "txid", "stage", name=op.f("pk_campaign_viewer_markers")
        ),
    )
    op.drop_constraint(
        op.f("fk_campaign_viewers_campaign_id"),
        "campaign_viewers",
        type_="foreignkey",
    )
    op.drop_constraint(
        op.f("fk_campaign_viewers_user_id"),
        "campaign_viewers",
        type_="foreignkey",
    )
    for statement in _UPGRADE_DDL:
        op.execute(statement)


def downgrade() -> None:
    """Drop viewer triggers/functions, restore viewer FKs, and drop private tables."""
    for statement in _DOWNGRADE_DDL:
        op.execute(statement)
    op.create_foreign_key(
        op.f("fk_campaign_viewers_campaign_id"),
        "campaign_viewers",
        "campaigns",
        ["campaign_id"],
        ["campaign_id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        op.f("fk_campaign_viewers_user_id"),
        "campaign_viewers",
        "users",
        ["user_id"],
        ["user_id"],
        ondelete="CASCADE",
    )
    op.drop_table("campaign_viewer_markers")
    op.drop_table("campaign_viewer_pending")
