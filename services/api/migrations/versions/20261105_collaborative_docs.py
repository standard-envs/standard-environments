"""Collaborative docs: immutable revisions, separate publication, and anchored
feedback."""

from alembic import op

revision = "09c37f5a812d"
down_revision = "acc71bf3f720"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create docs persistence and commit-time audience-scoped change notifications."""
    op.execute(
        """CREATE TABLE doc_pages (
    id UUID NOT NULL, 
    revision_id UUID, 
    published_revision_id UUID, 
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
    CONSTRAINT pk_doc_pages PRIMARY KEY (id)
)"""
    )
    op.execute(
        """CREATE TABLE doc_revisions (
    id UUID NOT NULL, 
    page_id UUID NOT NULL, 
    slug TEXT NOT NULL, 
    title TEXT NOT NULL, 
    parent_id UUID, 
    position INTEGER NOT NULL, 
    blocks TEXT NOT NULL, 
    targets TEXT NOT NULL, 
    source_refs TEXT NOT NULL, 
    search_text TEXT NOT NULL, 
    created_by TEXT NOT NULL, 
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
    CONSTRAINT pk_doc_revisions PRIMARY KEY (id), 
    CONSTRAINT uq_doc_revisions_page_id_id UNIQUE (page_id, id),
    CONSTRAINT ck_doc_revisions_blocks_array CHECK (
        jsonb_typeof(CAST(blocks AS jsonb)) = 'array'),
    CONSTRAINT ck_doc_revisions_targets_array CHECK (
        jsonb_typeof(CAST(targets AS jsonb)) = 'array'),
    CONSTRAINT ck_doc_revisions_source_refs_array CHECK (
        jsonb_typeof(CAST(source_refs AS jsonb)) = 'array'),
    CONSTRAINT fk_doc_revisions_page_id FOREIGN KEY(page_id) REFERENCES
doc_pages (id),
    CONSTRAINT fk_doc_revisions_parent_id FOREIGN KEY(parent_id) REFERENCES
doc_pages (id),
    CONSTRAINT fk_doc_revisions_created_by FOREIGN KEY(created_by) REFERENCES
users (user_id)
)"""
    )
    op.execute("""CREATE INDEX ix_doc_revisions_page_id ON doc_revisions (page_id)""")
    op.execute(
        """CREATE TABLE doc_publications (
    revision_id UUID NOT NULL, 
    created_by TEXT NOT NULL, 
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
    CONSTRAINT pk_doc_publications PRIMARY KEY (revision_id), 
    CONSTRAINT fk_doc_publications_revision_id FOREIGN KEY(revision_id)
REFERENCES doc_revisions (id),
    CONSTRAINT fk_doc_publications_created_by FOREIGN KEY(created_by) REFERENCES
users (user_id)
)"""
    )
    op.execute(
        """CREATE TABLE doc_comments (
    id UUID NOT NULL, 
    page_id UUID NOT NULL, 
    revision_id UUID NOT NULL, 
    block_id TEXT, 
    quote TEXT, 
    start INTEGER, 
    "end" INTEGER, 
    original_text TEXT, 
    body TEXT NOT NULL, 
    parent_id UUID, 
    resolved BOOLEAN NOT NULL, 
    author_id TEXT NOT NULL, 
    author_name TEXT, 
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
    public BOOLEAN DEFAULT false NOT NULL,
    CONSTRAINT pk_doc_comments PRIMARY KEY (id), 
    CONSTRAINT uq_doc_comments_thread UNIQUE (page_id, revision_id, public, id),
    CONSTRAINT fk_doc_comments_page_id FOREIGN KEY(page_id) REFERENCES doc_pages
(id),
    CONSTRAINT fk_doc_comments_revision_id FOREIGN KEY(revision_id) REFERENCES
doc_revisions (id),
    CONSTRAINT fk_doc_comments_owned_revision FOREIGN KEY(page_id, revision_id)
REFERENCES doc_revisions (page_id, id),
    CONSTRAINT fk_doc_comments_parent_thread FOREIGN KEY(page_id, revision_id,
public, parent_id) REFERENCES doc_comments (page_id, revision_id, public, id),
    CONSTRAINT fk_doc_comments_author_id FOREIGN KEY(author_id) REFERENCES users
(user_id)
)"""
    )
    op.execute("""CREATE INDEX ix_doc_comments_page_id ON doc_comments (page_id)""")
    op.execute(
        """CREATE TABLE doc_proposals (
    id UUID NOT NULL, 
    page_id UUID, 
    base_revision_id UUID, 
    kind TEXT NOT NULL, 
    target_block_id TEXT, 
    blocks TEXT NOT NULL, 
    title TEXT, 
    slug TEXT, 
    parent_id UUID, 
    position INTEGER NOT NULL, 
    status TEXT NOT NULL, 
    public BOOLEAN NOT NULL,
    decision_note TEXT, 
    author_id TEXT NOT NULL, 
    author_name TEXT, 
    accepted_revision_id UUID, 
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
    CONSTRAINT pk_doc_proposals PRIMARY KEY (id), 
    CONSTRAINT ck_doc_proposals_blocks_array CHECK (
        jsonb_typeof(CAST(blocks AS jsonb)) = 'array'),
    CONSTRAINT ck_doc_proposals_status CHECK (status IN ('pending', 'accepted',
'rejected')),
    CONSTRAINT ck_doc_proposals_accepted_result CHECK (
        (status = 'accepted') = (accepted_revision_id IS NOT NULL)),
    CONSTRAINT ck_doc_proposals_rejected_reason CHECK (
        status != 'rejected' OR (decision_note IS NOT NULL
            AND decision_note ~ '[^[:space:]]')),
    CONSTRAINT ck_doc_proposals_kind_base CHECK (
        (kind = 'new_page' AND page_id IS NULL AND base_revision_id IS NULL)
        OR (kind IN ('replace', 'insert') AND page_id IS NOT NULL
            AND base_revision_id IS NOT NULL)),
    CONSTRAINT fk_doc_proposals_page_id FOREIGN KEY(page_id) REFERENCES
doc_pages (id),
    CONSTRAINT fk_doc_proposals_base_revision_id FOREIGN KEY(base_revision_id)
REFERENCES doc_revisions (id),
    CONSTRAINT fk_doc_proposals_owned_base_revision FOREIGN KEY
(page_id, base_revision_id) REFERENCES doc_revisions (page_id, id),
    CONSTRAINT fk_doc_proposals_owned_accepted_revision FOREIGN KEY
(page_id, accepted_revision_id) REFERENCES doc_revisions (page_id, id),
    CONSTRAINT fk_doc_proposals_parent_id FOREIGN KEY(parent_id) REFERENCES
doc_pages (id),
    CONSTRAINT fk_doc_proposals_author_id FOREIGN KEY(author_id) REFERENCES
users (user_id),
    CONSTRAINT fk_doc_proposals_accepted_revision_id FOREIGN
KEY(accepted_revision_id) REFERENCES doc_revisions (id)
)"""
    )
    op.execute("""CREATE INDEX ix_doc_proposals_page_id ON doc_proposals (page_id)""")
    op.execute("""CREATE INDEX ix_doc_proposals_status ON doc_proposals (status)""")
    op.execute(
        """CREATE TABLE doc_images (
    sha256 VARCHAR(64) NOT NULL, 
    content_type TEXT NOT NULL, 
    size_bytes INTEGER NOT NULL, 
    created_by TEXT NOT NULL, 
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
    CONSTRAINT pk_doc_images PRIMARY KEY (sha256), 
    CONSTRAINT fk_doc_images_created_by FOREIGN KEY(created_by) REFERENCES users
(user_id)
)"""
    )
    op.execute(
        """ALTER TABLE doc_pages ADD CONSTRAINT fk_doc_pages_draft FOREIGN KEY (id,
revision_id) REFERENCES doc_revisions(page_id, id)"""
    )
    op.execute(
        """ALTER TABLE doc_pages ADD CONSTRAINT fk_doc_pages_published FOREIGN KEY (id,
published_revision_id) REFERENCES doc_revisions(page_id, id)"""
    )
    op.execute(
        """ALTER TABLE doc_pages ADD CONSTRAINT fk_doc_pages_publication
