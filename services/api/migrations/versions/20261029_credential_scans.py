"""Remember which stored objects the upload credential scan read whole and found clean,
so an import that reuses them does not read and scan their bytes again."""

import sqlalchemy as sa
from alembic import op

revision = "c3a8e51f2d07"
down_revision = "7c1d4e9a52b3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the clean-verdict rows, keyed by CAS digest."""
    op.create_table(
        "credential_scans",
        sa.Column("digest", sa.Text(), nullable=False),
        sa.Column(
            "scanned_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("digest ~ '^sha256:[a-f0-9]{64}$'", name="digest_shape"),
        sa.PrimaryKeyConstraint("digest"),
    )


def downgrade() -> None:
    """Drop the verdicts; imports then scan every file again."""
    op.drop_table("credential_scans")
