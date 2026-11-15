"""Store each publication's facet pairs; catalog writes mark the ones they change.
Revision ID: b5e81d0c4a37. Revises: e9cb8dc66a24."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b5e81d0c4a37"
down_revision: str | None = "e9cb8dc66a24"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: A writer adds no mark where an unlocked one names the publication and locks it so
#: rebuilds skip it; two first writers each add one, a rebuild deletes both; none wait.
_MARK = """
CREATE FUNCTION mark_benchmark_facets_stale(dataset_ids uuid[]) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    IF cardinality(dataset_ids) > 0 THEN
        INSERT INTO benchmark_facet_stale (dataset_id)
        SELECT DISTINCT marked FROM unnest(dataset_ids) AS marked
        WHERE NOT EXISTS (
            SELECT 1 FROM benchmark_facet_stale
            WHERE dataset_id = marked
            FOR KEY SHARE SKIP LOCKED
        );
        PERFORM pg_notify('site_counts', '');
    END IF;
END;
$$;

CREATE FUNCTION mark_task_benchmark_facets_stale(task_ids uuid[]) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM mark_benchmark_facets_stale(ARRAY(
        SELECT DISTINCT dataset_id FROM canonical_dataset_tasks
        WHERE task_id = ANY(task_ids)
    ));
END;
$$;

CREATE FUNCTION mark_member_facets_stale() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        PERFORM mark_benchmark_facets_stale(ARRAY(SELECT dataset_id FROM new_rows));
    ELSIF TG_OP = 'DELETE' THEN
        PERFORM mark_benchmark_facets_stale(ARRAY(SELECT dataset_id FROM old_rows));
    ELSIF TG_OP = 'UPDATE' THEN
        PERFORM mark_benchmark_facets_stale(ARRAY(
            SELECT dataset_id FROM old_rows UNION SELECT dataset_id FROM new_rows
        ));
    ELSE
        PERFORM mark_benchmark_facets_stale(ARRAY(
            SELECT DISTINCT dataset_id FROM benchmark_facet_pairs
        ));
    END IF;
    RETURN NULL;
END;
$$;

CREATE FUNCTION mark_assignment_facets_stale() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        PERFORM mark_task_benchmark_facets_stale(ARRAY(SELECT task_id FROM new_rows));
    ELSIF TG_OP = 'DELETE' THEN
        PERFORM mark_task_benchmark_facets_stale(ARRAY(SELECT task_id FROM old_rows));
    ELSIF TG_OP = 'UPDATE' THEN
        PERFORM mark_task_benchmark_facets_stale(ARRAY(
            SELECT task_id FROM old_rows UNION SELECT task_id FROM new_rows
        ));
    ELSE
        PERFORM mark_benchmark_facets_stale(ARRAY(
            SELECT DISTINCT dataset_id FROM benchmark_facet_pairs
        ));
    END IF;
    RETURN NULL;
END;
$$;

CREATE FUNCTION mark_task_facets_stale() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM mark_task_benchmark_facets_stale(ARRAY[NEW.task_id]);
    RETURN NULL;
END;
$$;
"""

#: Transition tables allow one event and no column list per trigger, so each event gets
#: its own; the pairs hold benchmark members only, hence the tasks' visibility test.
_TRIGGERS = """
CREATE TRIGGER benchmark_facets_members_insert AFTER INSERT ON canonical_dataset_tasks
    REFERENCING NEW TABLE AS new_rows
    FOR EACH STATEMENT EXECUTE FUNCTION mark_member_facets_stale();
CREATE TRIGGER benchmark_facets_members_delete AFTER DELETE ON canonical_dataset_tasks
    REFERENCING OLD TABLE AS old_rows
    FOR EACH STATEMENT EXECUTE FUNCTION mark_member_facets_stale();
CREATE TRIGGER benchmark_facets_members_update AFTER UPDATE ON canonical_dataset_tasks
    REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows
    FOR EACH STATEMENT EXECUTE FUNCTION mark_member_facets_stale();
CREATE TRIGGER benchmark_facets_members_truncate
    AFTER TRUNCATE ON canonical_dataset_tasks
    FOR EACH STATEMENT EXECUTE FUNCTION mark_member_facets_stale();
CREATE TRIGGER benchmark_facets_assignments_insert
    AFTER INSERT ON task_taxonomy_assignments
    REFERENCING NEW TABLE AS new_rows
    FOR EACH STATEMENT EXECUTE FUNCTION mark_assignment_facets_stale();
