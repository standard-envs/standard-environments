"""Keep each documentation thread's creation audience through later publication."""

import sqlalchemy as sa
from alembic import op

revision = "09c37f5a812d"
down_revision = "8a63de71c502"
branch_labels = None
depends_on = None


_NEW_NOTIFY = """
CREATE OR REPLACE FUNCTION doc_changes_notify() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE public_change boolean := false;
BEGIN
    PERFORM pg_notify('ge_live_changes', 'docs_drafts');
    IF TG_TABLE_NAME = 'doc_pages' THEN
        IF TG_OP = 'UPDATE' THEN
            public_change := NEW.published_revision_id IS DISTINCT FROM
                OLD.published_revision_id;
        END IF;
    ELSIF TG_TABLE_NAME = 'doc_comments' THEN
        public_change := NEW.public;
    ELSIF TG_TABLE_NAME = 'doc_proposals' THEN
        public_change := NEW.public;
    END IF;
    IF public_change THEN PERFORM pg_notify('ge_live_changes', 'docs'); END IF;
    RETURN NULL;
END $$;
"""

_OLD_NOTIFY = _NEW_NOTIFY.replace(
    "ELSIF TG_TABLE_NAME = 'doc_comments' THEN\n        public_change := NEW.public;",
    "ELSIF TG_TABLE_NAME = 'doc_comments' THEN\n"
    "        public_change := EXISTS (SELECT 1 FROM doc_publications "
    "WHERE revision_id = NEW.revision_id);",
)


def upgrade() -> None:
    """Backfill root audiences by publication time; replies inherit their root."""
    op.add_column(
        "doc_comments",
        sa.Column("public", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.execute("""
        UPDATE doc_comments c SET public = EXISTS (
            SELECT 1 FROM doc_publications p
            WHERE p.revision_id = c.revision_id AND p.created_at <= c.created_at
        ) WHERE c.parent_id IS NULL
    """)
    op.execute("""
        UPDATE doc_comments c SET public = parent.public FROM doc_comments parent
        WHERE c.parent_id = parent.id
    """)
    op.execute("""
        CREATE FUNCTION doc_comment_audience_immutable() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.public IS DISTINCT FROM OLD.public THEN
                RAISE EXCEPTION 'documentation comment audience is immutable';
            END IF;
            RETURN NEW;
        END $$;
        CREATE TRIGGER doc_comment_audience_immutable BEFORE UPDATE ON doc_comments
            FOR EACH ROW EXECUTE FUNCTION doc_comment_audience_immutable();
    """)
    op.execute(_NEW_NOTIFY)


def downgrade() -> None:
    """Restore revision-based audience checks without deleting comments or replies."""
    op.execute(_OLD_NOTIFY)
    op.execute("DROP TRIGGER doc_comment_audience_immutable ON doc_comments")
    op.execute("DROP FUNCTION doc_comment_audience_immutable()")
    op.drop_column("doc_comments", "public")
