"""Write-ahead AWS capacity decisions and their execution memberships."""

from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ge_api.db.base import Base, created_at


class AwsAllocation(Base):
    __tablename__ = "aws_allocations"
    __table_args__ = (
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
    allocation_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    group_id: Mapped[UUID | None] = mapped_column(
        sa.ForeignKey("run_groups.group_id", ondelete="RESTRICT")
    )
    standalone_job_id: Mapped[UUID | None] = mapped_column(
        sa.ForeignKey("job_submissions.job_id", ondelete="RESTRICT")
    )
    phase: Mapped[str] = mapped_column(sa.Text)
    region: Mapped[str] = mapped_column(sa.Text)
    state: Mapped[str] = mapped_column(sa.Text)
    deadline: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))
    settled_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    vcpus: Mapped[int] = mapped_column(sa.Integer)
    memory_mib: Mapped[int] = mapped_column(sa.Integer)
    disk_gib: Mapped[int] = mapped_column(sa.Integer)
    created_at: Mapped[datetime] = created_at()
    #: AWS rejection code(s), persisted here (not just the S3 mirror) so a
    #: crash between the commit and the mirror write cannot reclassify an
    #: IAM refusal as retryable capacity loss on recovery (PR 248 review).
    errors: Mapped[list[str]] = mapped_column(
        ARRAY(sa.Text), nullable=False, server_default="{}"
    )
    slots: Mapped[list["AwsAllocationSlot"]] = relationship(
        lazy="selectin", order_by="AwsAllocationSlot.ordinal"
    )
    instances: Mapped[list["AwsAllocationInstance"]] = relationship(
        lazy="selectin", order_by="AwsAllocationInstance.ordinal"
    )


class AwsAllocationSlot(Base):
    __tablename__ = "aws_allocation_slots"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["allocation_id", "phase"],
            ["aws_allocations.allocation_id", "aws_allocations.phase"],
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("allocation_id", "ordinal"),
        sa.CheckConstraint("ordinal >= 0", name="ordinal_nonnegative"),
        # A region-fallback retry deliberately leaves the superseded row in
        # place for audit and reconciliation (PostgresAllocationJournal), so
        # the invariant is "one *active* intent per job and phase", not a
        # plain UNIQUE(job_id, phase) -- that would reject every retry.
        sa.Index(
            "ix_aws_allocation_slots_active_job_phase",
            "job_id",
            "phase",
            unique=True,
            postgresql_where=sa.text("active"),
        ),
    )
    job_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("job_submissions.job_id", ondelete="RESTRICT"), primary_key=True
    )
    phase: Mapped[str] = mapped_column(sa.Text, nullable=False)
    allocation_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    ordinal: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    active: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.true()
    )


class AwsAllocationInstance(Base):
    __tablename__ = "aws_allocation_instances"
    __table_args__ = (
        sa.UniqueConstraint("allocation_id", "instance_id"),
        sa.CheckConstraint("ordinal >= 0", name="ordinal_nonnegative"),
    )
    allocation_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("aws_allocations.allocation_id", ondelete="RESTRICT"),
        primary_key=True,
    )
    ordinal: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    instance_id: Mapped[str] = mapped_column(sa.Text, nullable=False)
