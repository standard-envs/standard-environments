"""Retain independent CAS upload receipts without rewriting existing runs."""

import sqlalchemy as sa
from alembic import op

revision = "f10cb31e7a65"
down_revision = "be97a4d685c1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """An empty inventory is the legacy full publication path."""
    op.create_table(
        "dataset_upload_runs",
        sa.Column(
            "run_id",
            sa.Uuid(),
            sa.ForeignKey("dataset_pipeline_runs.run_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("namespace", sa.Text(), nullable=False),
        sa.Column("manifest_digest", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "manifest_digest ~ '^sha256:[0-9a-f]{64}$'", name="manifest_digest_format"
        ),
    )
    op.create_table(
        "dataset_upload_objects",
        sa.Column("namespace", sa.Text(), primary_key=True),
        sa.Column("manifest_digest", sa.Text(), primary_key=True),
        sa.Column("digest", sa.Text(), primary_key=True),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("generation", sa.BigInteger()),
        sa.Column("confirmed_at", sa.DateTime(timezone=True)),
        sa.Column("claim_id", sa.Uuid()),
        sa.Column("claim_until", sa.DateTime(timezone=True)),
        sa.Column("error_class", sa.Text()),
        sa.Column("retry_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "manifest_digest ~ '^sha256:[0-9a-f]{64}$'", name="manifest_digest_format"
        ),
        sa.CheckConstraint("digest ~ '^sha256:[0-9a-f]{64}$'", name="digest_format"),
        sa.CheckConstraint(
            "kind IN ('blob', 'layered_manifest', 'archive', 'evidence', 'diagnostic')",
            name="kind_known",
        ),
        sa.CheckConstraint("size_bytes >= 0 AND attempts >= 0", name="nonnegative"),
        sa.CheckConstraint("generation > 0", name="generation_positive"),
        sa.CheckConstraint(
            "(claim_id IS NULL) = (claim_until IS NULL)", name="claim_complete"
        ),
    )


def downgrade() -> None:
    """Discard only the resumable cache, leaving runs, published rows and CAS intact."""
    op.drop_table("dataset_upload_objects")
    op.drop_table("dataset_upload_runs")
