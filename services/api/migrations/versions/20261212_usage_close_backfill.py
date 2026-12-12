"""Index pending usage closes and backfill jobs that predate the marks."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "d7e1a5c024b8"
down_revision = "b5a9c74e6102"
branch_labels = None
depends_on = None

_INDEX = "ix_job_submissions_usage_close_pending"


def upgrade() -> None:
    """Index the pending jobs and mark historical open attempts one job at a time."""
    with op.get_context().autocommit_block():
        valid = (
            None
            if op.get_context().as_sql
            else op.get_bind()
            .execute(  # bounded: catalog lookup of this index by name
                sa.text(
                    "SELECT indisvalid FROM pg_index "
                    "WHERE indexrelid = to_regclass(:name)"
                ),
                {"name": _INDEX},
            )
            .scalar()
        )
        if valid is False:
            op.drop_index(
                _INDEX, table_name="job_submissions", postgresql_concurrently=True
            )
        op.create_index(
            _INDEX,
            "job_submissions",
            ["job_id"],
            postgresql_where=sa.text("usage_close_pending IS true"),
            postgresql_concurrently=True,
            if_not_exists=True,
        )
        # bounded: snapshot of existing open job keys, one primary-key update per commit
        op.execute("""
            DO $$
            DECLARE owner uuid;
            BEGIN
                FOR owner IN
                    SELECT DISTINCT j.job_id
                    FROM compute_usage_attempts a
                    JOIN job_submissions j ON j.job_id = CASE
                        WHEN pg_input_is_valid(a.subject_id, 'uuid')
                        THEN a.subject_id::uuid
                    END
                    WHERE a.subject_kind = 'job'
                        AND j.status IN ('succeeded', 'failed', 'cancelled')
                        AND NOT j.usage_close_pending
                        AND NOT EXISTS (
                            SELECT 1 FROM compute_usage_closes c
                            WHERE c.attempt_id = a.attempt_id
                        )
                    ORDER BY j.job_id
                LOOP
                    UPDATE job_submissions SET usage_close_pending = true
                    WHERE job_id = owner AND NOT usage_close_pending
                        AND status IN ('succeeded', 'failed', 'cancelled')
                        AND job_has_open_usage_attempts(owner);
                    COMMIT;
                END LOOP;
            END
            $$
        """)


def downgrade() -> None:
    """Drop the pending index."""
    op.drop_index(_INDEX, table_name="job_submissions")
