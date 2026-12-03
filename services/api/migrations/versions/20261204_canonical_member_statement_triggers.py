"""Refresh the canonical member projection once per source statement.

Revision ID: e4f5a6b7c8d9
"""

from collections.abc import Sequence

from alembic import op

revision: str = "e4f5a6b7c8d9"
down_revision: str | Sequence[str] | None = "a7c4e9b2d108"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: The member rows the changed tasks currently have; the same fields the row
#: trigger wrote, selected for every affected task in one statement.
_INSERT = """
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
WHERE m.task_id = ANY(targets)
ORDER BY m.dataset_id, m.ordinal
ON CONFLICT (dataset_id, ordinal) DO UPDATE SET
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
    created_at = EXCLUDED.created_at, search_text = EXCLUDED.search_text
"""

_INSERT_ONE = _INSERT.replace("m.task_id = ANY(targets)", "m.task_id = target")
_UPSERT = f"""
CREATE OR REPLACE FUNCTION upsert_canonical_task_members(target uuid) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    {_INSERT_ONE};
END;
$$;
"""

_REFRESH = f"""
CREATE OR REPLACE FUNCTION refresh_member_tasks(
    targets uuid[], prune boolean DEFAULT true
) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    IF targets IS NULL OR cardinality(targets) = 0 THEN
        RETURN;
    END IF;
    IF prune THEN
        DELETE FROM canonical_dataset_task_members m
            WHERE m.task_id = ANY(targets)
              AND NOT EXISTS (
                  SELECT 1 FROM canonical_dataset_tasks c
                  WHERE c.dataset_id = m.dataset_id
                    AND c.ordinal = m.ordinal
                    AND c.task_id = m.task_id);
    END IF;
    {_INSERT};
END;
$$;
"""

_STATEMENT = """
CREATE FUNCTION refresh_member_tasks_new() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE targets uuid[];
BEGIN
    SELECT array_agg(DISTINCT task_id) INTO targets FROM new_rows;
    PERFORM refresh_member_tasks(targets, false);
    RETURN NULL;
END;
$$;
CREATE FUNCTION refresh_member_tasks_old() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE targets uuid[];
BEGIN
    SELECT array_agg(DISTINCT task_id) INTO targets FROM old_rows;
    PERFORM refresh_member_tasks(targets, false);
    RETURN NULL;
END;
$$;
CREATE FUNCTION refresh_member_tasks_changed() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE targets uuid[];
BEGIN
    SELECT array_agg(DISTINCT task_id) INTO targets
    FROM (SELECT task_id FROM new_rows UNION SELECT task_id FROM old_rows) touched;
    PERFORM refresh_member_tasks(targets, false);
    RETURN NULL;
END;
$$;
CREATE FUNCTION refresh_member_tasks_membership_changed() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE targets uuid[];
BEGIN
    SELECT array_agg(DISTINCT task_id) INTO targets
    FROM (SELECT task_id FROM new_rows UNION SELECT task_id FROM old_rows) touched;
    PERFORM refresh_member_tasks(targets, true);
    RETURN NULL;
END;
$$;
CREATE FUNCTION refresh_member_tasks_membership_old() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE targets uuid[];
BEGIN
    SELECT array_agg(DISTINCT task_id) INTO targets FROM old_rows;
    PERFORM refresh_member_tasks(targets, true);
    RETURN NULL;
END;
$$;
CREATE FUNCTION refresh_member_tasks_task_update() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE targets uuid[];
BEGIN
    SELECT array_agg(DISTINCT n.task_id) INTO targets
    FROM new_rows n JOIN old_rows o USING (task_id)
    WHERE (n.org, n.name, n.title, n.domain, n.category, n.difficulty, n.tags,
           n.app_slugs, n.visibility, n.provenance, n.state, n.version, n.digest,
           n.forked_from_digest)
      IS DISTINCT FROM
          (o.org, o.name, o.title, o.domain, o.category, o.difficulty, o.tags,
           o.app_slugs, o.visibility, o.provenance, o.state, o.version, o.digest,
           o.forked_from_digest);
    PERFORM refresh_member_tasks(targets, false);
    RETURN NULL;
END;
$$;
"""

_ROW_INSERT = """
CREATE OR REPLACE FUNCTION refresh_member_row_insert() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM upsert_canonical_task_members(NEW.task_id);
    RETURN NULL;
END;
$$;
"""

