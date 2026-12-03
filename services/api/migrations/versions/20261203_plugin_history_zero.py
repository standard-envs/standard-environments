"""Store narrow plugin history rows and maintain them in the source transaction."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "d8a5f2c91e47"
down_revision = "b7d1c40f9a3e"
branch_labels = None
depends_on = None

# The name pattern is PluginManifest.name's contract; REST matches its name@ prefix.
_RUN_SELECT = """
    SELECT a.analysis_id, split_part(a.producer, '@', 1),
        to_char(a.created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
        a.target_kind, a.status, a.producer, a.model
    FROM analyses a
    WHERE a.agent IS NOT NULL AND NOT a.owner_only
        AND a.target_kind NOT IN ('comparison', 'refinement')
        AND a.skill_overlay_id IS NULL
        AND a.producer ~ '^[a-z0-9][a-z0-9-]{0,62}@'
"""

_CONVERSATION_SELECT = """
    SELECT s.session_id, s.plugin,
        to_char(s.created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
        s.owner_id, s.status, s.agent, s.model,
        COALESCE((SELECT jsonb_agg(jsonb_build_object(
            'index', f.ordinal - 1, 'path', f.item -> 'path',
            'format', f.item -> 'format', 'atif_status', f.item -> 'atif_status',
            'size_bytes', f.item -> 'size_bytes') ORDER BY f.ordinal)
            FROM jsonb_array_elements(s.artifacts) WITH ORDINALITY f(item, ordinal)),
            '[]'::jsonb)
    FROM task_qa_sessions s
"""

_RUN_UPSERT = """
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

_CONVERSATION_UPSERT = """
    ON CONFLICT (session_id) DO UPDATE SET
        plugin = EXCLUDED.plugin, created_at = EXCLUDED.created_at,
        owner_id = EXCLUDED.owner_id, status = EXCLUDED.status,
        agent = EXCLUDED.agent, model = EXCLUDED.model, files = EXCLUDED.files
    WHERE (plugin_history_conversations.plugin,
        plugin_history_conversations.created_at, plugin_history_conversations.owner_id,
        plugin_history_conversations.status, plugin_history_conversations.agent,
        plugin_history_conversations.model, plugin_history_conversations.files)
        IS DISTINCT FROM (EXCLUDED.plugin, EXCLUDED.created_at, EXCLUDED.owner_id,
        EXCLUDED.status, EXCLUDED.agent, EXCLUDED.model, EXCLUDED.files)
"""


def upgrade() -> None:
    """Backfill histories under source write locks and maintain later source writes."""
    op.create_table(
        "plugin_history_runs",
        sa.Column("analysis_id", sa.Uuid(), primary_key=True),
        sa.Column("plugin", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("target_kind", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("producer", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=True),
    )
    op.create_table(
        "plugin_history_conversations",
        sa.Column("session_id", sa.Uuid(), primary_key=True),
        sa.Column("plugin", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("owner_id", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("agent", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("files", JSONB, nullable=False),
    )
    op.create_index(
        "ix_plugin_history_runs_plugin_created_id",
        "plugin_history_runs",
        ["plugin", sa.text("created_at DESC"), sa.text("analysis_id DESC")],
    )
    op.create_index(
        "ix_plugin_history_conversations_plugin_created_id",
        "plugin_history_conversations",
        ["plugin", sa.text("created_at DESC"), sa.text("session_id DESC")],
    )
    # CREATE TRIGGER takes SHARE ROW EXCLUSIVE on each source. Both locks stay
    # through backfill until commit. A local PostgreSQL 18 replay held them for
    # at most 270 ms with 10,000 rows per source and two descriptors per chat.
    # https://www.postgresql.org/docs/18/explicit-locking.html
    op.execute(f"""
        CREATE FUNCTION plugin_history_run_sync() RETURNS trigger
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
                {_RUN_SELECT} AND a.analysis_id = NEW.analysis_id
                {_RUN_UPSERT};
            IF NOT FOUND THEN
                DELETE FROM plugin_history_runs h WHERE h.analysis_id = NEW.analysis_id
                    AND NOT EXISTS ({_RUN_SELECT} AND a.analysis_id = NEW.analysis_id);
            END IF;
            RETURN NULL;
        END;
        $$;
        CREATE TRIGGER plugin_history_run_sync
        AFTER INSERT OR DELETE OR UPDATE OF analysis_id, producer, agent, owner_only,
            target_kind, skill_overlay_id, created_at, status, model ON analyses
        FOR EACH ROW EXECUTE FUNCTION plugin_history_run_sync();

        CREATE FUNCTION plugin_history_conversation_sync() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                DELETE FROM plugin_history_conversations
                    WHERE session_id = OLD.session_id;
                RETURN NULL;
            END IF;
            IF TG_OP = 'UPDATE' AND OLD.session_id IS DISTINCT FROM NEW.session_id THEN
                DELETE FROM plugin_history_conversations
                    WHERE session_id = OLD.session_id;
            END IF;
            INSERT INTO plugin_history_conversations
                {_CONVERSATION_SELECT} WHERE s.session_id = NEW.session_id
                {_CONVERSATION_UPSERT};
            RETURN NULL;
        END;
        $$;
        CREATE TRIGGER plugin_history_conversation_sync
        AFTER INSERT OR DELETE OR UPDATE OF session_id, plugin, created_at,
            owner_id, status, agent, model, artifacts ON task_qa_sessions
        FOR EACH ROW EXECUTE FUNCTION plugin_history_conversation_sync();
    """)
    op.execute(f"INSERT INTO plugin_history_runs {_RUN_SELECT}")
    op.execute(f"INSERT INTO plugin_history_conversations {_CONVERSATION_SELECT}")


def downgrade() -> None:
    """Remove the history projections and their source triggers."""
    op.execute("DROP TRIGGER plugin_history_run_sync ON analyses")
    op.execute("DROP TRIGGER plugin_history_conversation_sync ON task_qa_sessions")
    op.execute("DROP FUNCTION plugin_history_run_sync()")
    op.execute("DROP FUNCTION plugin_history_conversation_sync()")
    op.drop_table("plugin_history_conversations")
    op.drop_table("plugin_history_runs")
