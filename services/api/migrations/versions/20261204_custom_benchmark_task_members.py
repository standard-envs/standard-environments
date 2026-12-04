"""Publish custom benchmark members and their visible task metadata (STA-211).

Revision ID: b8c3d5e7f901
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "b8c3d5e7f901"
down_revision: str | Sequence[str] | None = "df449a680077"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: The member row's published columns: pinned membership plus task display metadata.
_MEMBER_SELECT = """
INSERT INTO custom_benchmark_task_members (
    benchmark_id, ordinal, task_id, task_digest, contributor_id, org, name, title,
    domain, category, difficulty, tags, app_slugs, primary_domain_key,
    primary_capability_key, visibility, provenance, state, version, digest,
    forked_from_digest, created_at
)
SELECT m.benchmark_id, m.ordinal, m.task_id, m.task_digest, t.contributor_id, t.org,
    t.name, t.title, t.domain, t.category, t.difficulty, to_jsonb(t.tags),
    to_jsonb(t.app_slugs),
    (SELECT a.term_key FROM task_taxonomy_assignments a
        WHERE a.task_id = t.task_id AND a.axis = 'domain' AND a.is_primary
        ORDER BY a.taxonomy_version DESC LIMIT 1),
    (SELECT a.term_key FROM task_taxonomy_assignments a
        WHERE a.task_id = t.task_id AND a.axis = 'capability' AND a.is_primary
        ORDER BY a.taxonomy_version DESC LIMIT 1),
    t.visibility::text, t.provenance::text, t.state::text, t.version, t.digest,
    t.forked_from_digest, t.created_at
FROM custom_benchmark_tasks m
JOIN tasks t ON t.task_id = m.task_id AND t.digest = m.task_digest
WHERE {where}
ORDER BY m.benchmark_id, m.ordinal
"""

_UPSERT_MEMBERS = (
    _MEMBER_SELECT.format(where="m.task_id = ANY(targets)")
    + """ON CONFLICT (benchmark_id, ordinal) DO UPDATE SET
    task_id = EXCLUDED.task_id, task_digest = EXCLUDED.task_digest,
    contributor_id = EXCLUDED.contributor_id, org = EXCLUDED.org,
    name = EXCLUDED.name, title = EXCLUDED.title, domain = EXCLUDED.domain,
    category = EXCLUDED.category, difficulty = EXCLUDED.difficulty,
    tags = EXCLUDED.tags, app_slugs = EXCLUDED.app_slugs,
    primary_domain_key = EXCLUDED.primary_domain_key,
    primary_capability_key = EXCLUDED.primary_capability_key,
    visibility = EXCLUDED.visibility, provenance = EXCLUDED.provenance,
    state = EXCLUDED.state, version = EXCLUDED.version, digest = EXCLUDED.digest,
    forked_from_digest = EXCLUDED.forked_from_digest,
    created_at = EXCLUDED.created_at"""
)

_REFRESH = f"""
-- Refresh members for targets, locking task_keys (and tasks first when lock_tasks).
CREATE OR REPLACE FUNCTION refresh_custom_benchmark_member_tasks(
    targets uuid[], prune boolean DEFAULT true, lock_tasks boolean DEFAULT false
) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    IF targets IS NULL OR cardinality(targets) = 0 THEN
        RETURN;
    END IF;
    IF lock_tasks THEN
        PERFORM 1 FROM tasks
        WHERE task_id = ANY(targets)
        ORDER BY task_id FOR NO KEY UPDATE;
    END IF;
    PERFORM 1 FROM task_keys
    WHERE task_id = ANY(targets) AND key = 'audience:evidence'
    ORDER BY task_id FOR UPDATE;
    IF prune THEN
        DELETE FROM custom_benchmark_task_members m
            WHERE m.task_id = ANY(targets)
              AND NOT EXISTS (
                  SELECT 1 FROM custom_benchmark_tasks c
                  WHERE c.benchmark_id = m.benchmark_id
                    AND c.ordinal = m.ordinal
                    AND c.task_id = m.task_id
                    AND c.task_digest = m.task_digest);
    END IF;
    {_UPSERT_MEMBERS};
END;
$$;
"""

_STATEMENT_FUNCTIONS = """
-- Project inserted custom_benchmark_tasks rows, serialized on task_keys only.
CREATE FUNCTION refresh_custom_benchmark_members_new() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE targets uuid[];
BEGIN
    SELECT array_agg(DISTINCT task_id) INTO targets FROM new_rows;
    PERFORM refresh_custom_benchmark_member_tasks(
        targets, prune => false, lock_tasks => false
    );
    RETURN NULL;
