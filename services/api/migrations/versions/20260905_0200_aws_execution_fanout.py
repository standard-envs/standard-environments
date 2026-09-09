"""Allow separate AWS hosts for each frozen logical execution."""

import sqlalchemy as sa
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
    fanned_out = op.get_bind().scalar(
        sa.text(
            "SELECT count(*) FROM (SELECT 1 FROM run_group_jobs "
            "GROUP BY group_id, task_id HAVING count(*) > 1) AS fanned_out"
        )
    )
    if fanned_out:
        raise RuntimeError(
            f"{fanned_out} run-group tasks hold several physical jobs; the fan-out "
            "cannot be collapsed, so this downgrade is refused"
        )
    op.create_unique_constraint(
        op.f("uq_run_group_jobs_group_id_task_id"),
        "run_group_jobs",
        ["group_id", "task_id"],
    )
