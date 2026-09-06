"""Freeze AWS host resources on each durable job."""

import sqlalchemy as sa
from alembic import op

revision = "a5b4c3d2e101"
down_revision = "164a1b2c3d4e"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for name in ("sandbox_vcpus", "sandbox_memory_mib", "sandbox_disk_gib"):
        op.add_column("job_submissions", sa.Column(name, sa.Integer(), nullable=True))
    op.create_check_constraint(
        "aws_resources_complete",
        "job_submissions",
        "environment <> 'awsbatch' OR (sandbox_vcpus IS NOT NULL AND sandbox_vcpus > 0 "
        "AND sandbox_memory_mib IS NOT NULL AND sandbox_memory_mib >= 512 "
        "AND sandbox_disk_gib IS NOT NULL AND sandbox_disk_gib >= 100)",
    )


def downgrade() -> None:
    op.drop_constraint("aws_resources_complete", "job_submissions", type_="check")
    for name in ("sandbox_disk_gib", "sandbox_memory_mib", "sandbox_vcpus"):
        op.drop_column("job_submissions", name)
