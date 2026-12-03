"""Publish canonical benchmark members and their visible task metadata.

Revision ID: d1a2b3c4e5f6
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "d1a2b3c4e5f6"
down_revision: str | Sequence[str] | None = "d9a4c2e8b1f0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: The member row's public columns: the pinned membership plus the task fields the
#: Tasks table prints. `search_text` is the one lowercase haystack the Zero query
#: filters, so a canonical benchmark's search never needs the whole membership.
_MEMBER = """
INSERT INTO canonical_dataset_task_members (
    dataset_id, ordinal, task_id, task_digest, org, name, title, domain, category,
    difficulty, tags, app_slugs, primary_domain_key, primary_capability_key,
    visibility, provenance, state, version, digest, forked_from_digest, created_at,
    search_text
)
SELECT m.dataset_id, m.ordinal, m.task_id, m.task_digest, t.org, t.name, t.title,
    t.domain, t.category, t.difficulty, to_jsonb(t.tags), to_jsonb(t.app_slugs),
    (SELECT a.term_key FROM task_taxonomy_assignments a
        WHERE a.task_id = t.task_id AND a.axis = 'domain' AND a.is_primary
        ORDER BY a.taxonomy_version DESC LIMIT 1),
    (SELECT a.term_key FROM task_taxonomy_assignments a
        WHERE a.task_id = t.task_id AND a.axis = 'capability' AND a.is_primary
        ORDER BY a.taxonomy_version DESC LIMIT 1),
    t.visibility::text, t.provenance::text, t.state::text, t.version, t.digest,
    t.forked_from_digest, t.created_at,
    lower(concat_ws(' ', t.name, t.title))
FROM canonical_dataset_tasks m
JOIN tasks t ON t.task_id = m.task_id AND t.digest = m.task_digest
WHERE {where}
"""

#: What a task or taxonomy change rewrites: every dataset that pins this task.
_REFRESH_TASK = _MEMBER.format(where="m.task_id = target")

#: What an existing row takes from a fresh read of its task.
_MEMBER_UPDATE = """
    task_id = EXCLUDED.task_id, task_digest = EXCLUDED.task_digest,
    org = EXCLUDED.org, name = EXCLUDED.name, title = EXCLUDED.title,
    domain = EXCLUDED.domain, category = EXCLUDED.category,
    difficulty = EXCLUDED.difficulty, tags = EXCLUDED.tags,
    app_slugs = EXCLUDED.app_slugs,
    primary_domain_key = EXCLUDED.primary_domain_key,
    primary_capability_key = EXCLUDED.primary_capability_key,
    visibility = EXCLUDED.visibility, provenance = EXCLUDED.provenance,
    state = EXCLUDED.state, version = EXCLUDED.version, digest = EXCLUDED.digest,
    forked_from_digest = EXCLUDED.forked_from_digest,
    created_at = EXCLUDED.created_at, search_text = EXCLUDED.search_text"""

#: The seed repeated once the triggers exist, replaying a write committed meanwhile.
_CATCH_UP = (
    _MEMBER.format(where="true")
    + "ON CONFLICT (dataset_id, ordinal) DO UPDATE SET"
    + _MEMBER_UPDATE
)

_INSERT_MEMBER = (
    """
CREATE FUNCTION upsert_canonical_task_members(target uuid) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    {insert}
    ON CONFLICT (dataset_id, ordinal) DO UPDATE SET"""
    + _MEMBER_UPDATE
    + """;
END;
$$;
"""
)

_TRIGGERS = """
CREATE FUNCTION refresh_member_for_task() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        PERFORM upsert_canonical_task_members(OLD.task_id);
    ELSE
        PERFORM upsert_canonical_task_members(NEW.task_id);
    END IF;
    RETURN NULL;
END;
$$;
CREATE FUNCTION refresh_member_from_membership() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        DELETE FROM canonical_dataset_task_members
            WHERE dataset_id = OLD.dataset_id AND ordinal = OLD.ordinal;
        RETURN NULL;
    END IF;
    IF TG_OP = 'UPDATE'
        AND (OLD.dataset_id, OLD.ordinal) IS DISTINCT FROM (NEW.dataset_id, NEW.ordinal) THEN
        DELETE FROM canonical_dataset_task_members
            WHERE dataset_id = OLD.dataset_id AND ordinal = OLD.ordinal;
    END IF;
    PERFORM upsert_canonical_task_members(NEW.task_id);
    RETURN NULL;
END;
$$;
CREATE TRIGGER canonical_member_after_task AFTER UPDATE OF
    org, name, title, domain, category, difficulty, tags, app_slugs, visibility,
    provenance, state, version, digest, forked_from_digest ON tasks
    FOR EACH ROW EXECUTE FUNCTION refresh_member_for_task();
CREATE TRIGGER canonical_member_after_taxonomy AFTER INSERT OR UPDATE OR DELETE
    ON task_taxonomy_assignments
    FOR EACH ROW EXECUTE FUNCTION refresh_member_for_task();
CREATE TRIGGER canonical_member_after_membership AFTER INSERT OR UPDATE OR DELETE
    ON canonical_dataset_tasks
    FOR EACH ROW EXECUTE FUNCTION refresh_member_from_membership();
"""


def upgrade() -> None:
    """Create and seed the public member projection, then keep it current."""
    op.create_table(
        "canonical_dataset_task_members",
        sa.Column("dataset_id", sa.Uuid(), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=False),
        sa.Column("task_digest", sa.Text(), nullable=False),
        sa.Column("org", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("domain", sa.Text(), nullable=True),
        sa.Column("category", sa.Text(), nullable=True),
        sa.Column("difficulty", sa.Text(), nullable=True),
        sa.Column("tags", JSONB(), nullable=False),
        sa.Column("app_slugs", JSONB(), nullable=False),
        sa.Column("primary_domain_key", sa.Text(), nullable=True),
        sa.Column("primary_capability_key", sa.Text(), nullable=True),
        sa.Column("visibility", sa.Text(), nullable=False),
        sa.Column("provenance", sa.Text(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("digest", sa.Text(), nullable=False),
        sa.Column("forked_from_digest", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("search_text", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(
            ["dataset_id"],
            ["canonical_dataset_publications.dataset_id"],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("dataset_id", "ordinal"),
    )
    op.create_index(
        "ix_canonical_task_members_task",
        "canonical_dataset_task_members",
        ["task_id"],
    )
    op.execute(_MEMBER.format(where="true"))
    op.execute(_INSERT_MEMBER.format(insert=_REFRESH_TASK))
    op.execute(_TRIGGERS)
    op.execute(_CATCH_UP)


def downgrade() -> None:
    """Drop the member projection and its triggers."""
    op.execute(
        "DROP TRIGGER IF EXISTS canonical_member_after_membership "
        "ON canonical_dataset_tasks"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS canonical_member_after_taxonomy "
        "ON task_taxonomy_assignments"
    )
    op.execute("DROP TRIGGER IF EXISTS canonical_member_after_task ON tasks")
    op.execute("DROP FUNCTION IF EXISTS refresh_member_from_membership()")
    op.execute("DROP FUNCTION IF EXISTS refresh_member_for_task()")
    op.execute("DROP FUNCTION IF EXISTS upsert_canonical_task_members(uuid)")
    op.drop_index(
        "ix_canonical_task_members_task", table_name="canonical_dataset_task_members"
    )
    op.drop_table("canonical_dataset_task_members")
