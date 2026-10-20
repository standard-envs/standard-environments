"""Revocable grants for optional replicated display reads."""

import sqlalchemy as sa
from alembic import op

revision = "d4e10f962ab7"
down_revision = "a9e6c023d710"
branch_labels = None
depends_on = None

# Columns select permission changes; an empty tuple watches the entire relation.
AUTHORIZATION_SOURCES: dict[str, tuple[str, ...]] = {
    "users": ("role", "is_active"),
    "identities": ("user_id", "provider", "subject"),
    "identity_deletions": (),
    "tasks": ("visibility", "state", "contributor_id"),
    "task_shares": (),
    "custom_benchmarks": ("owner_id", "deletion_started_at", "archived_at"),
    "custom_benchmark_shares": (),
    "custom_benchmark_tasks": (),
    "skill2env_task_origins": ("task_id", "security_approved_at"),
    "job_submissions": (
        "submitted_by",
        "task_id",
        "purged_at",
        "retry_of_job_id",
        "source_agent_job_id",
        "retry_of_trial_id",
        "harbor_job_config",
    ),
    "trials": ("submitted_by", "owner_only", "job_id", "task_id"),
    "run_groups": ("submitted_by", "owner_only", "custom_benchmark_id"),
    "run_group_tasks": (),
    "run_group_task_revisions": (),
    "run_group_jobs": (),
    "run_group_attempt_executions": ("group_id", "job_id"),
    "draft_revision_runs": (),
}


def authorization_trigger_sql(additional_sources: tuple[str, ...] = ()) -> str:
    """Install statement invalidation only during explicit database activation."""
    sources = tuple(dict.fromkeys((*AUTHORIZATION_SOURCES, *additional_sources)))
    statements = [
        """
CREATE OR REPLACE FUNCTION invalidate_sync_authorization() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE changed boolean; fields text;
BEGIN
 IF TG_OP = 'UPDATE' AND array_length(TG_ARGV, 1) IS NOT NULL THEN
  SELECT string_agg(quote_ident(a.attname), ',') INTO fields
  FROM pg_attribute a WHERE a.attrelid = TG_RELID AND
   (a.attname = ANY(TG_ARGV) OR a.attnum IN
    (SELECT unnest(indkey) FROM pg_index WHERE indrelid = TG_RELID AND indisprimary));
  EXECUTE format('SELECT EXISTS(SELECT %s FROM old_authorization_rows EXCEPT
   SELECT %s FROM new_authorization_rows)', fields, fields) INTO changed;
 ELSIF TG_OP = 'DELETE' THEN
  SELECT EXISTS(SELECT 1 FROM old_authorization_rows) INTO changed;
 ELSE
  SELECT EXISTS(SELECT 1 FROM new_authorization_rows) INTO changed;
 END IF;
 IF changed THEN
  UPDATE sync_authorization_epoch SET version = version + 1 WHERE id = 1 AND enabled;
 END IF;
 RETURN NULL;
END $$;
CREATE OR REPLACE FUNCTION set_sync_authorization_enabled(activate boolean) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
""",
        "LOCK TABLE " + ",".join(sources) + " IN SHARE ROW EXCLUSIVE MODE;",
    ]
    for table, columns in AUTHORIZATION_SOURCES.items():
        arguments = ",".join(f"'{column}'" for column in columns)
        events = (
            ("INSERT", "UPDATE", "DELETE")
            if not columns or table in {"skill2env_task_origins", "identities"}
            else ("UPDATE", "DELETE")
        )
        for event in events:
            name = f"sync_authorization_{event.lower()}"
            transition = (
                "OLD TABLE AS old_authorization_rows "
                "NEW TABLE AS new_authorization_rows"
                if event == "UPDATE"
                else "OLD TABLE AS old_authorization_rows"
                if event == "DELETE"
                else "NEW TABLE AS new_authorization_rows"
            )
            statements.extend(
                [
                    f"DROP TRIGGER IF EXISTS {name} ON {table};",
                    "IF activate THEN",
                    f"CREATE TRIGGER {name} AFTER {event} ON {table} "
                    f"REFERENCING {transition} FOR EACH STATEMENT "
                    f"EXECUTE FUNCTION invalidate_sync_authorization({arguments});",
                    "END IF;",
                ]
            )
    statements.append(
        """
 DELETE FROM sync_read_grants;
 UPDATE sync_authorization_epoch
 SET version = version + 1, enabled = activate WHERE id = 1;
END $$;
REVOKE ALL ON FUNCTION set_sync_authorization_enabled(boolean) FROM PUBLIC;
"""
    )
    return "\n".join(statements)


def upgrade() -> None:
    """Create an inactive barrier and the explicit transactional activation function."""
    op.create_table(
        "sync_authorization_epoch",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("version", sa.BigInteger, nullable=False, unique=True),
        sa.Column("enabled", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.CheckConstraint("id = 1", name="singleton"),
    )
    op.create_table(
        "sync_read_grants",
        sa.Column("user_id", sa.Text, primary_key=True),
        sa.Column("resource_kind", sa.Text, primary_key=True),
        sa.Column("resource_id", sa.Uuid, primary_key=True),
        sa.Column("epoch", sa.BigInteger, nullable=False),
    )
    op.execute("INSERT INTO sync_authorization_epoch (id, version) VALUES (1, 1)")
    op.execute(authorization_trigger_sql())


def downgrade() -> None:
    """Remove only derived read authorization state."""
    op.execute("SELECT set_sync_authorization_enabled(false)")
    op.execute("DROP FUNCTION set_sync_authorization_enabled(boolean)")
    op.execute("DROP FUNCTION invalidate_sync_authorization()")
    op.drop_table("sync_read_grants")
    op.drop_table("sync_authorization_epoch")
