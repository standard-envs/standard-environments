"""composed images -- the build spec, its selection, and R32's both-conditions rule

Ticket 018 (D16, SPEC 5.3e/5.3f, 8.4c). A task's agent image is now a function of
its MCP selection rather than a hand-written Dockerfile, and these two tables are
the selection as data.

`image_build_specs.spec_digest` is the identity *and* the cache key: the sha256 of
a canonical serialization of the selection (see `services/image_spec.py`), with
`tag` derived from it. Two contributors choosing the same MCPs on the same base
resolve to the same digest and the second build is a lookup rather than a
rebuild. Without that, image count grows with task count -- ticket 005's storage
mistake one layer up.

**`system_packages` is a `text[]` and the MCP selection is a child table**, and
the split follows the rule stated at the top of `db/tables/catalog.py`: an
ordered opaque scalar list only ever read back whole is an array, and a value
queried from the other direction is a table. "Which composed images pin this
component at this commit" is what a CVE in a contributor's MCP turns into, and it
is a `WHERE`, not an array scan.

**`is_shareable` is a stored generated column, and that is R32 in the schema.** A
composed image stays private until its author publishes it *and* the submission
clears security review -- both conditions, never either. The review is P3 and
undesigned, so nothing here implements it; what is implemented is that
publication alone cannot make an image shareable, and that no application path,
backfill, or psql session can flip the flag without satisfying both halves.
Generated rather than a plain boolean because the principal's standing
intuition 5 applies exactly: build the switch, not the migration.

**No backfill, and nothing existing changes.** Both tables are new and empty. The
only edge into older schema is `built_image_id -> environment_images.image_id`,
which is `ON DELETE SET NULL` so pruning an image row leaves the spec and its
recorded failure readable rather than cascading them away.

Revision ID: 018a1b2c3d4e
Revises: 010b1c2d3e4f
Create Date: 2026-08-18 06:00:00.000000+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "018a1b2c3d4e"
down_revision: str | None = "013a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BUILD_STATUS_LABELS = ("pending", "built", "failed")
_SOURCE_KIND_LABELS = ("catalog", "git")

#: Created explicitly, then referenced with `create_type=False` in the column.
#: Without that flag `create_table` emits a second CREATE TYPE in the same
#: transaction and the migration fails on a type it just made itself.
_BUILD_STATUS = sa.Enum(*_BUILD_STATUS_LABELS, name="image_build_status")
_BUILD_STATUS_COLUMN = postgresql.ENUM(
    *_BUILD_STATUS_LABELS, name="image_build_status", create_type=False
)
_SOURCE_KIND = sa.Enum(*_SOURCE_KIND_LABELS, name="mcp_source_kind")
_SOURCE_KIND_COLUMN = postgresql.ENUM(
    *_SOURCE_KIND_LABELS, name="mcp_source_kind", create_type=False
)

#: Already created by the initial schema. Referenced, never re-created: a second
#: CREATE TYPE for it would fail the migration, and a second *definition* of it
#: would be the two-lists-of-labels drift `db/base.pg_enum` exists to prevent.
_REVIEW_STATE_COLUMN = postgresql.ENUM(
    name="security_review_state", create_type=False
)

_DIGEST_RE = r"^sha256:[0-9a-f]{64}$"


def upgrade() -> None:
    _BUILD_STATUS.create(op.get_bind(), checkfirst=True)
    _SOURCE_KIND.create(op.get_bind(), checkfirst=True)

    op.create_table(
        "image_build_specs",
        sa.Column(
            "spec_id",
            sa.Uuid(),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("spec_digest", sa.Text(), nullable=False),
        sa.Column("schema_version", sa.Text(), nullable=False),
        sa.Column("base_reference", sa.Text(), nullable=False),
        sa.Column("base_digest", sa.Text(), nullable=True),
        sa.Column("tag", sa.Text(), nullable=False),
        sa.Column(
            "system_packages",
            postgresql.ARRAY(sa.Text()),
            server_default="{}",
            nullable=False,
        ),
        sa.Column("status", _BUILD_STATUS_COLUMN, nullable=False),
        sa.Column("built_image_id", sa.Uuid(), nullable=True),
        sa.Column("build_error", sa.Text(), nullable=True),
        sa.Column("author_id", sa.Text(), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("review_state", _REVIEW_STATE_COLUMN, nullable=False),
        sa.Column(
            "is_shareable",
            sa.Boolean(),
            sa.Computed(
                "published_at IS NOT NULL AND review_state = 'approved'",
                persisted=True,
            ),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("built_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            f"spec_digest IS NULL OR spec_digest ~ '{_DIGEST_RE}'",
            name=op.f("ck_image_build_specs_spec_digest_format"),
        ),
        sa.CheckConstraint(
            f"base_digest IS NULL OR base_digest ~ '{_DIGEST_RE}'",
            name=op.f("ck_image_build_specs_base_digest_format"),
        ),
        sa.CheckConstraint(
            "status <> 'built' OR built_image_id IS NOT NULL",
            name=op.f("ck_image_build_specs_built_spec_has_an_image"),
        ),
        sa.CheckConstraint(
            "published_at IS NULL OR status = 'built'",
            name=op.f("ck_image_build_specs_only_a_built_spec_is_published"),
        ),
        sa.ForeignKeyConstraint(
            ["author_id"],
            ["users.user_id"],
            name=op.f("fk_image_build_specs_author_id"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["built_image_id"],
            ["environment_images.image_id"],
            name=op.f("fk_image_build_specs_built_image_id"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("spec_id", name=op.f("pk_image_build_specs")),
        sa.UniqueConstraint("spec_digest", name=op.f("uq_image_build_specs_spec_digest")),
    )
    op.create_index(
        op.f("ix_image_build_specs_author_id"),
        "image_build_specs",
        ["author_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_image_build_specs_built_image_id"),
        "image_build_specs",
        ["built_image_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_image_build_specs_is_shareable"),
        "image_build_specs",
        ["is_shareable"],
        unique=False,
    )
    op.create_index(
        op.f("ix_image_build_specs_review_state"),
        "image_build_specs",
        ["review_state"],
        unique=False,
    )
    op.create_index(
        op.f("ix_image_build_specs_status"), "image_build_specs", ["status"], unique=False
    )
    op.create_index(
        op.f("ix_image_build_specs_tag"), "image_build_specs", ["tag"], unique=False
    )

    op.create_table(
        "image_build_spec_mcps",
        sa.Column("spec_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("version", sa.Text(), nullable=True),
        sa.Column("source_kind", _SOURCE_KIND_COLUMN, nullable=False),
        sa.Column("source_path", sa.Text(), nullable=True),
        sa.Column("content_digest", sa.Text(), nullable=True),
        sa.Column("source_repo", sa.Text(), nullable=True),
        sa.Column("source_commit", sa.Text(), nullable=True),
        sa.Column("source_subdir", sa.Text(), nullable=True),
        sa.CheckConstraint(
            f"content_digest IS NULL OR content_digest ~ '{_DIGEST_RE}'",
            name=op.f("ck_image_build_spec_mcps_content_digest_format"),
        ),
        sa.CheckConstraint(
            "(source_kind = 'catalog' AND source_path IS NOT NULL "
            " AND content_digest IS NOT NULL) "
            "OR (source_kind = 'git' AND source_repo IS NOT NULL "
            " AND source_commit IS NOT NULL)",
            name=op.f("ck_image_build_spec_mcps_source_is_fully_pinned"),
        ),
        sa.ForeignKeyConstraint(
            ["spec_id"],
            ["image_build_specs.spec_id"],
            name=op.f("fk_image_build_spec_mcps_spec_id"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("spec_id", "name", name=op.f("pk_image_build_spec_mcps")),
        sa.UniqueConstraint(
            "spec_id", "position", name=op.f("uq_image_build_spec_mcps_spec_id_position")
        ),
    )
    op.create_index(
        op.f("ix_image_build_spec_mcps_source_kind"),
        "image_build_spec_mcps",
        ["source_kind"],
        unique=False,
    )
    op.create_index(
        op.f("ix_image_build_spec_mcps_source_repo"),
        "image_build_spec_mcps",
        ["source_repo"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        op.f("ix_image_build_spec_mcps_source_repo"), table_name="image_build_spec_mcps"
    )
    op.drop_index(
        op.f("ix_image_build_spec_mcps_source_kind"), table_name="image_build_spec_mcps"
    )
    op.drop_table("image_build_spec_mcps")

    for index in (
        "ix_image_build_specs_tag",
        "ix_image_build_specs_status",
        "ix_image_build_specs_review_state",
        "ix_image_build_specs_is_shareable",
        "ix_image_build_specs_built_image_id",
        "ix_image_build_specs_author_id",
    ):
        op.drop_index(op.f(index), table_name="image_build_specs")
    op.drop_table("image_build_specs")

    # Postgres does not drop a native enum when the table that caused its
    # creation goes away, so the explicit drops are what keep the
    # upgrade -> downgrade -> upgrade round trip green. `security_review_state`
    # is deliberately not dropped: it predates this migration and other tables
    # still use it.
    _SOURCE_KIND.drop(op.get_bind(), checkfirst=True)
    _BUILD_STATUS.drop(op.get_bind(), checkfirst=True)
