"""Allow separate AWS hosts for each frozen logical execution."""

from alembic import op

revision = "a5b4c3d2e102"
down_revision = "a5b4c3d2e101"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint(
        op.f("uq_run_group_jobs_group_id_task_id"), "run_group_jobs", type_="unique"
    )


def downgrade() -> None:
    op.create_unique_constraint(
        op.f("uq_run_group_jobs_group_id_task_id"),
        "run_group_jobs",
        ["group_id", "task_id"],
    )
