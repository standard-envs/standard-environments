"""Retire the AWS Batch lane: drop its allocation journal, admission deadline,
`run.parallelism` and the awsbatch resource check (the sandbox_* columns stay)."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "3b8d5e2f7a10"
down_revision = "2a7c4e1f9b3d"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Drop every database object only the AWS Batch lane used."""
    bind = op.get_bind()
    live_jobs = bind.execute(
        sa.text(
            "SELECT count(*) FROM job_submissions WHERE environment = 'awsbatch' "
            "AND status::text IN ('pending', 'running')"
        )
    ).scalar_one()
    held_hosts = bind.execute(
        sa.text("SELECT count(*) FROM aws_allocations WHERE state <> 'released'")
    ).scalar_one()
    if live_jobs or held_hosts:
        raise RuntimeError(
            f"{live_jobs} unfinished awsbatch jobs and {held_hosts} unreleased "
            "awsbatch allocations remain; finish or cancel them and release their "
            "hosts first, because nothing can reach them once this migration drops "
            "the lane."
        )
    op.drop_table("aws_allocation_instances")
    op.drop_table("aws_allocation_slots")
    op.drop_table("aws_allocations")
    op.drop_column("run_groups", "aws_admission_deadline")
    op.drop_constraint("parallelism_positive", "run_groups", type_="check")
    op.drop_column("run_groups", "parallelism")
    op.drop_constraint("aws_resources_complete", "job_submissions", type_="check")


def downgrade() -> None:
    """Recreate the AWS objects in the shape their last migrations left them."""
    op.create_check_constraint(
        "aws_resources_complete",
        "job_submissions",
        "environment <> 'awsbatch' OR (sandbox_vcpus IS NOT NULL AND sandbox_vcpus > 0 "
        "AND sandbox_memory_mib IS NOT NULL AND sandbox_memory_mib >= 512 "
        "AND sandbox_disk_gib IS NOT NULL AND sandbox_disk_gib >= 100)",
    )
    op.add_column("run_groups", sa.Column("parallelism", sa.Integer(), nullable=True))
    op.create_check_constraint(
        "parallelism_positive", "run_groups", "parallelism IS NULL OR parallelism >= 1"
    )
    op.add_column(
        "run_groups", sa.Column("aws_admission_deadline", sa.DateTime(timezone=True))
    )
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
        sa.Column(
            "errors", postgresql.ARRAY(sa.Text()), nullable=False, server_default="{}"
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
        sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.ForeignKeyConstraint(
            ["allocation_id", "phase"],
            ["aws_allocations.allocation_id", "aws_allocations.phase"],
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("allocation_id", "ordinal"),
        sa.CheckConstraint("ordinal >= 0", name="ordinal_nonnegative"),
    )
    op.create_index(
        "ix_aws_allocation_slots_active_job_phase",
        "aws_allocation_slots",
        ["job_id", "phase"],
        unique=True,
        postgresql_where=sa.text("active"),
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
