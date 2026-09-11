"""environment images: pin the bytes a bundle names but does not carry

SPEC 5.3e. The apex conversion builds one 20.6 GB agent image shared by all 480
tasks and varies per task by staging the bundle's own `environment/` directory
at container start. So every bundle names an image it does not contain, and a
package carrying only `tasks/` cannot be run by whoever receives it.

Two tables and one enum member close that gap.

`environment_images` records **identity, never bytes**. The image lives in a
container registry; 20 GB per image in object storage would make the blob store
mostly about images rather than task content. What is stored is the reference a
task declared, the digest it resolved to, and -- the field that turned out to
matter most -- whether that digest is something anyone else could pull.

That last distinction needed its own enum rather than a boolean because
`docker image inspect` cannot answer it on a containerd image store. Verified on
Docker 29.6.2: `RepoDigests[0]` equals `.Id` for a genuinely pulled image
(`postgres:16`) and for a purely local build (`apex-agents-env:0.2.0`) alike, so
"has a RepoDigest" no longer means "was pushed". The surviving signal is the
reference's own registry component, which is why `registry_host` is a column and
why NULL there is a finding rather than a default.

`task_environment_images` links tasks to what they need, so "what does this
package require to run" is a query instead of an inspection. Three-column
primary key including `role`, because the image the agent ran in and the image
that graded it answer different questions.

`component_kind` gains `environment_image` for the *build context* -- the
`environment/` tree plus `build.sh`, 40 MB against a 20.6 GB output -- so an
image can be rebuilt from source rather than only pulled. That matters more than
usual here, since these images were never pushed anywhere.

Revision ID: e7a2c8b41f36
Revises: c41f7a9b2d05
Create Date: 2026-08-17 21:30:00.000000+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "e7a2c8b41f36"
down_revision: str | None = "c41f7a9b2d05"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_DIGEST_SOURCE_LABELS = ("registry_digest", "local_image_id", "unresolved")

#: Created explicitly below, then referenced with `create_type=False` in the
#: column. Without that flag `create_table` emits a second CREATE TYPE inside
#: the same transaction and the migration fails on a type it just made itself
#: -- `checkfirst` does not help, because the first create is not yet visible
#: to the second at DDL-emit time.
_DIGEST_SOURCE = sa.Enum(*_DIGEST_SOURCE_LABELS, name="image_digest_source")
_DIGEST_SOURCE_COLUMN = postgresql.ENUM(
    *_DIGEST_SOURCE_LABELS, name="image_digest_source", create_type=False
)


def upgrade() -> None:
    # Later revisions use this label during the same upgrade-to-head call.
    # Commit its addition before those queries are planned.
    with op.get_context().autocommit_block():
        op.execute(
            "ALTER TYPE component_kind ADD VALUE IF NOT EXISTS 'environment_image'"
        )

    _DIGEST_SOURCE.create(op.get_bind(), checkfirst=True)

    op.create_table(
        "environment_images",
        sa.Column(
            "image_id",
            sa.Uuid(),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("reference", sa.Text(), nullable=False),
        sa.Column("repository", sa.Text(), nullable=False),
        sa.Column("tag", sa.Text(), server_default="latest", nullable=False),
        sa.Column("registry_host", sa.Text(), nullable=True),
        sa.Column("resolved_digest", sa.Text(), nullable=True),
        sa.Column(
            "digest_source",
            _DIGEST_SOURCE_COLUMN,
            server_default="unresolved",
            nullable=False,
        ),
        sa.Column("size_bytes", sa.BigInteger(), nullable=True),
        sa.Column("build_context_component_id", sa.Uuid(), nullable=True),
        sa.Column("resolved_on_host", sa.Text(), nullable=True),
        sa.Column("resolution_error", sa.Text(), nullable=True),
        sa.Column(
            "resolved_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "size_bytes IS NULL OR size_bytes >= 0",
            name=op.f("ck_environment_images_size_non_negative"),
        ),
        sa.ForeignKeyConstraint(
            ["build_context_component_id"],
            ["registry_components.component_id"],
            name=op.f("fk_environment_images_build_context_component_id"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("image_id", name=op.f("pk_environment_images")),
        # The identity is (reference, digest): the same tag resolved to
        # different bytes is a different image and must not overwrite the row
        # earlier trials were run against.
        sa.UniqueConstraint(
            "reference",
            "resolved_digest",
            name=op.f("uq_environment_images_reference_resolved_digest"),
        ),
    )
    op.create_index(
        op.f("ix_environment_images_build_context_component_id"),
        "environment_images",
        ["build_context_component_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_environment_images_digest_source"),
        "environment_images",
        ["digest_source"],
        unique=False,
    )
    op.create_index(
        op.f("ix_environment_images_registry_host"),
        "environment_images",
        ["registry_host"],
        unique=False,
    )
    op.create_index(
        "ix_environment_images_repository",
        "environment_images",
        ["repository"],
        unique=False,
    )

    op.create_table(
        "task_environment_images",
        sa.Column("task_id", sa.Uuid(), nullable=False),
        sa.Column("image_id", sa.Uuid(), nullable=False),
        sa.Column("role", sa.Text(), server_default="agent", nullable=False),
        sa.ForeignKeyConstraint(
            ["image_id"],
            ["environment_images.image_id"],
            name=op.f("fk_task_environment_images_image_id"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["task_id"],
            ["tasks.task_id"],
            name=op.f("fk_task_environment_images_task_id"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "task_id", "image_id", "role", name=op.f("pk_task_environment_images")
        ),
    )


def downgrade() -> None:
    op.drop_table("task_environment_images")
    op.drop_index(
        "ix_environment_images_repository", table_name="environment_images"
    )
    op.drop_index(
        op.f("ix_environment_images_registry_host"), table_name="environment_images"
    )
    op.drop_index(
        op.f("ix_environment_images_digest_source"), table_name="environment_images"
    )
    op.drop_index(
        op.f("ix_environment_images_build_context_component_id"),
        table_name="environment_images",
    )
    op.drop_table("environment_images")
    _DIGEST_SOURCE.drop(op.get_bind(), checkfirst=True)
    # `component_kind`'s new value is deliberately left in place: Postgres
    # cannot drop an enum value, and recreating the type would require
    # rewriting every column that uses it. An unused label is harmless.
