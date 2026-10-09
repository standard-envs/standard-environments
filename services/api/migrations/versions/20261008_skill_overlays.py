"""Store uploaded skill overlays that runs inject in place of an image's skills."""

import sqlalchemy as sa
from alembic import op

revision = "b4e8f2a61c09"
down_revision = "7d3a9e51c2b8"
branch_labels = None
depends_on = None

_DIGEST = "^sha256:[a-f0-9]{64}$"


def upgrade() -> None:
    """Create `skill_overlays`: one row per uploaded set of skill folders."""
    op.create_table(
        "skill_overlays",
        sa.Column("overlay_id", sa.Uuid(), primary_key=True),
        sa.Column(
            "owner_id",
            sa.Text(),
            sa.ForeignKey("users.user_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("manifest_digest", sa.Text(), nullable=False),
        sa.Column("folders", sa.ARRAY(sa.Text()), nullable=False),
        sa.Column("file_count", sa.Integer(), nullable=False),
        sa.Column("unpacked_bytes", sa.BigInteger(), nullable=False),
        sa.Column("label", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("file_count > 0", name="file_count_positive"),
        sa.CheckConstraint("unpacked_bytes >= 0", name="unpacked_bytes_nonnegative"),
        sa.CheckConstraint(
            "label IS NULL OR char_length(label) BETWEEN 1 AND 200",
            name="label_length",
        ),
        sa.CheckConstraint(
            "cardinality(folders) > 0",
            name="folders_nonempty",
        ),
        sa.CheckConstraint(
            f"manifest_digest IS NULL OR manifest_digest ~ '{_DIGEST}'",
            # Review note (PR 792): the metadata's naming convention prefixes this, so the
            # live name is ck_skill_overlays_manifest_digest_format, as the ORM's; the
            # full name here would be prefixed twice.
            name="manifest_digest_format",
        ),
    )
    op.create_index(
        "ix_skill_overlays_owner_created", "skill_overlays", ["owner_id", "created_at"]
    )


def downgrade() -> None:
    """Drop `skill_overlays`; the CAS objects stay for the sweep to judge."""
    op.drop_table("skill_overlays")
