"""Drop PR A's four exclusions from plugin_history_run_sync and backfill owner_id.

Also repairs any comparison row whose analyses.owner_only stayed false when a
queued source flipped owner_only during staging (STAGE_WAIT race), before
backfilling plugin_history_runs with the trigger's exact SELECT.
"""

from alembic import op

revision = "c4e7a2b91f53"
down_revision = "5b8e2d6f4a13"
branch_labels = None
depends_on = None

# Owner-scoped runs carry submitted_by as owner_id and are omitted when submitted_by
# is NULL (deleted submitter) so they never surface as shared rows (owner_id IS NULL).
_RUN_SELECT = """
    SELECT a.analysis_id, split_part(a.producer, '@', 1),
        to_char(a.created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
        a.target_kind, a.status, a.producer, a.model,
        CASE WHEN a.owner_only OR a.target_kind = 'refinement'
            OR a.skill_overlay_id IS NOT NULL
            THEN a.submitted_by ELSE NULL END
    FROM analyses a
    WHERE a.agent IS NOT NULL
        AND a.producer ~ '^[a-z0-9][a-z0-9-]{0,62}@'
        AND (
            NOT (a.owner_only OR a.target_kind = 'refinement'
                OR a.skill_overlay_id IS NOT NULL)
            OR a.submitted_by IS NOT NULL
        )
"""

_RUN_UPSERT = """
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

_PR_A_RUN_SELECT = """
    SELECT a.analysis_id, split_part(a.producer, '@', 1),
        to_char(a.created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
        a.target_kind, a.status, a.producer, a.model
    FROM analyses a
    WHERE a.agent IS NOT NULL AND NOT a.owner_only
        AND a.target_kind NOT IN ('comparison', 'refinement')
        AND a.skill_overlay_id IS NULL
        AND a.producer ~ '^[a-z0-9][a-z0-9-]{0,62}@'
"""

_PR_A_RUN_UPSERT = """
    ON CONFLICT (analysis_id) DO UPDATE SET
        plugin = EXCLUDED.plugin, created_at = EXCLUDED.created_at,
        target_kind = EXCLUDED.target_kind, status = EXCLUDED.status,
        producer = EXCLUDED.producer, model = EXCLUDED.model
    WHERE (plugin_history_runs.plugin, plugin_history_runs.created_at,
        plugin_history_runs.target_kind, plugin_history_runs.status,
        plugin_history_runs.producer, plugin_history_runs.model)
        IS DISTINCT FROM (EXCLUDED.plugin, EXCLUDED.created_at,
        EXCLUDED.target_kind, EXCLUDED.status, EXCLUDED.producer,
        EXCLUDED.model)
"""


def upgrade() -> None:
    """Install the 8-column trigger, repair comparison owner_only, and backfill."""
    # SHARE ROW EXCLUSIVE on analyses lasts through repair + backfill; 20261203
    # measured <= 270 ms for 10,000 rows (prod analyses holds ~290 rows).
    op.execute(f"""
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
            INSERT INTO plugin_history_runs
                (analysis_id, plugin, created_at, target_kind, status,
                 producer, model, owner_id)
                {_RUN_SELECT} AND a.analysis_id = NEW.analysis_id
                {_RUN_UPSERT};
            IF NOT FOUND THEN
                DELETE FROM plugin_history_runs h WHERE h.analysis_id = NEW.analysis_id
                    AND NOT EXISTS ({_RUN_SELECT} AND a.analysis_id = NEW.analysis_id);
            END IF;
            RETURN NULL;
        END;
        $$;
        DROP TRIGGER plugin_history_run_sync ON analyses;
        CREATE TRIGGER plugin_history_run_sync
        AFTER INSERT OR DELETE OR UPDATE OF analysis_id, producer, agent, owner_only,
            target_kind, skill_overlay_id, submitted_by, created_at, status, model
            ON analyses
        FOR EACH ROW EXECUTE FUNCTION plugin_history_run_sync();
    """)
    # bounded: analyses holds ~290 rows in prod (measured <= 270 ms at 10,000 rows);
    # comparisons cannot nest (resolve_target rejects comparison sources).
    op.execute("""
        UPDATE analyses a
        SET owner_only = TRUE
        WHERE a.target_kind = 'comparison'
            AND NOT a.owner_only
            AND EXISTS (
                SELECT 1
                FROM analysis_sources src
                JOIN analyses s ON s.analysis_id = src.source_analysis_id
                WHERE src.analysis_id = a.analysis_id
                    AND (s.owner_only OR s.target_kind = 'refinement'
                        OR s.skill_overlay_id IS NOT NULL)
            )
    """)
    # bounded: analyses holds ~290 rows in prod (measured <= 270 ms at 10,000 rows).
    op.execute(f"""
        INSERT INTO plugin_history_runs
            (analysis_id, plugin, created_at, target_kind, status,
             producer, model, owner_id)
        {_RUN_SELECT}
        {_RUN_UPSERT}
    """)


def downgrade() -> None:
    """Restore PR A's 4-exclusion trigger and remove non-shared history rows."""
    op.execute(f"""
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
            INSERT INTO plugin_history_runs
                {_PR_A_RUN_SELECT} AND a.analysis_id = NEW.analysis_id
                {_PR_A_RUN_UPSERT};
            IF NOT FOUND THEN
                DELETE FROM plugin_history_runs h WHERE h.analysis_id = NEW.analysis_id
                    AND NOT EXISTS ({_PR_A_RUN_SELECT}
                        AND a.analysis_id = NEW.analysis_id);
            END IF;
            RETURN NULL;
        END;
        $$;
        DROP TRIGGER plugin_history_run_sync ON analyses;
        CREATE TRIGGER plugin_history_run_sync
        AFTER INSERT OR DELETE OR UPDATE OF analysis_id, producer, agent, owner_only,
            target_kind, skill_overlay_id, created_at, status, model ON analyses
        FOR EACH ROW EXECUTE FUNCTION plugin_history_run_sync();
    """)
    # bounded: plugin_history_runs holds <= 1 row per launched analysis (~290 rows).
    op.execute(f"""
        DELETE FROM plugin_history_runs h
        WHERE h.owner_id IS NOT NULL
            OR NOT EXISTS ({_PR_A_RUN_SELECT} AND a.analysis_id = h.analysis_id)
    """)
