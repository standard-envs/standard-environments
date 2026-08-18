"""five-verb contract certification on environment images

SPEC 5.3f / D16. `environment_images` recorded which bytes a task named and said
nothing about whether those bytes can run a task. An image missing `collect`
produces tasks that grade empty and one whose `stage` does not block produces
flaky races; both are supposed to fail at review, mechanically, and nothing
checked.

Three columns and one child table.

`contract_version` is stored rather than assumed, so a row certified under
version 1 does not silently read as certified once a sixth verb exists.
`contract_ok` is nullable and every pre-existing row stays NULL -- never
checked, which is what those rows honestly are. A backfill would have had to
invent a result it never measured, and certification cannot be folded into
ingest: resolution runs over 480 tasks and certification starts containers.

`environment_image_contract_checks` carries the per-verb detail as a normalized
child table rather than a jsonb blob (category B). "Which images fail `collect`"
is the review question it exists to answer, and it is a `WHERE`, not a `->>`.
The primary key `(image_id, verb)` keeps the latest run only; history would need
a `check_run_id` and a different uniqueness rule, and what a reviewer asks is
whether an image is certified now.

The CHECK constraint is the acceptance criterion made structural: an image
cannot be recorded as certified without a check behind it. In the database
rather than in the service, because its whole value is holding against a
backfill, a psql session, and a future writer that has not read
`services/image_contract.py`.

**What this migration was written against.** Probed on the real
`apex-agents-env:0.2.0`: all five verbs present, `stage` exits 1 with no upload,
`mcp bogus` exits 2, `import` exits 1 with no source URL -- and `collect` given
an unwritable path prints "collected  to /nonexistent/dir/x.tgz" and **exits 0
having created no file**. That last one is why `status` has both `missing` and
`failed`: a verb that is absent and a verb that is present and lies are not the
same finding, and the second is the dangerous one.

Revision ID: 012a1b2c3d4e
Revises: e7a2c8b41f36
Create Date: 2026-08-18 00:30:00.000000+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "012a1b2c3d4e"
down_revision: str | None = "007a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_VERB_STATUS_LABELS = ("ok", "missing", "failed", "skipped", "absent")

#: Created explicitly, then referenced with `create_type=False` in the column.
#: Without that flag `create_table` emits a second CREATE TYPE in the same
#: transaction and the migration fails on a type it just made itself --
#: `checkfirst` does not help, because the first create is not yet visible to
#: the second at DDL-emit time.
_VERB_STATUS = sa.Enum(*_VERB_STATUS_LABELS, name="contract_verb_status")
_VERB_STATUS_COLUMN = postgresql.ENUM(
    *_VERB_STATUS_LABELS, name="contract_verb_status", create_type=False
)


def upgrade() -> None:
    op.add_column(
        "environment_images", sa.Column("contract_version", sa.Text(), nullable=True)
    )
    op.add_column(
        "environment_images",
        sa.Column("contract_checked_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "environment_images", sa.Column("contract_ok", sa.Boolean(), nullable=True)
    )
    op.create_index(
        op.f("ix_environment_images_contract_ok"),
        "environment_images",
        ["contract_ok"],
        unique=False,
    )
    op.create_check_constraint(
        "certified_has_a_check_behind_it",
        "environment_images",
        "contract_ok IS NOT TRUE "
        "OR (contract_checked_at IS NOT NULL AND contract_version IS NOT NULL)",
    )

    _VERB_STATUS.create(op.get_bind(), checkfirst=True)

    op.create_table(
        "environment_image_contract_checks",
        sa.Column("image_id", sa.Uuid(), nullable=False),
        sa.Column("verb", sa.Text(), nullable=False),
        sa.Column("status", _VERB_STATUS_COLUMN, nullable=False),
        sa.Column("verb_path", sa.Text(), nullable=True),
        sa.Column("detail", sa.Text(), nullable=True),
        sa.Column(
            "checked_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["image_id"],
            ["environment_images.image_id"],
            name=op.f("fk_environment_image_contract_checks_image_id"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "image_id", "verb", name=op.f("pk_environment_image_contract_checks")
        ),
    )
    op.create_index(
        "ix_environment_image_contract_checks_verb_status",
        "environment_image_contract_checks",
        ["verb", "status"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_environment_image_contract_checks_verb_status",
        table_name="environment_image_contract_checks",
    )
    op.drop_table("environment_image_contract_checks")
    # Postgres does not drop a native enum when the table that caused its
    # creation goes away, so an explicit drop here is what keeps the
    # upgrade -> downgrade -> upgrade round trip green.
    _VERB_STATUS.drop(op.get_bind(), checkfirst=True)

    op.drop_constraint(
        op.f("ck_environment_images_certified_has_a_check_behind_it"),
        "environment_images",
        type_="check",
    )
    op.drop_index(
        op.f("ix_environment_images_contract_ok"), table_name="environment_images"
    )
    op.drop_column("environment_images", "contract_ok")
    op.drop_column("environment_images", "contract_checked_at")
    op.drop_column("environment_images", "contract_version")