END;
$$;
-- Refresh taxonomy keys on domain/capability insert, locking tasks first.
CREATE FUNCTION refresh_custom_benchmark_members_taxonomy_new() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE targets uuid[];
BEGIN
    SELECT array_agg(DISTINCT task_id) INTO targets
    FROM new_rows
    WHERE axis IN ('domain', 'capability');
    PERFORM refresh_custom_benchmark_member_tasks(
        targets, prune => false, lock_tasks => true
    );
    RETURN NULL;
END;
$$;
-- Refresh taxonomy keys on domain/capability delete, locking tasks first.
CREATE FUNCTION refresh_custom_benchmark_members_taxonomy_old() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE targets uuid[];
BEGIN
    SELECT array_agg(DISTINCT task_id) INTO targets
    FROM old_rows
    WHERE axis IN ('domain', 'capability');
    PERFORM refresh_custom_benchmark_member_tasks(
        targets, prune => false, lock_tasks => true
    );
    RETURN NULL;
END;
$$;
-- Refresh taxonomy keys on domain/capability update, locking tasks first.
CREATE FUNCTION refresh_custom_benchmark_members_taxonomy_changed() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE targets uuid[];
BEGIN
    SELECT array_agg(DISTINCT task_id) INTO targets
    FROM (
        SELECT task_id FROM new_rows WHERE axis IN ('domain', 'capability')
        UNION
        SELECT task_id FROM old_rows WHERE axis IN ('domain', 'capability')
    ) touched;
    PERFORM refresh_custom_benchmark_member_tasks(
        targets, prune => false, lock_tasks => true
    );
    RETURN NULL;
END;
$$;
-- Prune and upsert members on custom_benchmark_tasks update via task_keys.
CREATE FUNCTION refresh_custom_benchmark_members_membership_changed() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE targets uuid[];
BEGIN
    SELECT array_agg(DISTINCT task_id) INTO targets
    FROM (SELECT task_id FROM new_rows UNION SELECT task_id FROM old_rows) touched;
    PERFORM refresh_custom_benchmark_member_tasks(
        targets, prune => true, lock_tasks => false
    );
    RETURN NULL;
END;
$$;
-- Prune deleted custom_benchmark_tasks ordinals, serialized on task_keys only.
CREATE FUNCTION refresh_custom_benchmark_members_membership_delete() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE targets uuid[];
BEGIN
    SELECT array_agg(DISTINCT task_id) INTO targets FROM old_rows;
    IF targets IS NOT NULL AND cardinality(targets) > 0 THEN
        PERFORM 1 FROM task_keys
        WHERE task_id = ANY(targets) AND key = 'audience:evidence'
        ORDER BY task_id FOR UPDATE;
    END IF;
    DELETE FROM custom_benchmark_task_members m
    USING (SELECT DISTINCT benchmark_id, ordinal FROM old_rows) gone
    WHERE m.benchmark_id = gone.benchmark_id
      AND m.ordinal = gone.ordinal
      AND NOT EXISTS (
          SELECT 1 FROM custom_benchmark_tasks c
          WHERE c.benchmark_id = m.benchmark_id
            AND c.ordinal = m.ordinal
      );
    RETURN NULL;
END;
$$;
-- Refresh projected task columns on tasks UPDATE (caller already locks tasks).
CREATE FUNCTION refresh_custom_benchmark_members_task_update() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE targets uuid[];
BEGIN
    SELECT array_agg(DISTINCT n.task_id) INTO targets
    FROM new_rows n JOIN old_rows o USING (task_id)
    WHERE (n.contributor_id, n.org, n.name, n.title, n.domain, n.category,
           n.difficulty, n.tags, n.app_slugs, n.visibility, n.provenance,
           n.state, n.version, n.digest, n.forked_from_digest)
      IS DISTINCT FROM
          (o.contributor_id, o.org, o.name, o.title, o.domain, o.category,
           o.difficulty, o.tags, o.app_slugs, o.visibility, o.provenance,
           o.state, o.version, o.digest, o.forked_from_digest);
    PERFORM refresh_custom_benchmark_member_tasks(
        targets, prune => false, lock_tasks => false
    );
    RETURN NULL;
END;
$$;
"""

_TRIGGERS = """
-- Prefix a_ runs taxonomy triggers before facets/canonical so tasks lock first;
-- prefix z_ runs task/membership triggers after custom_benchmark_keys and task_keys.
CREATE TRIGGER z_custom_benchmark_member_statement_task AFTER UPDATE ON tasks
    REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows
    FOR EACH STATEMENT EXECUTE FUNCTION refresh_custom_benchmark_members_task_update();
