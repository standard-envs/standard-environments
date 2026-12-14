"""Keep the organization a Task QA session or trace group was admitted under, and file
their compute attempts there (ADR-0046)."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "200c049c7344"
down_revision = "0c95837bf213"
branch_labels = None
depends_on = None

#: Each subject kind whose launch row stores its organization, as (table, key).
SUBJECT_TABLES = {
    "job": ("job_submissions", "job_id"),
    "analysis": ("analyses", "analysis_id"),
    "task_qa_session": ("task_qa_sessions", "session_id"),
    "trace_group": ("trace_groups", "group_id"),
}
#: The subject kinds revision d9f4a2b8c1e7 read, restored by the downgrade.
EARLIER_KINDS = ("job", "analysis")
NEW_TABLES = ("task_qa_sessions", "trace_groups")

_UUID_REGEX = (
    "^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def attempt_organization_sql(kinds: tuple[str, ...]) -> str:
    """`attempt_organization` reading the stored organization of each of *kinds*,
    else the user's launch organization."""
    branches = "\n    ELS".join(
        f"IF p_subject_kind = '{kind}' AND p_subject_id ~ '{_UUID_REGEX}' THEN\n"
        f"        SELECT s.organization_id INTO launch_org FROM {table} s\n"
        f"        WHERE s.{key} = p_subject_id::uuid;"
        for kind in kinds
        for table, key in [SUBJECT_TABLES[kind]]
    )
    return f"""
CREATE OR REPLACE FUNCTION attempt_organization(
    p_subject_kind text, p_subject_id text, p_user_id text
) RETURNS uuid
LANGUAGE plpgsql STABLE AS $$
DECLARE
    launch_org uuid;
BEGIN
    IF p_user_id IS NULL THEN
        RETURN NULL;
    END IF;
    {branches}
    END IF;
    RETURN COALESCE(launch_org, launch_organization(p_user_id));
END;
$$
""".strip()


def upgrade() -> None:
    """Add the nullable organization columns, then read them for attempts."""
    for table in NEW_TABLES:
        op.add_column(
            table,
            sa.Column(
                "organization_id",
                sa.Uuid(),
                sa.ForeignKey(
                    "organizations.organization_id",
                    name=f"fk_{table}_organization_id",
                    ondelete="RESTRICT",
                ),
                nullable=True,
            ),
        )
    # bounded: DDL only; defines functions or triggers and touches no rows.
    op.execute(attempt_organization_sql(tuple(SUBJECT_TABLES)))


def downgrade() -> None:
    """Read only jobs and analyses again, then drop the columns."""
    # bounded: DDL only; defines functions or triggers and touches no rows.
    op.execute(attempt_organization_sql(EARLIER_KINDS))
    for table in reversed(NEW_TABLES):
        op.drop_column(table, "organization_id")
