"""Keep each gcpbatch run-group child's derived VM need, so its group's placement sums
every sibling's own size. Revision ID: 7b4e2c9d1a63."""

import sqlalchemy as sa
from alembic import op

revision = "7b4e2c9d1a63"
down_revision = "9c4e2a7d1b58"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """One typed row per job the worker has derived a need for; its launch only adds the
    type it launched on."""
    op.create_table(
        "job_launch_needs",
        sa.Column(
            "job_id",
            sa.Uuid(),
            sa.ForeignKey("job_submissions.job_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("cpus", sa.Integer(), nullable=False),
        sa.Column("memory_mib", sa.Integer(), nullable=False),
        sa.Column("trials", sa.Integer(), nullable=False),
        sa.Column("declared", sa.Boolean(), nullable=False),
        sa.Column("reserve", sa.Boolean(), nullable=False),
        sa.Column("floor", sa.Text(), nullable=True),
        sa.Column("boot_disk_gb", sa.Integer(), nullable=False),
        sa.Column("submitted_on", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "cpus >= 0 AND memory_mib >= 0 AND boot_disk_gb >= 0",
            name="sizes_non_negative",
        ),
    )


def downgrade() -> None:
    """Drop the needs; a group's placement then derives each sibling's need again."""
    op.drop_table("job_launch_needs")
