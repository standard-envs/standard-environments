"""Persist dataset admission and exact task-index identity."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "157a1b2c3d4e"
down_revision: str | Sequence[str] | None = "156a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_DIGEST_REGEX = r"^sha256:[a-f0-9]{64}$"


def upgrade() -> None:
    op.add_column(
        "dataset_pipeline_definitions", sa.Column("task_index_path", sa.Text())
    )
    op.add_column(
        "dataset_pipeline_definitions", sa.Column("admission_path", sa.Text())
    )
    op.add_column(
        "dataset_pipeline_definitions", sa.Column("admission_digest", sa.Text())
    )
    op.add_column(
        "dataset_pipeline_definitions", sa.Column("admission_decision", sa.Text())
    )
    op.execute(
        "UPDATE dataset_pipeline_definitions "
        "SET task_index_path = dataset_root || '/task-index.json', active = FALSE"
    )
    op.alter_column("dataset_pipeline_definitions", "task_index_path", nullable=False)
    op.create_check_constraint(
        "task_index_path_nonempty",
        "dataset_pipeline_definitions",
        "length(task_index_path) > 0",
    )
    op.create_check_constraint(
        "admission_path_nonempty",
        "dataset_pipeline_definitions",
        "admission_path IS NULL OR length(admission_path) > 0",
    )
    op.create_check_constraint(
        "admission_digest_format",
        "dataset_pipeline_definitions",
        f"admission_digest IS NULL OR admission_digest ~ '{_DIGEST_REGEX}'",
    )
    op.create_check_constraint(
        "admission_decision_closed",
        "dataset_pipeline_definitions",
        "admission_decision IS NULL OR admission_decision IN ('pass','blocked')",
    )
    op.create_check_constraint(
        "admission_identity_complete",
        "dataset_pipeline_definitions",
        "(admission_path IS NULL AND admission_digest IS NULL "
        "AND admission_decision IS NULL) OR "
        "(admission_path IS NOT NULL AND admission_digest IS NOT NULL "
        "AND admission_decision IS NOT NULL)",
    )


def downgrade() -> None:
    for constraint in (
        "admission_identity_complete",
        "admission_decision_closed",
        "admission_digest_format",
        "admission_path_nonempty",
        "task_index_path_nonempty",
    ):
        op.drop_constraint(
            op.f(f"ck_dataset_pipeline_definitions_{constraint}"),
            "dataset_pipeline_definitions",
            type_="check",
        )
    op.drop_column("dataset_pipeline_definitions", "admission_decision")
    op.drop_column("dataset_pipeline_definitions", "admission_digest")
    op.drop_column("dataset_pipeline_definitions", "admission_path")
    op.drop_column("dataset_pipeline_definitions", "task_index_path")