FOREIGN KEY (published_revision_id) REFERENCES doc_publications(revision_id)
DEFERRABLE INITIALLY DEFERRED"""
    )
    op.execute("""
        CREATE FUNCTION doc_revision_immutable() RETURNS trigger LANGUAGE
plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'documentation revisions and publication records are
immutable';
        END $$;
        CREATE TRIGGER doc_revisions_immutable BEFORE UPDATE OR DELETE ON
doc_revisions
            FOR EACH ROW EXECUTE FUNCTION doc_revision_immutable();
        CREATE TRIGGER doc_publications_immutable BEFORE UPDATE OR DELETE ON
doc_publications
            FOR EACH ROW EXECUTE FUNCTION doc_revision_immutable();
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
        CREATE FUNCTION doc_changes_notify() RETURNS trigger LANGUAGE plpgsql AS
$$
        DECLARE public_change boolean := false;
                changed_row record;
        BEGIN
            IF TG_OP = 'DELETE' THEN changed_row := OLD;
            ELSE changed_row := NEW; END IF;
            PERFORM pg_notify('ge_live_changes', 'docs_drafts');
            IF TG_TABLE_NAME = 'doc_pages' THEN
                IF TG_OP = 'DELETE' THEN
                    public_change := OLD.published_revision_id IS NOT NULL;
                ELSIF TG_OP = 'UPDATE' THEN
                    public_change := NEW.published_revision_id IS DISTINCT FROM
