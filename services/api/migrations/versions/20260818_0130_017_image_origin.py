"""image origin -- imported, platform, or composed

SPEC 5.3e, amended by this ticket from "one shared image" to "one shared image
*per corpus*". `environment_images` recorded which bytes a task named (the
`20260817_2130` migration) and whether those bytes can run a task (`012`). It
said nothing about **whose image it is**, and two operational questions have no
answer without that: *which images must I ship to run this suite*, and *which
images are ours to patch when a CVE lands*.

Three origins, because three genuinely different things are in the table:

* `imported` -- came to us built. `apex-agents-env:0.2.0` arrived with a
  converted corpus and cannot be rebuilt without re-running the conversion;
  `python:3.12-slim` arrived from Docker Hub as a negative control. Neither is
  rebuildable from a context in this repo, which is the test that matters when
  a CVE lands, so both are `imported` and the corpus attribution is nullable.
* `platform` -- we build it, from a context under `images/`. `ge-minimal` and
  `ge-verifier`.
* `composed` -- built on demand from a contributor's MCP selection (018).

**NOT NULL with no default.** A default here would be a wrong answer that looks
like an answer: it would read back as a recorded fact and be a guess, and the
guess becomes load-bearing the first time someone filters "ours to patch" and
hands the result to a security review. Adding a NOT NULL column with no default
to a table with rows fails, so this is the standard three-step -- add nullable,
backfill, then `SET NOT NULL` -- all inside one migration, so no window exists
in which the column is nullable and a writer could take advantage of it.

**The backfill, and which way it errs.** `platform` is set from an enumerated
list of the repositories this repo builds, not from a `LIKE 'ge-%'` pattern:
matching a prefix would claim ownership of any image someone happens to name
`ge-something`, and claiming ownership of an image we cannot rebuild is the one
error with a real cost. Everything else becomes `imported` for the same reason,
in the same direction: mislabelling one of ours as imported raises a false
alarm somebody corrects, while mislabelling an imported image as platform means
a CVE lands and we believe we can rebuild bytes we do not have. This is the
same asymmetry `ImageDigestSource.LOCAL_IMAGE_ID` is documented to respect.

**The corpus FK is derived from a recorded fact, never from a name.** Corpus
ingest writes the build-context component and the image rows in one run, so
`environment_images.build_context_component_id -> registry_components.org` and
`datasets.org` were both taken from the same `dataset.toml`. Joining on `org`
is therefore a fact the database already holds; joining `repository LIKE
'apex%'` against a dataset named `apex-agents/apex-agents` would have been a
guess dressed as a query. Rows written by a contract check rather than by
ingest carry no build context and honestly get NULL -- including the *second*
`apex-agents-env:0.2.0` digest, which no ingest ever interned (see the
mutable-tag finding in 012's review).

Revision ID: 017a1b2c3d4e
Revises: 012a1b2c3d4e
Create Date: 2026-08-18 01:30:00.000000+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "017a1b2c3d4e"
down_revision: str | None = "012a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ORIGIN_LABELS = ("imported", "platform", "composed")

_ORIGIN = sa.Enum(*_ORIGIN_LABELS, name="image_origin")
_ORIGIN_COLUMN = postgresql.ENUM(
    *_ORIGIN_LABELS, name="image_origin", create_type=False
)

#: The repositories this repo builds, one per directory under `images/`.
#: Enumerated rather than pattern-matched -- see the module docstring. Frozen
#: at the time of this migration on purpose: a migration describes the world it
#: ran against, and importing a live constant would silently rewrite history
#: the next time someone adds a base image.
_PLATFORM_REPOSITORIES = ("ge-minimal", "ge-verifier")


def upgrade() -> None:
    _ORIGIN.create(op.get_bind(), checkfirst=True)

    op.add_column(
        "environment_images",
        sa.Column("image_origin", _ORIGIN_COLUMN, nullable=True),
    )
    op.add_column(
        "environment_images",
        sa.Column("imported_from_dataset_id", sa.Uuid(), nullable=True),
    )

    op.execute(
        sa.text(
            "UPDATE environment_images SET image_origin = 'platform' "
            "WHERE repository = ANY(:platform)"
        ).bindparams(platform=list(_PLATFORM_REPOSITORIES))
    )
    op.execute(
        "UPDATE environment_images SET image_origin = 'imported' "
        "WHERE image_origin IS NULL"
    )
    # Only now, with every row carrying a value it was given rather than one it
    # was handed by a default.
    op.alter_column("environment_images", "image_origin", nullable=False)

    op.execute(
        """
        UPDATE environment_images AS ei
        SET imported_from_dataset_id = (
            SELECT d.dataset_id
            FROM datasets AS d
            JOIN registry_components AS rc ON rc.org = d.org
            WHERE rc.component_id = ei.build_context_component_id
              AND rc.kind = 'environment_image'
            -- The manifest version that *introduced* the image. A regenerated
            -- manifest writes a second `datasets` row for the same corpus, and
            -- the first one is the one that brought the image in.
            ORDER BY d.created_at
            LIMIT 1
        )
        WHERE ei.build_context_component_id IS NOT NULL
          AND ei.image_origin = 'imported'
        """
    )

    op.create_index(
        op.f("ix_environment_images_image_origin"),
        "environment_images",
        ["image_origin"],
        unique=False,
    )
    op.create_index(
        op.f("ix_environment_images_imported_from_dataset_id"),
        "environment_images",
        ["imported_from_dataset_id"],
        unique=False,
    )
    op.create_foreign_key(
        op.f("fk_environment_images_imported_from_dataset_id"),
        "environment_images",
        "datasets",
        ["imported_from_dataset_id"],
        ["dataset_id"],
        ondelete="SET NULL",
    )
    # Corpus attribution belongs only to images a corpus brought. Created after
    # the backfill, which is the only order in which a backfill that violated
    # it would be caught rather than rejected before it ran.
    op.create_check_constraint(
        "only_imported_images_have_a_corpus",
        "environment_images",
        "imported_from_dataset_id IS NULL OR image_origin = 'imported'",
    )


def downgrade() -> None:
    op.drop_constraint(
        op.f("ck_environment_images_only_imported_images_have_a_corpus"),
        "environment_images",
        type_="check",
    )
    op.drop_constraint(
        op.f("fk_environment_images_imported_from_dataset_id"),
        "environment_images",
        type_="foreignkey",
    )
    op.drop_index(
        op.f("ix_environment_images_imported_from_dataset_id"),
        table_name="environment_images",
    )
    op.drop_index(
        op.f("ix_environment_images_image_origin"), table_name="environment_images"
    )
    op.drop_column("environment_images", "imported_from_dataset_id")
    op.drop_column("environment_images", "image_origin")
    # Postgres does not drop a native enum when the column that caused its
    # creation goes away, so the explicit drop is what keeps the
    # upgrade -> downgrade -> upgrade round trip green.
    _ORIGIN.drop(op.get_bind(), checkfirst=True)
