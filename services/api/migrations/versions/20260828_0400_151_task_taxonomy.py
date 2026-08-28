"""151: add independent dynamic task taxonomy.

Revision ID: 151a1b2c3d4e
Revises: 150a1b2c3d4e
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "151a1b2c3d4e"
down_revision: str | None = "150a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

KIND_CHECK = "kind IN ('domain','category')"


def upgrade() -> None:
    op.alter_column("tasks", "domain", nullable=True)
    op.add_column("tasks", sa.Column("category", sa.Text()))
    op.create_index("ix_tasks_category_state", "tasks", ["category", "state"])
    op.execute(
        "UPDATE tasks SET domain = NULL WHERE lower(trim(domain)) = 'uncategorized'"
    )

    op.create_table(
        "task_taxonomy_terms",
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("normalized_key", sa.Text(), nullable=False),
        sa.Column("canonical_label", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint("kind", "normalized_key"),
        sa.UniqueConstraint("kind", "canonical_label", name="uq_taxonomy_label"),
        sa.CheckConstraint(KIND_CHECK, name="kind_closed"),
        sa.CheckConstraint(
            "length(normalized_key) > 0 AND length(canonical_label) > 0",
            name="text_nonempty",
        ),
    )
    op.create_table(
        "task_taxonomy_aliases",
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("normalized_alias", sa.Text(), nullable=False),
        sa.Column("canonical_key", sa.Text(), nullable=False),
        sa.Column(
            "created_by",
            sa.Text(),
            sa.ForeignKey("users.user_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint("kind", "normalized_alias"),
        sa.ForeignKeyConstraint(
            ("kind", "canonical_key"),
            ("task_taxonomy_terms.kind", "task_taxonomy_terms.normalized_key"),
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(KIND_CHECK, name="kind_closed"),
    )
    op.create_table(
        "task_taxonomy_suggestions",
        sa.Column(
            "suggestion_id",
            sa.Uuid(),
            primary_key=True,
            server_default=sa.func.gen_random_uuid(),
        ),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("catalog_dataset_id", sa.Text(), nullable=False),
        sa.Column("source_task_id", sa.Text(), nullable=False),
        sa.Column("raw_value", sa.Text(), nullable=False),
        sa.Column("normalized_value", sa.Text(), nullable=False),
        sa.Column("proposed_key", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.ForeignKeyConstraint(
            ("kind", "proposed_key"),
            ("task_taxonomy_terms.kind", "task_taxonomy_terms.normalized_key"),
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "kind",
            "catalog_dataset_id",
            "source_task_id",
            "normalized_value",
            "proposed_key",
            name="uq_taxonomy_suggestion",
        ),
        sa.CheckConstraint(KIND_CHECK, name="kind_closed"),
    )
    op.execute(
        "UPDATE canonical_dataset_publications SET source_published_at = CASE name "
        "WHEN 'apex-agents/apex-agents' "
        "THEN TIMESTAMPTZ '2026-01-14 15:14:34+00' "
        "WHEN 'gair/agencybench' "
        "THEN TIMESTAMPTZ '2026-01-19 10:43:31+00' END "
        "WHERE source_published_at IS NULL AND name IN "
        "('apex-agents/apex-agents','gair/agencybench')"
    )


def downgrade() -> None:
    op.drop_table("task_taxonomy_suggestions")
    op.drop_table("task_taxonomy_aliases")
    op.drop_table("task_taxonomy_terms")
    op.drop_index("ix_tasks_category_state", table_name="tasks")
    op.drop_column("tasks", "category")
    op.execute("UPDATE tasks SET domain = 'uncategorized' WHERE domain IS NULL")
    op.alter_column("tasks", "domain", nullable=False)
