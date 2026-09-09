"""Record capacity intent before an EC2 allocation can be attempted."""

import sqlalchemy as sa
from alembic import op

revision = "a5b4c3d2e104"
down_revision = "a5b4c3d2e103"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "aws_allocations",
        sa.Column("allocation_id", sa.Uuid(), primary_key=True),
        sa.Column(
            "group_id",
            sa.Uuid(),
            sa.ForeignKey("run_groups.group_id", ondelete="RESTRICT"),
        ),
        sa.Column(
            "standalone_job_id",
            sa.Uuid(),
            sa.ForeignKey("job_submissions.job_id", ondelete="RESTRICT"),
        ),
        sa.Column("phase", sa.Text(), nullable=False),
        sa.Column("region", sa.Text(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("deadline", sa.DateTime(timezone=True), nullable=False),
        sa.Column("settled_at", sa.DateTime(timezone=True)),
        sa.Column("vcpus", sa.Integer(), nullable=False),
        sa.Column("memory_mib", sa.Integer(), nullable=False),
        sa.Column("disk_gib", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint("allocation_id", "phase"),
        sa.CheckConstraint("phase IN ('agent', 'grader')", name="phase_known"),
        sa.CheckConstraint(
            "state IN ('intended', 'acquired', 'partial', 'unknown', 'released')",
            name="state_known",
        ),
        sa.CheckConstraint(
            "(group_id IS NULL) <> (standalone_job_id IS NULL)", name="one_scope"
        ),
        sa.CheckConstraint(
            "vcpus > 0 AND memory_mib >= 512 AND disk_gib >= 100",
            name="resources_positive",
        ),
    )
    op.create_table(
        "aws_allocation_slots",
        sa.Column(
            "job_id",
            sa.Uuid(),
            sa.ForeignKey("job_submissions.job_id", ondelete="RESTRICT"),
            primary_key=True,
        ),
        sa.Column("phase", sa.Text(), nullable=False),
        sa.Column("allocation_id", sa.Uuid(), primary_key=True),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["allocation_id", "phase"],
            ["aws_allocations.allocation_id", "aws_allocations.phase"],
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("allocation_id", "ordinal"),
        sa.CheckConstraint("ordinal >= 0", name="ordinal_nonnegative"),
    )
    op.create_table(
        "aws_allocation_instances",
        sa.Column(
            "allocation_id",
            sa.Uuid(),
            sa.ForeignKey("aws_allocations.allocation_id", ondelete="RESTRICT"),
            primary_key=True,
        ),
        sa.Column("ordinal", sa.Integer(), primary_key=True),
        sa.Column("instance_id", sa.Text(), nullable=False),
        sa.UniqueConstraint("allocation_id", "instance_id"),
        sa.CheckConstraint("ordinal >= 0", name="ordinal_nonnegative"),
    )


def downgrade() -> None:
    op.drop_table("aws_allocation_instances")
    op.drop_table("aws_allocation_slots")
    op.drop_table("aws_allocations")