_UP_TRIGGERS = """
CREATE TRIGGER canonical_member_statement_task AFTER UPDATE ON tasks
    REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows
    FOR EACH STATEMENT EXECUTE FUNCTION refresh_member_tasks_task_update();
CREATE TRIGGER canonical_member_statement_taxonomy_insert AFTER INSERT
    ON task_taxonomy_assignments REFERENCING NEW TABLE AS new_rows
    FOR EACH STATEMENT EXECUTE FUNCTION refresh_member_tasks_new();
CREATE TRIGGER canonical_member_statement_taxonomy_update AFTER UPDATE
    ON task_taxonomy_assignments REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows
    FOR EACH STATEMENT EXECUTE FUNCTION refresh_member_tasks_changed();
CREATE TRIGGER canonical_member_statement_taxonomy_delete AFTER DELETE
    ON task_taxonomy_assignments REFERENCING OLD TABLE AS old_rows
    FOR EACH STATEMENT EXECUTE FUNCTION refresh_member_tasks_old();
CREATE TRIGGER canonical_member_membership_insert AFTER INSERT
    ON canonical_dataset_tasks
    FOR EACH ROW EXECUTE FUNCTION refresh_member_row_insert();
CREATE TRIGGER canonical_member_statement_membership_update AFTER UPDATE
    ON canonical_dataset_tasks REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows
    FOR EACH STATEMENT EXECUTE FUNCTION refresh_member_tasks_membership_changed();
CREATE TRIGGER canonical_member_statement_membership_delete AFTER DELETE
    ON canonical_dataset_tasks REFERENCING OLD TABLE AS old_rows
    FOR EACH STATEMENT EXECUTE FUNCTION refresh_member_tasks_membership_old();
"""

#: The v1 row triggers, restored by `downgrade`: the same projection function,
#: one task at a time, with the names the preceding revision created.
_DOWN = f"""
DROP TRIGGER IF EXISTS canonical_member_statement_membership_delete
    ON canonical_dataset_tasks;
DROP TRIGGER IF EXISTS canonical_member_statement_membership_update
    ON canonical_dataset_tasks;
DROP TRIGGER IF EXISTS canonical_member_membership_insert ON canonical_dataset_tasks;
DROP TRIGGER IF EXISTS canonical_member_statement_membership_insert
    ON canonical_dataset_tasks;
DROP TRIGGER IF EXISTS canonical_member_statement_taxonomy_delete
    ON task_taxonomy_assignments;
DROP TRIGGER IF EXISTS canonical_member_statement_taxonomy_update
    ON task_taxonomy_assignments;
DROP TRIGGER IF EXISTS canonical_member_statement_taxonomy_insert
    ON task_taxonomy_assignments;
DROP TRIGGER IF EXISTS canonical_member_statement_task ON tasks;
DROP FUNCTION IF EXISTS refresh_member_row_insert();
DROP FUNCTION IF EXISTS refresh_member_tasks_membership_old();
DROP FUNCTION IF EXISTS refresh_member_tasks_membership_changed();
DROP FUNCTION IF EXISTS refresh_member_tasks_task_update();
DROP FUNCTION IF EXISTS refresh_member_tasks_changed();
DROP FUNCTION IF EXISTS refresh_member_tasks_old();
DROP FUNCTION IF EXISTS refresh_member_tasks_new();

CREATE OR REPLACE FUNCTION upsert_canonical_task_members(target uuid) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    {_INSERT_ONE};
END;
$$;
CREATE OR REPLACE FUNCTION refresh_member_for_task() RETURNS trigger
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
CREATE OR REPLACE FUNCTION refresh_member_from_membership() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' AND (OLD.dataset_id, OLD.ordinal)
        IS DISTINCT FROM (NEW.dataset_id, NEW.ordinal) THEN
        DELETE FROM canonical_dataset_task_members
            WHERE dataset_id = OLD.dataset_id AND ordinal = OLD.ordinal;
    END IF;
    IF TG_OP = 'DELETE' THEN
        DELETE FROM canonical_dataset_task_members
            WHERE dataset_id = OLD.dataset_id AND ordinal = OLD.ordinal;
        RETURN NULL;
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
DROP FUNCTION IF EXISTS refresh_member_tasks(uuid[], boolean);
"""


def upgrade() -> None:
    """Replace the per-row refresh triggers with one statement-level refresh."""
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
    op.execute("DROP FUNCTION IF EXISTS refresh_member_row_insert()")
    op.execute(_REFRESH)
    op.execute(_STATEMENT)
    op.execute(_UPSERT)
    op.execute(_ROW_INSERT)
    op.execute(_UP_TRIGGERS)


def downgrade() -> None:
    """Restore the row-level refresh triggers."""
    op.execute(_DOWN)
