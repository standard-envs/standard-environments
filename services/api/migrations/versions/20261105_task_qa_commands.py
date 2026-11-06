"""Durable runtime commands and terminal timing, separate from transcript events."""

import sqlalchemy as sa
from alembic import op

revision = "51d4f9a07c32"
down_revision = "5dc8b3a74e90"
branch_labels = None
depends_on = None

SESSION_COLUMNS = (
    "owner_id", "plugin", "benchmark_id", "context", "context_revision",
    "credential_id", "status", "generation", "token_hash",
)
# Authorization sources remain durable; their notifications never lock chat rows.
AUTH_TABLES = (
    ("users", ("role", "is_active"), "ARRAY['user:' || r.user_id]"),
    ("identities", ("provider", "subject", "user_id"), "ARRAY['user:' || r.user_id]"),
    ("identity_deletions", ("provider", "subject"), "ARRAY(SELECT 'user:' || i.user_id FROM identities i WHERE i.provider = r.provider AND i.subject = r.subject)"),
    ("user_capabilities", ("user_id", "capability"), "ARRAY['user:' || r.user_id]"),
    ("user_credentials", ("user_id", "provider", "kind", "expires_at", "revoked_at"), "ARRAY['credential:' || r.credential_id]"),
    ("plugin_settings", ("launch", "credential_id"), "ARRAY['plugin:' || r.plugin]"),
    ("tasks", ("visibility", "state", "contributor_id", "digest", "archive_digest"), "ARRAY['task:' || r.task_id]"),
    ("task_shares", ("task_id", "user_id"), "ARRAY['task:' || r.task_id]"),
    ("custom_benchmarks", ("owner_id", "archived_at", "deletion_started_at"), "ARRAY['benchmark:' || r.benchmark_id]"),
    ("custom_benchmark_shares", ("benchmark_id", "user_id", "can_edit"), "ARRAY['benchmark:' || r.benchmark_id]"),
    ("custom_benchmark_tasks", ("benchmark_id", "task_id"), "ARRAY['benchmark:' || r.benchmark_id, 'task:' || r.task_id]"),
    ("run_groups", ("submitted_by", "owner_only", "custom_benchmark_id"), "ARRAY['group:' || r.group_id]"),
    ("run_group_jobs", ("group_id", "job_id"), "ARRAY['group:' || r.group_id, 'job:' || r.job_id]"),
    ("run_group_attempt_executions", ("group_id", "job_id"), "ARRAY['group:' || r.group_id, 'job:' || r.job_id]"),
    ("job_submissions", ("task_id", "submitted_by", "harbor_job_config", "purged_at", "status"), "ARRAY['job:' || r.job_id]"),
    ("trials", ("job_id", "owner_only", "submitted_by"), "ARRAY['trial:' || r.trial_id, 'job:' || r.job_id]"),
    ("analyses", ("status", "manifest_digest", "owner_only", "submitted_by", "group_id"), "ARRAY['analysis:' || r.analysis_id]"),
    ("analysis_jobs", ("analysis_id", "job_id"), "ARRAY['analysis:' || r.analysis_id]"),
    ("analysis_trials", ("analysis_id", "trial_id"), "ARRAY['analysis:' || r.analysis_id]"),
    ("run_group_task_revisions", ("group_id", "task_id", "draft_id", "revision_id", "revision_digest", "manifest_digest"), "ARRAY['group:' || r.group_id, 'task:' || r.task_id, 'draft:' || r.draft_id]"),
    ("draft_revision_runs", ("job_id", "revision_id", "digest"), "ARRAY['job:' || r.job_id]"),
    ("task_drafts", ("contributor_id",), "ARRAY['draft:' || r.draft_id]"),
    ("skill_overlays", ("owner_id", "owner_only", "manifest_digest", "folders"), "ARRAY['overlay:' || r.overlay_id]"),
)


INSERT_INVALIDATES = frozenset({
    "identities", "identity_deletions", "user_capabilities", "task_shares", "custom_benchmark_shares",
    "custom_benchmark_tasks", "run_group_jobs", "run_group_attempt_executions",
    "analysis_jobs", "analysis_trials", "run_group_task_revisions", "draft_revision_runs",
})


def _different(columns: tuple[str, ...]) -> str:
    """Compare only fields whose changes affect commands or authorization."""
    old = ", ".join(f"OLD.{name}" for name in columns)
    new = ", ".join(f"NEW.{name}" for name in columns)
    return f"ROW({old}) IS DISTINCT FROM ROW({new})"


