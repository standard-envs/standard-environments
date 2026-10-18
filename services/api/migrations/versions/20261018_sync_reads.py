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


def authorization_trigger_sql() -> str:
    """Build one invalidation rule for every relation used by read policies."""
    statements = [
        """
CREATE OR REPLACE FUNCTION invalidate_sync_authorization() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE field text;
BEGIN
 IF TG_OP = 'UPDATE' AND array_length(TG_ARGV, 1) IS NOT NULL THEN
  FOREACH field IN ARRAY TG_ARGV LOOP
   IF (to_jsonb(OLD)->field) IS DISTINCT FROM (to_jsonb(NEW)->field) THEN
    UPDATE sync_authorization_epoch SET version = version + 1 WHERE id = 1;
    RETURN NEW;
   END IF;
  END LOOP;
  RETURN NEW;
 END IF;
 UPDATE sync_authorization_epoch SET version = version + 1 WHERE id = 1;
 RETURN NULL;
END $$;
"""
    ]
    for table, columns in AUTHORIZATION_SOURCES.items():
        arguments = ",".join(f"'{column}'" for column in columns)
        # New grant links can narrow draft/generated evidence, so watch inserts too.
        events = (
            "INSERT OR UPDATE OR DELETE"
            if not columns or table in {"skill2env_task_origins", "identities"}
            else "UPDATE OR DELETE"
        )
        statements.append(
            f"CREATE TRIGGER sync_authorization_changed AFTER {events} ON {table} "
            f"FOR EACH ROW EXECUTE FUNCTION invalidate_sync_authorization({arguments});"
        )
    return "\n".join(statements)


def upgrade() -> None:
    """Create the authorization barrier and transactional invalidation triggers."""
    op.create_table(
        "sync_authorization_epoch",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("version", sa.BigInteger, nullable=False, unique=True),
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
    for table in AUTHORIZATION_SOURCES:
        op.execute(f"DROP TRIGGER sync_authorization_changed ON {table}")
    op.execute("DROP FUNCTION invalidate_sync_authorization()")
    op.drop_table("sync_read_grants")
    op.drop_table("sync_authorization_epoch")