CREATE TRIGGER a_custom_benchmark_member_statement_taxonomy_insert AFTER INSERT
    ON task_taxonomy_assignments REFERENCING NEW TABLE AS new_rows
    FOR EACH STATEMENT EXECUTE FUNCTION refresh_custom_benchmark_members_taxonomy_new();
CREATE TRIGGER a_custom_benchmark_member_statement_taxonomy_update AFTER UPDATE
    ON task_taxonomy_assignments REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION refresh_custom_benchmark_members_taxonomy_changed();
CREATE TRIGGER a_custom_benchmark_member_statement_taxonomy_delete AFTER DELETE
    ON task_taxonomy_assignments REFERENCING OLD TABLE AS old_rows
    FOR EACH STATEMENT EXECUTE FUNCTION refresh_custom_benchmark_members_taxonomy_old();
CREATE TRIGGER z_custom_benchmark_member_statement_membership_insert AFTER INSERT
    ON custom_benchmark_tasks REFERENCING NEW TABLE AS new_rows
    FOR EACH STATEMENT EXECUTE FUNCTION refresh_custom_benchmark_members_new();
CREATE TRIGGER z_custom_benchmark_member_statement_membership_update AFTER UPDATE
    ON custom_benchmark_tasks REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION refresh_custom_benchmark_members_membership_changed();
CREATE TRIGGER z_custom_benchmark_member_statement_membership_delete AFTER DELETE
    ON custom_benchmark_tasks REFERENCING OLD TABLE AS old_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION refresh_custom_benchmark_members_membership_delete();
"""


def upgrade() -> None:
    """Create the custom benchmark member projection, install statement triggers,
    and seed existing rows without overwriting concurrent writes."""
    op.create_table(
        "custom_benchmark_task_members",
        sa.Column("benchmark_id", sa.Uuid(), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=False),
        sa.Column("task_digest", sa.Text(), nullable=False),
        sa.Column("contributor_id", sa.Text(), nullable=False),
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
        sa.PrimaryKeyConstraint("benchmark_id", "ordinal"),
    )
    op.create_index(
        "ix_custom_benchmark_task_members_task",
        "custom_benchmark_task_members",
        ["task_id"],
    )
    op.execute(_REFRESH)
    op.execute(_STATEMENT_FUNCTIONS)
    op.execute(_TRIGGERS)
    # Triggers are live before seeding so concurrent commits survive intact.
    op.execute(
        _MEMBER_SELECT.format(where="true")
        + "ON CONFLICT (benchmark_id, ordinal) DO NOTHING"
    )


def downgrade() -> None:
    """Drop the custom benchmark member triggers, functions, index, and table."""
    op.execute(
        "DROP TRIGGER IF EXISTS z_custom_benchmark_member_statement_membership_delete "
        "ON custom_benchmark_tasks"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS z_custom_benchmark_member_statement_membership_update "
        "ON custom_benchmark_tasks"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS z_custom_benchmark_member_statement_membership_insert "
        "ON custom_benchmark_tasks"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS a_custom_benchmark_member_statement_taxonomy_delete "
        "ON task_taxonomy_assignments"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS a_custom_benchmark_member_statement_taxonomy_update "
        "ON task_taxonomy_assignments"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS a_custom_benchmark_member_statement_taxonomy_insert "
        "ON task_taxonomy_assignments"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS z_custom_benchmark_member_statement_task ON tasks"
    )
    op.execute("DROP FUNCTION IF EXISTS refresh_custom_benchmark_members_task_update()")
    op.execute(
        "DROP FUNCTION IF EXISTS refresh_custom_benchmark_members_membership_delete()"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS refresh_custom_benchmark_members_membership_changed()"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS refresh_custom_benchmark_members_taxonomy_changed()"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS refresh_custom_benchmark_members_taxonomy_old()"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS refresh_custom_benchmark_members_taxonomy_new()"
    )
    op.execute("DROP FUNCTION IF EXISTS refresh_custom_benchmark_members_new()")
    op.execute(
        "DROP FUNCTION IF EXISTS "
        "refresh_custom_benchmark_member_tasks(uuid[], boolean, boolean)"
    )
    op.drop_index(
        "ix_custom_benchmark_task_members_task",
        table_name="custom_benchmark_task_members",
    )
    op.drop_table("custom_benchmark_task_members")