def upgrade() -> None:
    """Persist commands in source transactions and notify only after their commit."""
    op.add_column("task_qa_sessions", sa.Column("command_revision", sa.BigInteger(), nullable=False, server_default="1"))
    op.add_column("task_qa_sessions", sa.Column("execution_ended_at", sa.DateTime(timezone=True)))
    op.execute(f"""
CREATE FUNCTION task_qa_session_command() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        PERFORM pg_notify('ge_task_qa_commands', OLD.session_id::text);
        RETURN OLD;
    END IF;
    IF {_different(SESSION_COLUMNS)} THEN
        NEW.command_revision := OLD.command_revision + 1;
    END IF;
    IF NEW.generation IS DISTINCT FROM OLD.generation THEN
        NEW.execution_ended_at := NULL;
        NEW.heartbeat_at := NULL;
    ELSIF OLD.status IN ('starting', 'running') AND NEW.status NOT IN ('starting', 'running') THEN
        NEW.execution_ended_at := clock_timestamp();
    END IF;
    IF NEW.command_revision IS DISTINCT FROM OLD.command_revision THEN
        PERFORM pg_notify('ge_task_qa_commands', NEW.session_id::text);
    END IF;
    RETURN NEW;
END; $$;
CREATE TRIGGER task_qa_command BEFORE UPDATE OR DELETE ON task_qa_sessions
FOR EACH ROW EXECUTE FUNCTION task_qa_session_command();
CREATE FUNCTION task_qa_turn_command() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    UPDATE task_qa_sessions SET command_revision = command_revision + 1
    WHERE session_id = CASE WHEN TG_OP = 'DELETE' THEN OLD.session_id ELSE NEW.session_id END;
    RETURN NULL;
END; $$;
CREATE TRIGGER task_qa_command_write AFTER INSERT OR DELETE ON task_qa_turns
FOR EACH ROW EXECUTE FUNCTION task_qa_turn_command();
CREATE TRIGGER task_qa_command_update AFTER UPDATE ON task_qa_turns
FOR EACH ROW WHEN ({_different(('status', 'interrupt_requested', 'context'))})
EXECUTE FUNCTION task_qa_turn_command();
""")
    for table, columns, scope in AUTH_TABLES:
        writes = "INSERT OR DELETE" if table in INSERT_INVALIDATES else "DELETE"
        op.execute(f"""
CREATE FUNCTION task_qa_auth_{table}() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    r {table}%ROWTYPE;
    subjects text[];
    subject text;
BEGIN
    IF TG_OP = 'DELETE' THEN r := OLD; ELSE r := NEW; END IF;
    subjects := {scope};
    IF TG_OP = 'UPDATE' THEN
        r := OLD;
        subjects := subjects || {scope};
    END IF;
    FOREACH subject IN ARRAY subjects LOOP
        IF subject IS NOT NULL THEN
            PERFORM pg_notify('ge_task_qa_commands', subject);
        END IF;
    END LOOP;
    RETURN NULL;
END; $$;
CREATE TRIGGER task_qa_auth_write AFTER {writes} ON {table}
FOR EACH ROW EXECUTE FUNCTION task_qa_auth_{table}();
CREATE TRIGGER task_qa_auth_update AFTER UPDATE ON {table}
FOR EACH ROW WHEN ({_different(columns)}) EXECUTE FUNCTION task_qa_auth_{table}();
""")


def downgrade() -> None:
    """Remove command producers before removing their durable columns."""
    for table, _columns, _scope in AUTH_TABLES:
        op.execute(f"DROP TRIGGER task_qa_auth_write ON {table}")
        op.execute(f"DROP TRIGGER task_qa_auth_update ON {table}")
        op.execute(f"DROP FUNCTION task_qa_auth_{table}()")
    op.execute("DROP TRIGGER task_qa_command_write ON task_qa_turns")
    op.execute("DROP TRIGGER task_qa_command_update ON task_qa_turns")
    op.execute("DROP FUNCTION task_qa_turn_command()")
    op.execute("DROP TRIGGER task_qa_command ON task_qa_sessions")
    op.execute("DROP FUNCTION task_qa_session_command()")
    op.drop_column("task_qa_sessions", "execution_ended_at")
    op.drop_column("task_qa_sessions", "command_revision")
