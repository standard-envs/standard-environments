"""Store per-key viewer-only facet member counts for Zero Library facets.

Revision ID: b4e9c1a7f206. Revises: b6d41f9c27ae.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b4e9c1a7f206"
down_revision: str | Sequence[str] | None = "b6d41f9c27ae"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Bounded lock wait matching `MIGRATION_LOCK_TIMEOUT_SECONDS` (2 s).
_LOCK_TIMEOUT_SQL = "SET LOCAL lock_timeout = '2s'"

_MARK_VIEWER_ONLY = """
CREATE OR REPLACE FUNCTION mark_viewer_only_facets_stale(dataset_ids uuid[])
RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    IF cardinality(dataset_ids) > 0 THEN
        INSERT INTO benchmark_facet_viewer_only_stale (dataset_id)
        SELECT DISTINCT marked FROM unnest(dataset_ids) AS marked
        WHERE NOT EXISTS (
            SELECT 1 FROM benchmark_facet_viewer_only_stale
            WHERE dataset_id = marked
            FOR KEY SHARE SKIP LOCKED
        );
        PERFORM pg_notify('site_counts', '');
    END IF;
END;
$$;
"""

_MARK_ALL = """
CREATE OR REPLACE FUNCTION mark_benchmark_facets_stale(dataset_ids uuid[]) RETURNS void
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
        INSERT INTO benchmark_facet_count_stale (dataset_id)
        SELECT DISTINCT marked FROM unnest(dataset_ids) AS marked
        WHERE NOT EXISTS (
            SELECT 1 FROM benchmark_facet_count_stale
            WHERE dataset_id = marked
            FOR KEY SHARE SKIP LOCKED
        );
        INSERT INTO benchmark_facet_viewer_only_stale (dataset_id)
        SELECT DISTINCT marked FROM unnest(dataset_ids) AS marked
        WHERE NOT EXISTS (
            SELECT 1 FROM benchmark_facet_viewer_only_stale
            WHERE dataset_id = marked
            FOR KEY SHARE SKIP LOCKED
        );
        PERFORM pg_notify('site_counts', '');
    END IF;
END;
$$;
"""

_MARK_BOTH = """
CREATE OR REPLACE FUNCTION mark_benchmark_facets_stale(dataset_ids uuid[]) RETURNS void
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
        INSERT INTO benchmark_facet_count_stale (dataset_id)
        SELECT DISTINCT marked FROM unnest(dataset_ids) AS marked
        WHERE NOT EXISTS (
            SELECT 1 FROM benchmark_facet_count_stale
            WHERE dataset_id = marked
            FOR KEY SHARE SKIP LOCKED
        );
        PERFORM pg_notify('site_counts', '');
    END IF;
END;
$$;
"""

_MEMBER_STALE_ALL = """
CREATE OR REPLACE FUNCTION mark_member_facets_stale() RETURNS trigger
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
            UNION
            SELECT DISTINCT dataset_id FROM benchmark_facet_counts
            UNION
            SELECT DISTINCT dataset_id FROM benchmark_facet_viewer_only_counts
        ));
    END IF;
    RETURN NULL;
END;
$$;
"""

_MEMBER_STALE_PREVIOUS = """
CREATE OR REPLACE FUNCTION mark_member_facets_stale() RETURNS trigger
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
"""

_VIEWER_ONLY_FUNCTIONS = """
CREATE OR REPLACE FUNCTION mark_publication_viewer_only_facets_stale() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM mark_viewer_only_facets_stale(ARRAY(
        SELECT n.dataset_id
        FROM new_rows n
        JOIN old_rows o ON o.dataset_id = n.dataset_id
        WHERE n.is_current IS DISTINCT FROM o.is_current
    ));
    RETURN NULL;
END;
$$;

-- Review note (2026-12-06, STA-465): `fk_canonical_dataset_task_exact` is ON DELETE
-- RESTRICT, so a pinned task cannot be deleted while in `canonical_dataset_tasks`;
-- membership delete already marks via `benchmark_facets_members_delete`. On ge-dev-pg,
-- EXPLAIN drives `uq_tasks_task_id_digest` (cost 25.65), filtering benchmark tasks.
CREATE OR REPLACE FUNCTION mark_task_keys_viewer_only_facets_stale() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE touched uuid[];
BEGIN
    IF TG_OP = 'TRUNCATE' THEN
        PERFORM mark_viewer_only_facets_stale(ARRAY(
            SELECT DISTINCT dataset_id FROM benchmark_facet_viewer_only_counts
        ));
        RETURN NULL;
    ELSIF TG_OP = 'INSERT' THEN
        SELECT array_agg(DISTINCT task_id) INTO touched FROM new_rows;
    ELSIF TG_OP = 'DELETE' THEN
        SELECT array_agg(DISTINCT task_id) INTO touched FROM old_rows;
    ELSE
        SELECT array_agg(DISTINCT task_id) INTO touched
        FROM (
            SELECT task_id FROM old_rows
            UNION
            SELECT task_id FROM new_rows
        ) touched_tasks;
    END IF;
    IF touched IS NOT NULL AND cardinality(touched) > 0 THEN
        PERFORM mark_viewer_only_facets_stale(ARRAY(
            SELECT DISTINCT m.dataset_id
            FROM tasks t
            JOIN canonical_dataset_tasks m
              ON m.task_id = t.task_id AND m.task_digest = t.digest
            JOIN canonical_dataset_publications p
              ON p.dataset_id = m.dataset_id AND p.is_current
            WHERE t.task_id = ANY(touched)
              AND t.visibility <> 'benchmark'
        ));
    END IF;
    RETURN NULL;
