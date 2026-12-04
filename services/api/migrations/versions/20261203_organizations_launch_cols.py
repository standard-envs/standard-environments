"""Add `organization_id` to launch tables and `compute_usage_attempts`, fill triggers,
and historical backfill."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d9f4a2b8c1e7"
down_revision: str | Sequence[str] | None = "e8c4b1f92a61"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LAUNCH_TABLES = ("run_groups", "job_submissions", "analyses")

LAUNCH_ORGANIZATION_FUNCTION_SQL = """
CREATE FUNCTION launch_organization(p_user_id text) RETURNS uuid
LANGUAGE sql STABLE AS $$
SELECT CASE
    WHEN p_user_id IS NULL THEN NULL
    WHEN EXISTS (
        SELECT 1
        FROM users u
        WHERE u.user_id = p_user_id AND u.role IN ('admin', 'dev')
    ) THEN (
        SELECT o.organization_id
        FROM organizations o
        WHERE o.kind = 'internal'::organization_kind
        LIMIT 1
    )
    ELSE (
        SELECT o.organization_id
        FROM organizations o
        WHERE o.kind = 'personal'::organization_kind AND o.created_by = p_user_id
        LIMIT 1
    )
END
$$
""".strip()

_UUID_REGEX = (
    "^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)

ATTEMPT_ORGANIZATION_FUNCTION_SQL = f"""
CREATE FUNCTION attempt_organization(
    p_subject_kind text, p_subject_id text, p_user_id text
) RETURNS uuid
LANGUAGE plpgsql STABLE AS $$
DECLARE
    launch_org uuid;
BEGIN
    IF p_user_id IS NULL THEN
        RETURN NULL;
    END IF;
    IF p_subject_kind = 'job'
        AND p_subject_id ~ '{_UUID_REGEX}' THEN
        SELECT j.organization_id INTO launch_org
        FROM job_submissions j
        WHERE j.job_id = p_subject_id::uuid;
    ELSIF p_subject_kind = 'analysis'
        AND p_subject_id ~ '{_UUID_REGEX}' THEN
        SELECT a.organization_id INTO launch_org
        FROM analyses a
        WHERE a.analysis_id = p_subject_id::uuid;
    END IF;
    RETURN COALESCE(launch_org, launch_organization(p_user_id));
END;
$$
""".strip()

FILL_LAUNCH_ORGANIZATION_FUNCTION_SQL = """
CREATE FUNCTION fill_launch_organization() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    NEW.organization_id := launch_organization(NEW.submitted_by);
    RETURN NEW;
END;
$$
""".strip()

FILL_ATTEMPT_ORGANIZATION_FUNCTION_SQL = """
CREATE FUNCTION fill_attempt_organization() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    NEW.organization_id :=
        attempt_organization(NEW.subject_kind, NEW.subject_id, NEW.user_id)::text;
    RETURN NEW;
END;
$$
""".strip()

LAUNCH_FILL_TRIGGER_SQL: dict[str, str] = {
    table: (
        f"CREATE TRIGGER trg_{table}_fill_organization\n"
        f"BEFORE INSERT ON {table} FOR EACH ROW\n"
        "WHEN (NEW.organization_id IS NULL AND NEW.submitted_by IS NOT NULL)\n"
        "EXECUTE FUNCTION fill_launch_organization()"
    )
    for table in LAUNCH_TABLES
}

ATTEMPT_FILL_TRIGGER_SQL = """
CREATE TRIGGER trg_compute_usage_attempts_fill_organization
BEFORE INSERT ON compute_usage_attempts FOR EACH ROW
WHEN (NEW.organization_id IS NULL AND NEW.user_id IS NOT NULL)
EXECUTE FUNCTION fill_attempt_organization()
""".strip()

# Review note: `users.role` is updated in place (`set_role`) with no history table, so
# pre-billing launch backfill uses current role per STA-65; attempts inherit launch org.
BACKFILL_LAUNCH_SQL: dict[str, str] = {
    table: (
        f"UPDATE {table}\n"
        "SET organization_id = launch_organization(submitted_by)\n"
        "WHERE organization_id IS NULL AND submitted_by IS NOT NULL"
    )
    for table in LAUNCH_TABLES
}

DISABLE_ATTEMPTS_APPEND_ONLY_SQL = (
    "ALTER TABLE compute_usage_attempts "
    "DISABLE TRIGGER trg_compute_usage_attempts_append_only"
)
BACKFILL_ATTEMPTS_SQL = """
UPDATE compute_usage_attempts
SET organization_id = attempt_organization(subject_kind, subject_id, user_id)::text
WHERE organization_id IS NULL AND user_id IS NOT NULL
""".strip()
ENABLE_ATTEMPTS_APPEND_ONLY_SQL = (
    "ALTER TABLE compute_usage_attempts "
    "ENABLE TRIGGER trg_compute_usage_attempts_append_only"
)


def upgrade() -> None:
    """Add `organization_id`, install BEFORE INSERT fill triggers, and backfill."""
    for table in LAUNCH_TABLES:
        op.add_column(
            table,
            sa.Column(
                "organization_id",
                sa.Uuid(),
                sa.ForeignKey(
                    "organizations.organization_id",
                    name=op.f(f"fk_{table}_organization_id"),
                    ondelete="RESTRICT",
                ),
                nullable=True,
            ),
        )
        op.create_index(
            op.f(f"ix_{table}_organization_id"),
            table,
            ["organization_id"],
        )
    op.add_column(
        "compute_usage_attempts",
        sa.Column("organization_id", sa.Text(), nullable=True),
    )
    op.create_index(
        "ix_compute_usage_attempts_org_started",
        "compute_usage_attempts",
        ["organization_id", "started_at"],
    )

    op.execute(LAUNCH_ORGANIZATION_FUNCTION_SQL)
    op.execute(ATTEMPT_ORGANIZATION_FUNCTION_SQL)
    op.execute(FILL_LAUNCH_ORGANIZATION_FUNCTION_SQL)
    op.execute(FILL_ATTEMPT_ORGANIZATION_FUNCTION_SQL)
    for table in LAUNCH_TABLES:
        op.execute(LAUNCH_FILL_TRIGGER_SQL[table])
    op.execute(ATTEMPT_FILL_TRIGGER_SQL)

    for table in LAUNCH_TABLES:
        op.execute(BACKFILL_LAUNCH_SQL[table])
    op.execute(DISABLE_ATTEMPTS_APPEND_ONLY_SQL)
    op.execute(BACKFILL_ATTEMPTS_SQL)
    op.execute(ENABLE_ATTEMPTS_APPEND_ONLY_SQL)


def downgrade() -> None:
    """Drop fill triggers, helper functions, indexes, and `organization_id` columns."""
    op.execute(
        "DROP TRIGGER trg_compute_usage_attempts_fill_organization "
        "ON compute_usage_attempts"
    )
    for table in reversed(LAUNCH_TABLES):
        op.execute(f"DROP TRIGGER trg_{table}_fill_organization ON {table}")
    op.execute("DROP FUNCTION fill_attempt_organization()")
    op.execute("DROP FUNCTION fill_launch_organization()")
    op.execute("DROP FUNCTION attempt_organization(text, text, text)")
    op.execute("DROP FUNCTION launch_organization(text)")

    op.drop_index(
        "ix_compute_usage_attempts_org_started",
        table_name="compute_usage_attempts",
    )
    op.drop_column("compute_usage_attempts", "organization_id")
    for table in reversed(LAUNCH_TABLES):
        op.drop_index(op.f(f"ix_{table}_organization_id"), table_name=table)
        op.drop_column(table, "organization_id")