CREATE TRIGGER benchmark_facets_assignments_delete
    AFTER DELETE ON task_taxonomy_assignments
    REFERENCING OLD TABLE AS old_rows
    FOR EACH STATEMENT EXECUTE FUNCTION mark_assignment_facets_stale();
CREATE TRIGGER benchmark_facets_assignments_update
    AFTER UPDATE ON task_taxonomy_assignments
    REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows
    FOR EACH STATEMENT EXECUTE FUNCTION mark_assignment_facets_stale();
CREATE TRIGGER benchmark_facets_assignments_truncate
    AFTER TRUNCATE ON task_taxonomy_assignments
    FOR EACH STATEMENT EXECUTE FUNCTION mark_assignment_facets_stale();
-- Review: a row trigger stands, as the site-count and search triggers on tasks are. A
-- statement one takes no column list with transition tables, so every task UPDATE would
-- copy its rows; a 3000-task relabel ran 229-341 ms with this trigger and 257-317 ms
-- without (2026-11-14), and leaves one mark per publication.
CREATE TRIGGER benchmark_facets_task_labels
    AFTER UPDATE OF domain, category, visibility ON tasks
    FOR EACH ROW WHEN (
        OLD.domain IS DISTINCT FROM NEW.domain
        OR OLD.category IS DISTINCT FROM NEW.category
        OR (OLD.visibility = 'benchmark')
            IS DISTINCT FROM (NEW.visibility = 'benchmark')
    )
    EXECUTE FUNCTION mark_task_facets_stale();
"""

_TRIGGER_NAMES = (
    ("benchmark_facets_members_insert", "canonical_dataset_tasks"),
    ("benchmark_facets_members_delete", "canonical_dataset_tasks"),
    ("benchmark_facets_members_update", "canonical_dataset_tasks"),
    ("benchmark_facets_members_truncate", "canonical_dataset_tasks"),
    ("benchmark_facets_assignments_insert", "task_taxonomy_assignments"),
    ("benchmark_facets_assignments_delete", "task_taxonomy_assignments"),
    ("benchmark_facets_assignments_update", "task_taxonomy_assignments"),
    ("benchmark_facets_assignments_truncate", "task_taxonomy_assignments"),
    ("benchmark_facets_task_labels", "tasks"),
)

_FUNCTIONS = (
    "mark_task_facets_stale()",
    "mark_assignment_facets_stale()",
    "mark_member_facets_stale()",
    "mark_task_benchmark_facets_stale(uuid[])",
    "mark_benchmark_facets_stale(uuid[])",
)


def upgrade() -> None:
    """Add the pairs, the marks and the build stamp; the API's first pass builds all."""
    op.create_table(
        "benchmark_facet_pairs",
        sa.Column(
            "pair_id",
            sa.BigInteger,
            sa.Identity(always=True),
            primary_key=True,
        ),
        sa.Column(
            "dataset_id",
            sa.Uuid,
            sa.ForeignKey(
                "canonical_dataset_publications.dataset_id", ondelete="CASCADE"
            ),
            nullable=False,
        ),
        sa.Column("domain_key", sa.Text),
        sa.Column("domain_label", sa.Text),
        sa.Column("capability_key", sa.Text),
        sa.Column("capability_label", sa.Text),
    )
    op.create_index(
        "uq_benchmark_facet_pairs",
        "benchmark_facet_pairs",
        [
            "dataset_id",
            "domain_key",
            "domain_label",
            "capability_key",
            "capability_label",
        ],
        unique=True,
        postgresql_nulls_not_distinct=True,
    )
    op.create_table(
        "benchmark_facet_stale",
        sa.Column(
            "mark_id",
            sa.BigInteger,
            sa.Identity(always=True),
            primary_key=True,
        ),
        sa.Column("dataset_id", sa.Uuid, nullable=False),
    )
    op.create_index(
        "ix_benchmark_facet_stale_dataset_id", "benchmark_facet_stale", ["dataset_id"]
    )
    op.execute(_MARK)
    op.execute(_TRIGGERS)
    # Last, so the lock that blocks readers of site_counts is held only until commit.
    op.add_column("site_counts", sa.Column("facets_taxonomy_version", sa.Text))


def downgrade() -> None:
    """Drop the triggers, their functions, the build stamp and both tables."""
    for name, table in _TRIGGER_NAMES:
        op.execute(f"DROP TRIGGER {name} ON {table}")
    for function in _FUNCTIONS:
        op.execute(f"DROP FUNCTION {function}")
    op.drop_column("site_counts", "facets_taxonomy_version")
    op.drop_table("benchmark_facet_stale")
    op.drop_table("benchmark_facet_pairs")