END;
$$;
"""

_VIEWER_ONLY_TRIGGERS = """
CREATE TRIGGER benchmark_facets_publications_current_update
    AFTER UPDATE ON canonical_dataset_publications
    REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows
    FOR EACH STATEMENT EXECUTE FUNCTION mark_publication_viewer_only_facets_stale();
CREATE TRIGGER benchmark_facets_task_keys_insert
    AFTER INSERT ON task_keys
    REFERENCING NEW TABLE AS new_rows
    FOR EACH STATEMENT EXECUTE FUNCTION mark_task_keys_viewer_only_facets_stale();
CREATE TRIGGER benchmark_facets_task_keys_update
    AFTER UPDATE ON task_keys
    REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows
    FOR EACH STATEMENT EXECUTE FUNCTION mark_task_keys_viewer_only_facets_stale();
CREATE TRIGGER benchmark_facets_task_keys_delete
    AFTER DELETE ON task_keys
    REFERENCING OLD TABLE AS old_rows
    FOR EACH STATEMENT EXECUTE FUNCTION mark_task_keys_viewer_only_facets_stale();
CREATE TRIGGER benchmark_facets_task_keys_truncate
    AFTER TRUNCATE ON task_keys
    FOR EACH STATEMENT EXECUTE FUNCTION mark_task_keys_viewer_only_facets_stale();
"""

_DROP_VIEWER_ONLY_TRIGGERS = """
DROP TRIGGER IF EXISTS benchmark_facets_task_keys_truncate ON task_keys;
DROP TRIGGER IF EXISTS benchmark_facets_task_keys_delete ON task_keys;
DROP TRIGGER IF EXISTS benchmark_facets_task_keys_update ON task_keys;
DROP TRIGGER IF EXISTS benchmark_facets_task_keys_insert ON task_keys;
DROP TRIGGER IF EXISTS benchmark_facets_publications_current_update
    ON canonical_dataset_publications;
"""

_DROP_VIEWER_ONLY_FUNCTIONS = """
DROP FUNCTION IF EXISTS mark_task_keys_viewer_only_facets_stale();
DROP FUNCTION IF EXISTS mark_publication_viewer_only_facets_stale();
DROP FUNCTION IF EXISTS mark_viewer_only_facets_stale(uuid[]);
"""


def upgrade() -> None:
    """Create viewer-only facet count/stale tables, triggers, and readiness flag."""
    op.create_table(
        "benchmark_facet_viewer_only_counts",
        sa.Column("key", sa.Text, primary_key=True),
        sa.Column(
            "dataset_id",
            sa.Uuid,
            sa.ForeignKey(
                "canonical_dataset_publications.dataset_id", ondelete="CASCADE"
            ),
            primary_key=True,
        ),
        sa.Column("member_count", sa.Integer, nullable=False),
        sa.CheckConstraint("member_count > 0", name="member_count_positive"),
    )
    op.create_index(
        "ix_benchmark_facet_viewer_only_counts_dataset_id",
        "benchmark_facet_viewer_only_counts",
        ["dataset_id"],
    )
    op.create_table(
        "benchmark_facet_viewer_only_stale",
        sa.Column(
            "mark_id",
            sa.BigInteger,
            sa.Identity(always=True),
            primary_key=True,
        ),
        sa.Column("dataset_id", sa.Uuid, nullable=False),
    )
    op.create_index(
        "ix_benchmark_facet_viewer_only_stale_dataset_id",
        "benchmark_facet_viewer_only_stale",
        ["dataset_id"],
    )
    # bounded: DDL only; defines trigger helper functions and touches no rows.
    op.execute(_MARK_VIEWER_ONLY)
    # bounded: DDL only; updates `mark_benchmark_facets_stale` and touches no rows.
    op.execute(_MARK_ALL)
    # bounded: DDL only; updates `mark_member_facets_stale` and touches no rows.
    op.execute(_MEMBER_STALE_ALL)
    # bounded: DDL only; defines publication/task_keys trigger functions, no rows.
    op.execute(_VIEWER_ONLY_FUNCTIONS)
    # bounded: sets session-local lock_timeout before CREATE TRIGGER on hot tables.
    op.execute(_LOCK_TIMEOUT_SQL)
    # bounded: DDL only; installs statement triggers on publications and task_keys.
    op.execute(_VIEWER_ONLY_TRIGGERS)
    # Last, so the lock blocking readers of `site_counts` is held only until commit.
    op.add_column(
        "site_counts",
        sa.Column(
            "viewer_only_facet_counts_ready",
            sa.Boolean,
            nullable=False,
            server_default=sa.false(),
        ),
    )
    # bounded: emits one LISTEN/NOTIFY wake on `site_counts`; touches no rows.
    op.execute("SELECT pg_notify('site_counts', '')")


def downgrade() -> None:
    """Drop viewer-only facet tables, triggers, and readiness flag transactionally."""
    # bounded: sets session-local lock_timeout before DROP TRIGGER on hot tables.
    op.execute(_LOCK_TIMEOUT_SQL)
    # bounded: DDL only; drops viewer-only facet statement triggers.
    op.execute(_DROP_VIEWER_ONLY_TRIGGERS)
    # bounded: DDL only; restores prior `mark_member_facets_stale`.
    op.execute(_MEMBER_STALE_PREVIOUS)
    # bounded: DDL only; restores pair+count `mark_benchmark_facets_stale`.
    op.execute(_MARK_BOTH)
    # bounded: DDL only; drops viewer-only facet helper functions.
    op.execute(_DROP_VIEWER_ONLY_FUNCTIONS)
    op.drop_column("site_counts", "viewer_only_facet_counts_ready")
    op.drop_table("benchmark_facet_viewer_only_stale")
    op.drop_table("benchmark_facet_viewer_only_counts")
