"""Record a fork version that already holds a newer origin version's files, beside its
fixed lineage. Revision ID: 9c4e2a7d1b58."""

import sqlalchemy as sa
from alembic import op

revision = "9c4e2a7d1b58"
down_revision = "3f1d6b9a2c47"
branch_labels = None
depends_on = None

_DIGEST_REGEX = r"^sha256:[a-f0-9]{64}$"


def _digest_check(column: str) -> sa.CheckConstraint:
    """The `sha256:<hex>` format check `digest_check` gives the model."""
    return sa.CheckConstraint(
        f"{column} IS NULL OR {column} ~ '{_DIGEST_REGEX}'", name=f"{column}_format"
    )


def upgrade() -> None:
    """Create the table, one row per caught-up fork version; nothing is backfilled."""
    op.create_table(
        "fork_catchups",
        sa.Column("org", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("forked_from_digest", sa.Text(), nullable=False),
        sa.Column("from_version", sa.Integer(), nullable=False),
        sa.Column("origin_digest", sa.Text(), nullable=False),
        sa.Column(
            "caught_up_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        _digest_check("forked_from_digest"),
        _digest_check("origin_digest"),
        sa.CheckConstraint("from_version >= 1", name="from_version_positive"),
        sa.PrimaryKeyConstraint(
            "org", "name", "forked_from_digest", "from_version", name="pk_fork_catchups"
        ),
    )


def downgrade() -> None:
    """Drop the table: caught-up forks read as behind until their next real update."""
    op.drop_table("fork_catchups")
