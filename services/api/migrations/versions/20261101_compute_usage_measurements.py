"""What each metered attempt's machine used: one append-only row written at close."""

import sqlalchemy as sa
from alembic import op

revision = "c5d81e7a3f24"
down_revision = "e4c7a2f19b63"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add compute_usage_measurements under the books' append-only trigger."""
    op.create_table(
        "compute_usage_measurements",
        sa.Column("attempt_id", sa.Uuid(), nullable=False),
        sa.Column("task_digest", sa.Text(), nullable=True),
        sa.Column("agent", sa.Text(), nullable=True),
        sa.Column("model", sa.Text(), nullable=True),
        sa.Column("vm_memory_peak_mib", sa.Integer(), nullable=True),
        sa.Column("vm_memory_total_mib", sa.Integer(), nullable=True),
        sa.Column("trial_memory_peak_mib", sa.Integer(), nullable=True),
        sa.Column("trial_cpu_peak_cores", sa.Numeric(), nullable=True),
        sa.Column("oom_kills", sa.Integer(), server_default="0", nullable=False),
        sa.Column(
            "oom_watched", sa.Boolean(), server_default=sa.true(), nullable=False
        ),
        sa.Column(
            "verifier_timeouts", sa.Integer(), server_default="0", nullable=False
        ),
        sa.Column("disk_used_gib", sa.Integer(), nullable=True),
        sa.Column("disk_total_gib", sa.Integer(), nullable=True),
        sa.Column("limit_cpus", sa.Integer(), nullable=True),
        sa.Column("limit_memory_mib", sa.Integer(), nullable=True),
        sa.Column("samples", sa.Integer(), nullable=False),
        sa.Column("interval_seconds", sa.Numeric(), nullable=False),
        sa.Column(
            "recorded_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "oom_kills >= 0",
            name=op.f("ck_compute_usage_measurements_oom_kills_non_negative"),
        ),
        sa.CheckConstraint(
            "verifier_timeouts >= 0",
            name=op.f("ck_compute_usage_measurements_verifier_timeouts_non_negative"),
        ),
        sa.ForeignKeyConstraint(
            ["attempt_id"],
            ["compute_usage_attempts.attempt_id"],
            name=op.f(
                "fk_compute_usage_measurements_attempt_id_compute_usage_attempts"
            ),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint(
            "attempt_id", name=op.f("pk_compute_usage_measurements")
        ),
    )
    op.create_index(
        "ix_compute_usage_measurements_task",
        "compute_usage_measurements",
        ["task_digest", "agent", "model"],
    )
    op.execute(
        "CREATE TRIGGER trg_compute_usage_measurements_append_only "
        "BEFORE UPDATE OR DELETE ON compute_usage_measurements "
        "FOR EACH ROW EXECUTE FUNCTION compute_usage_append_only();"
    )


def downgrade() -> None:
    """Drop the measurements table and its trigger."""
    op.execute(
        "DROP TRIGGER IF EXISTS trg_compute_usage_measurements_append_only "
        "ON compute_usage_measurements;"
    )
    op.drop_index(
        "ix_compute_usage_measurements_task", table_name="compute_usage_measurements"
    )
    op.drop_table("compute_usage_measurements")
