"""Add nullable owner_id to plugin_history_runs while keeping PR A exclusions.
Revision ID: f3b9c4a1d72e."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "f3b9c4a1d72e"
down_revision = "a4c9f1d2e803"
branch_labels = None
depends_on = None

_OWNER_SCOPED = (
    "a.owner_only OR a.target_kind = 'refinement' OR a.skill_overlay_id IS NOT NULL"
)

_RUN_SELECT_NEW = f"""
    SELECT a.analysis_id, split_part(a.producer, '@', 1),
        to_char(a.created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
        a.target_kind, a.status, a.producer, a.model,
        CASE WHEN {_OWNER_SCOPED} THEN a.submitted_by ELSE NULL END
    FROM analyses a
    WHERE a.agent IS NOT NULL AND NOT a.owner_only
        AND a.target_kind NOT IN ('comparison', 'refinement')
        AND a.skill_overlay_id IS NULL
        AND (NOT ({_OWNER_SCOPED}) OR a.submitted_by IS NOT NULL)
        AND a.producer ~ '^[a-z0-9][a-z0-9-]{{0,62}}@'
"""

_RUN_UPSERT_NEW = """
    ON CONFLICT (analysis_id) DO UPDATE SET
        plugin = EXCLUDED.plugin, created_at = EXCLUDED.created_at,
        target_kind = EXCLUDED.target_kind, status = EXCLUDED.status,
        producer = EXCLUDED.producer, model = EXCLUDED.model,
        owner_id = EXCLUDED.owner_id
    WHERE (plugin_history_runs.plugin, plugin_history_runs.created_at,
        plugin_history_runs.target_kind, plugin_history_runs.status,
        plugin_history_runs.producer, plugin_history_runs.model,
        plugin_history_runs.owner_id)
        IS DISTINCT FROM (EXCLUDED.plugin, EXCLUDED.created_at,
        EXCLUDED.target_kind, EXCLUDED.status, EXCLUDED.producer,
        EXCLUDED.model, EXCLUDED.owner_id)
"""

_RUN_SELECT_OLD = """
    SELECT a.analysis_id, split_part(a.producer, '@', 1),
        to_char(a.created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
        a.target_kind, a.status, a.producer, a.model
    FROM analyses a
    WHERE a.agent IS NOT NULL AND NOT a.owner_only
        AND a.target_kind NOT IN ('comparison', 'refinement')
        AND a.skill_overlay_id IS NULL
        AND a.producer ~ '^[a-z0-9][a-z0-9-]{0,62}@'
"""

_RUN_UPSERT_OLD = """
    ON CONFLICT (analysis_id) DO UPDATE SET
        plugin = EXCLUDED.plugin, created_at = EXCLUDED.created_at,
        target_kind = EXCLUDED.target_kind, status = EXCLUDED.status,
        producer = EXCLUDED.producer, model = EXCLUDED.model
    WHERE (plugin_history_runs.plugin, plugin_history_runs.created_at,
        plugin_history_runs.target_kind, plugin_history_runs.status,
        plugin_history_runs.producer, plugin_history_runs.model)
        IS DISTINCT FROM (EXCLUDED.plugin, EXCLUDED.created_at,
        EXCLUDED.target_kind, EXCLUDED.status, EXCLUDED.producer, EXCLUDED.model)
"""


def _sync_function(columns: str, select_sql: str, upsert_sql: str) -> str:
    """Build the CREATE OR REPLACE statement for `plugin_history_run_sync()`."""
    return f"""
        CREATE OR REPLACE FUNCTION plugin_history_run_sync() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                DELETE FROM plugin_history_runs WHERE analysis_id = OLD.analysis_id;
                RETURN NULL;
            END IF;
            IF TG_OP = 'UPDATE'
                AND OLD.analysis_id IS DISTINCT FROM NEW.analysis_id THEN
                DELETE FROM plugin_history_runs WHERE analysis_id = OLD.analysis_id;
            END IF;
            INSERT INTO plugin_history_runs ({columns})
                {select_sql} AND a.analysis_id = NEW.analysis_id
                {upsert_sql};
            IF NOT FOUND THEN
                DELETE FROM plugin_history_runs h WHERE h.analysis_id = NEW.analysis_id
                    AND NOT EXISTS ({select_sql} AND a.analysis_id = NEW.analysis_id);
            END IF;
            RETURN NULL;
        END;
        $$;
    """


def upgrade() -> None:
    """Add nullable owner_id (NULL for existing shared rows) and watch submitted_by."""
    op.add_column(
        "plugin_history_runs", sa.Column("owner_id", sa.Text(), nullable=True)
    )
    cols = (
        "analysis_id, plugin, created_at, target_kind, status, "
        "producer, model, owner_id"
    )
    # bounded: DDL only; replaces trigger function and trigger, touches no rows.
    op.execute(_sync_function(cols, _RUN_SELECT_NEW, _RUN_UPSERT_NEW))
    op.execute("DROP TRIGGER plugin_history_run_sync ON analyses")
    op.execute(
        "CREATE TRIGGER plugin_history_run_sync "
        "AFTER INSERT OR DELETE OR UPDATE OF analysis_id, producer, agent, owner_only, "
        "submitted_by, target_kind, skill_overlay_id, created_at, status, model "
        "ON analyses FOR EACH ROW EXECUTE FUNCTION plugin_history_run_sync()"
    )


def downgrade() -> None:
    """Restore the pre-owner_id trigger and function, then drop owner_id."""
    cols = "analysis_id, plugin, created_at, target_kind, status, producer, model"
    op.execute("DROP TRIGGER plugin_history_run_sync ON analyses")
    # bounded: DDL only; restores original trigger function, touches no rows.
    op.execute(_sync_function(cols, _RUN_SELECT_OLD, _RUN_UPSERT_OLD))
    op.execute(
        "CREATE TRIGGER plugin_history_run_sync "
        "AFTER INSERT OR DELETE OR UPDATE OF analysis_id, producer, agent, owner_only, "
        "target_kind, skill_overlay_id, created_at, status, model "
        "ON analyses FOR EACH ROW EXECUTE FUNCTION plugin_history_run_sync()"
    )
    op.drop_column("plugin_history_runs", "owner_id")
