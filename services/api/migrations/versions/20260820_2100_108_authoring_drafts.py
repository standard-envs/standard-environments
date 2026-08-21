"""108: content-addressed authoring drafts and append-only revisions.

Revision ID: 108a1b2c3d4e
Revises: 106a1b2c3d4e
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "108a1b2c3d4e"
down_revision: str | None = "106a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_DIGEST = r"^sha256:[0-9a-f]{64}$"


def upgrade() -> None:
    op.create_table(
        "task_drafts",
        sa.Column(
            "draft_id",
            sa.Uuid(),
            server_default=sa.func.gen_random_uuid(),
            nullable=False,
        ),
        sa.Column("contributor_id", sa.Text(), nullable=False),
        sa.Column("org", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("base_task_id", sa.Uuid(), nullable=True),
        sa.Column("current_revision_id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["base_task_id"], ["tasks.task_id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["contributor_id"], ["users.user_id"], ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("draft_id", name=op.f("pk_task_drafts")),
        sa.UniqueConstraint("base_task_id", name=op.f("uq_task_drafts_base_task_id")),
        sa.UniqueConstraint(
            "draft_id",
            "current_revision_id",
            name=op.f("uq_task_drafts_draft_id_current_revision_id"),
        ),
    )
    op.create_index(
        "ix_task_drafts_contributor_created",
        "task_drafts",
        ["contributor_id", "created_at"],
    )
    op.create_table(
        "draft_revisions",
        sa.Column(
            "revision_id",
            sa.Uuid(),
            server_default=sa.func.gen_random_uuid(),
            nullable=False,
        ),
        sa.Column("draft_id", sa.Uuid(), nullable=False),
        sa.Column("parent_revision_id", sa.Uuid(), nullable=True),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("manifest_digest", sa.Text(), nullable=False),
        sa.Column("harbor_digest", sa.Text(), nullable=False),
        sa.Column("created_by", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            f"manifest_digest ~ '{_DIGEST}'",
            name=op.f("ck_draft_revisions_manifest_digest_format"),
        ),
        sa.CheckConstraint(
            f"harbor_digest ~ '{_DIGEST}'",
            name=op.f("ck_draft_revisions_harbor_digest_format"),
        ),
        sa.CheckConstraint(
            "(sequence = 1 AND parent_revision_id IS NULL) OR "
            "(sequence > 1 AND parent_revision_id IS NOT NULL)",
            name=op.f("ck_draft_revisions_parent_shape"),
        ),
        sa.CheckConstraint(
            "sequence >= 1", name=op.f("ck_draft_revisions_sequence_positive")
        ),
        sa.ForeignKeyConstraint(["created_by"], ["users.user_id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["draft_id"],
            ["task_drafts.draft_id"],
            ondelete="RESTRICT",
            deferrable=True,
            initially="DEFERRED",
        ),
        sa.ForeignKeyConstraint(
            ["draft_id", "parent_revision_id"],
            ["draft_revisions.draft_id", "draft_revisions.revision_id"],
            name="fk_draft_revisions_parent_same_draft",
            ondelete="RESTRICT",
            deferrable=True,
            initially="DEFERRED",
        ),
        sa.PrimaryKeyConstraint("revision_id", name=op.f("pk_draft_revisions")),
        sa.UniqueConstraint(
            "draft_id",
            "revision_id",
            name=op.f("uq_draft_revisions_draft_id_revision_id"),
        ),
        sa.UniqueConstraint(
            "draft_id",
            "sequence",
            name=op.f("uq_draft_revisions_draft_id_sequence"),
        ),
    )
    op.create_index(
        "ix_draft_revisions_draft_created",
        "draft_revisions",
        ["draft_id", "created_at"],
    )
    op.create_foreign_key(
        "fk_task_drafts_current_revision_same_draft",
        "task_drafts",
        "draft_revisions",
        ["draft_id", "current_revision_id"],
        ["draft_id", "revision_id"],
        ondelete="RESTRICT",
        deferrable=True,
        initially="DEFERRED",
    )
    op.execute(
        "CREATE FUNCTION reject_draft_revision_mutation() RETURNS trigger "
        "LANGUAGE plpgsql AS $$ BEGIN "
        "RAISE EXCEPTION 'draft revisions are append-only'; END; $$"
    )
    op.execute(
        "CREATE TRIGGER trg_draft_revisions_append_only "
        "BEFORE UPDATE OR DELETE ON draft_revisions FOR EACH ROW "
        "EXECUTE FUNCTION reject_draft_revision_mutation()"
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER trg_draft_revisions_append_only ON draft_revisions")
    op.execute("DROP FUNCTION reject_draft_revision_mutation()")
    op.drop_constraint(
        "fk_task_drafts_current_revision_same_draft", "task_drafts", type_="foreignkey"
    )
    op.drop_index("ix_draft_revisions_draft_created", table_name="draft_revisions")
    op.drop_table("draft_revisions")
    op.drop_index("ix_task_drafts_contributor_created", table_name="task_drafts")
    op.drop_table("task_drafts")