OLD.published_revision_id;
                END IF;
            ELSIF TG_TABLE_NAME = 'doc_comments' THEN
                public_change := changed_row.public;
            ELSIF TG_TABLE_NAME = 'doc_proposals' THEN
                public_change := changed_row.public;
                IF TG_OP = 'UPDATE' THEN
                    public_change := public_change OR OLD.public;
                END IF;
            END IF;
            IF public_change THEN PERFORM pg_notify('ge_live_changes', 'docs');
END IF;
            RETURN NULL;
        END $$;
        CREATE TRIGGER doc_pages_notify AFTER INSERT OR UPDATE OR DELETE ON doc_pages
            FOR EACH ROW EXECUTE FUNCTION doc_changes_notify();
        CREATE TRIGGER doc_comments_notify AFTER INSERT OR UPDATE OR DELETE ON
doc_comments
            FOR EACH ROW EXECUTE FUNCTION doc_changes_notify();
        CREATE TRIGGER doc_proposals_notify AFTER INSERT OR UPDATE OR DELETE ON
doc_proposals
            FOR EACH ROW EXECUTE FUNCTION doc_changes_notify();
    """)


def downgrade() -> None:
    """Drop documentation tables and their isolated triggers without touching CAS
    bytes."""
    op.execute("""ALTER TABLE doc_pages DROP CONSTRAINT fk_doc_pages_draft""")
    op.execute("""ALTER TABLE doc_pages DROP CONSTRAINT fk_doc_pages_published""")
    op.execute("""ALTER TABLE doc_pages DROP CONSTRAINT fk_doc_pages_publication""")
    for table in (
        "doc_images",
        "doc_proposals",
        "doc_comments",
        "doc_publications",
        "doc_revisions",
        "doc_pages",
    ):
        op.drop_table(table)
    op.execute("DROP FUNCTION doc_changes_notify()")
    op.execute("DROP FUNCTION doc_revision_immutable()")
    op.execute("DROP FUNCTION doc_comment_audience_immutable()")
